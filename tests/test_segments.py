"""分段视图与段缓存的专项自测（纯标准库 unittest）。

覆盖需求点：
1. 分段数学：每 128 块一段、末段只含剩余块、块号→段映射、越界处理
2. 首刷读盘、缓存命中时未变块不重新读盘（读盘调用计数）
3. 写入 / 打洞推进块版本：只有变化的块重新读盘，其余走缓存
4. LRU：最多缓存四段，淘汰最久未用段
5. 读盘失败：该块 error 占位、同段其他块正常、错误不污染缓存、下次自动重试
6. 刷新期间同段其他块仍可写入（读盘不阻塞别的块锁）
7. 持续高压写入下刷新始终能完成（工作量上界 ≤ 两遍 × 段内块数）
8. 刷新结果反映刷新开始前已完成的写入；静默后结果与逐块实时状态一致
"""
from __future__ import annotations

import os
import shutil
import tempfile
import threading
import time
import unittest

from app.api import ApiCore, ApiError
from app.constants import (
    BLOCK_SIZE,
    SEGMENT_BLOCKS,
    STATE_DATA,
    STATE_ERROR,
    STATE_HOLE,
    STATE_ZERO,
)
from app.disk import create_image
from app.segments import (
    SegmentCache,
    segment_count,
    segment_of_block,
    segment_span,
)


class SegmentMathTest(unittest.TestCase):
    def test_default_segmenting_128(self):
        self.assertEqual(SEGMENT_BLOCKS, 128)
        self.assertEqual(segment_count(256), 2)
        self.assertEqual(segment_count(257), 3)
        self.assertEqual(segment_count(1), 1)
        self.assertEqual(segment_count(0), 0)
        self.assertEqual(segment_span(0, 256), (0, 128))
        self.assertEqual(segment_span(1, 256), (128, 256))
        # 末段只显示剩余块
        self.assertEqual(segment_span(2, 257), (256, 257))
        self.assertEqual(segment_of_block(0), 0)
        self.assertEqual(segment_of_block(127), 0)
        self.assertEqual(segment_of_block(128), 1)
        with self.assertRaises(IndexError):
            segment_span(2, 256)


class _ImageCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="segment-test-")
        self.path = os.path.join(self.tmp, "disk.raw")
        self.disk = create_image(self.path, 16)

    def tearDown(self):
        self.disk.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def make_cache(self, per_segment=4, max_segments=4):
        cache = SegmentCache(
            self.disk, per_segment=per_segment, max_segments=max_segments
        )
        return cache

    def count_reads(self, cache, fail_for=()):
        """给 cache.disk 包一层读盘计数 / 可注入失败的 read_block_state。"""
        real = self.disk.read_block_state
        counter = {"calls": 0, "failed": 0}
        fail_set = set(fail_for)

        def wrapped(index):
            counter["calls"] += 1
            if index in fail_set:
                counter["failed"] += 1
                raise OSError("injected read failure")
            return real(index)

        self.disk.read_block_state = wrapped
        return counter


class FirstRefreshAndStatesTest(_ImageCase):
    def test_first_refresh_reads_every_block_and_matches_disk(self):
        cache = self.make_cache(per_segment=4)
        counter = self.count_reads(cache)
        resp = cache.refresh(0)
        self.assertEqual(resp["start_block"], 0)
        self.assertEqual(resp["end_block"], 4)
        self.assertEqual(resp["segment_count"], 4)
        self.assertEqual(len(resp["blocks"]), 4)
        self.assertEqual(counter["calls"], 4)  # 首刷每个块读一次
        for k, index in enumerate(range(4)):
            self.assertEqual(resp["blocks"][k], self.disk.block_state(index))
            self.assertEqual(resp["versions"][k], self.disk.block_version(index))
        self.assertEqual(resp["errors"], [])

    def test_last_segment_keeps_only_remaining_blocks(self):
        cache = self.make_cache(per_segment=4)  # 16 块 → 4 段，每段 4
        resp = cache.refresh(3)
        self.assertEqual((resp["start_block"], resp["end_block"]), (12, 16))
        self.assertEqual(len(resp["blocks"]), 4)

    def test_refresh_reflects_writes_completed_before_it_starts(self):
        cache = self.make_cache(per_segment=8)
        # 刷新开始前完成的写入（洞 → 非零），首刷必须直接反映
        self.assertEqual(self.disk.block_state(0), STATE_HOLE)
        self.disk.write_block(0, b"\x01" * BLOCK_SIZE)
        resp = cache.refresh(0)
        self.assertEqual(resp["blocks"][0], STATE_DATA)


class CacheHitTest(_ImageCase):
    def test_unchanged_blocks_are_not_reread(self):
        cache = self.make_cache(per_segment=4)
        cache.refresh(0)
        counter = self.count_reads(cache)
        resp = cache.refresh(0)
        self.assertEqual(counter["calls"], 0)  # 全命中，零读盘
        self.assertEqual(resp["errors"], [])

    def test_only_changed_block_is_reread_after_write(self):
        cache = self.make_cache(per_segment=4)
        cache.refresh(0)
        counter = self.count_reads(cache)
        self.disk.write_block(1, b"\x02" * BLOCK_SIZE)  # 仅块 1 版本推进
        resp = cache.refresh(0)
        self.assertEqual(counter["calls"], 1)  # 只有块 1 重新读
        self.assertEqual(resp["blocks"][1], STATE_DATA)
        # 再来一次：全部回到未变状态，零读盘
        counter["calls"] = 0
        cache.refresh(0)
        self.assertEqual(counter["calls"], 0)

    def test_punch_hole_invalidates_cache_via_version(self):
        # 16 块预置：4..7 是写过的零块（段 1）
        cache = self.make_cache(per_segment=4)
        resp = cache.refresh(1)
        self.assertEqual(resp["blocks"], [STATE_ZERO] * 4)
        list(self.disk.reclaim())  # 打洞回收全部零块
        resp = cache.refresh(1)
        self.assertEqual(resp["blocks"], [STATE_HOLE] * 4)
        for i in range(4, 8):
            self.assertEqual(self.disk.block_state(i), STATE_HOLE)
            self.assertEqual(self.disk.read_block(i), b"\x00" * BLOCK_SIZE)


class LRUCacheTest(_ImageCase):
    def test_cache_keeps_at_most_four_segments(self):
        cache = self.make_cache(per_segment=4, max_segments=4)
        for seg in range(4):
            cache.refresh(seg)
        self.assertEqual(list(cache._entries.keys()), [0, 1, 2, 3])

        cache = self.make_cache(per_segment=4, max_segments=2)
        cache.refresh(0)
        cache.refresh(1)
        cache.refresh(2)  # 淘汰段 0
        self.assertEqual(list(cache._entries.keys()), [1, 2])
        self.assertNotIn(0, cache._seg_locks)
        cache.refresh(1)  # 访问段 1 → 段 1 变最新
        cache.refresh(3)  # 淘汰最久未用的段 2
        self.assertEqual(list(cache._entries.keys()), [1, 3])


class ReadErrorTest(_ImageCase):
    def test_error_block_is_isolated_retried_and_not_cached(self):
        cache = self.make_cache(per_segment=4)
        real = self.disk.read_block_state
        counter = self.count_reads(cache, fail_for={2})
        resp = cache.refresh(0)
        self.assertEqual(counter["failed"], 1)
        self.assertEqual(resp["blocks"][2], STATE_ERROR)
        self.assertEqual([e["index"] for e in resp["errors"]], [2])
        # 同段其他块照常返回
        for k in (0, 1, 3):
            self.assertNotEqual(resp["blocks"][k], STATE_ERROR)
        # 错误状态不进可信缓存：版本保持 -1，下轮强制重读
        self.assertEqual(cache._entries[0].versions[2], -1)

        # 故障恢复后下次刷新自动重试成功
        self.disk.read_block_state = real
        resp = cache.refresh(0)
        self.assertEqual(resp["errors"], [])
        self.assertNotIn(STATE_ERROR, resp["blocks"])
        self.assertEqual(resp["blocks"][2], self.disk.block_state(2))


class ConcurrencyTest(_ImageCase):
    def test_reading_one_block_does_not_block_writes_to_others(self):
        cache = self.make_cache(per_segment=8)
        entered = threading.Event()
        release = threading.Event()
        real = self.disk.read_block_state

        def slow_read(index):
            if index == 2:
                entered.set()
                self.assertTrue(release.wait(5))
            return real(index)

        self.disk.read_block_state = slow_read
        t = threading.Thread(target=cache.refresh, args=(0,), daemon=True)
        t.start()
        self.assertTrue(entered.wait(5))
        # 块 2 正在读盘（持有块 2 的锁），同段块 3 的写入必须立即成功
        done = threading.Event()

        def write_other():
            self.disk.write_block(3, b"\x09" * BLOCK_SIZE)
            done.set()

        wt = threading.Thread(target=write_other, daemon=True)
        wt.start()
        self.assertTrue(done.wait(5), "同段其他块的写入被读盘阻塞")
        release.set()
        t.join(5)
        wt.join(5)
        self.assertFalse(t.is_alive())
        self.assertEqual(self.disk.block_state(3), STATE_DATA)

    def test_refresh_always_completes_under_continuous_writes(self):
        per_segment = 4
        cache = self.make_cache(per_segment=per_segment)
        cache.refresh(0)
        counter = self.count_reads(cache)
        stop = threading.Event()
        errors = []

        def writer(seed):
            payload_zero = b"\x00" * BLOCK_SIZE
            while not stop.is_set():
                index = seed % per_segment  # 每个写线程盯一个块，持续制造版本推进
                try:
                    if seed % 2:
                        marker = f"w{seed}-{time.time_ns()}".encode()
                        payload = (marker + b"\x55" * BLOCK_SIZE)[:BLOCK_SIZE]
                    else:
                        payload = payload_zero
                    self.disk.write_block(index, payload)
                except Exception as exc:  # pragma: no cover
                    errors.append(exc)

        threads = [threading.Thread(target=writer, args=(s,), daemon=True)
                   for s in range(per_segment)]
        for t in threads:
            t.start()
        try:
            # 持续写入期间连续刷新 20 轮，每轮都必须在有上界的时间内完成
            for _ in range(20):
                started = time.monotonic()
                resp = cache.refresh(0)
                self.assertLess(time.monotonic() - started, 5.0)
                # 工作量上界：每块最多两遍，每遍一次读盘
                self.assertLessEqual(counter["calls"], 2 * per_segment)
                counter["calls"] = 0
                self.assertEqual(len(resp["blocks"]), per_segment)
        finally:
            stop.set()
            for t in threads:
                t.join(5)
        self.assertEqual(errors, [])

        # 写入静止后：刷新结果必须与逐块实时状态、版本完全一致
        resp = cache.refresh(0)
        for k, index in enumerate(range(per_segment)):
            state, version = self.disk.read_block_state(index)
            self.assertEqual(resp["blocks"][k], state)
            self.assertEqual(resp["versions"][k], version)

    def test_concurrent_refresh_requests_are_serialized_per_segment(self):
        cache = self.make_cache(per_segment=4)
        results = []
        errors = []

        def job():
            try:
                results.append(cache.refresh(0))
            except Exception as exc:  # pragma: no cover
                errors.append(exc)

        threads = [threading.Thread(target=job, daemon=True) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(5)
        self.assertEqual(errors, [])
        self.assertEqual(len(results), 4)
        baseline = results[0]["blocks"]
        for r in results[1:]:
            self.assertEqual(r["blocks"], baseline)


class ApiSegmentTest(_ImageCase):
    def test_core_segment_endpoint_and_404(self):
        core = ApiCore(self.disk)
        resp = core.get_segment(0)
        self.assertEqual(resp["segment"], 0)
        self.assertIn("blocks", resp)
        with self.assertRaises(ApiError) as ctx:
            core.get_segment(99)
        self.assertEqual(ctx.exception.status, 404)
        # 块详情带所属段号，供前端跳转
        info = core.get_block(0)
        self.assertEqual(info["segment"], segment_of_block(0))

    def test_status_is_lightweight_and_carries_segment_meta(self):
        core = ApiCore(self.disk)
        status = core.status()
        self.assertNotIn("blocks", status)
        self.assertEqual(status["segments"]["block_count"], 16)
        self.assertEqual(status["segments"]["per_segment"], SEGMENT_BLOCKS)
        self.assertEqual(status["segments"]["segment_count"], 1)
        self.assertEqual(status["segments"]["cache_max_segments"], 4)


if __name__ == "__main__":
    unittest.main(verbosity=2)
