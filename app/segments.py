"""按 128 块分段的网格视图 + 服务端段状态缓存。

设计目标（对应需求）
--------------------
* 网格按连续 ``SEGMENT_BLOCKS``（128）个块分段，末段只含剩余块；
  首页与自动刷新只读取当前段，不再每秒扫整盘。
* 服务端最多缓存 ``SEGMENT_CACHE_SIZE``（4）个段，LRU 淘汰。
* 命中缓存时，**版本未变的块无需重新读盘**：DiskImage 给每个块维护
  单调版本号，写 / 打洞在块锁内 +1；缓存只比对版本。
* 每次刷出的整段状态对应一个一致的时点，并且反映刷新开始前已完成的
  写入与打洞——采用“两遍扫描 + 版本钉住”：

      第一遍：逐块（短时）取块锁读版本。版本与缓存一致 → 直接复用缓存，
              不碰磁盘；版本变化（或无缓存）→ 在同一把锁内读最新状态，
              并把版本钉到该状态上。
      第二遍：只复核第一遍中版本发生过变化的块。再次取锁读版本，若又变
              则重读并重新钉住。第二遍拿到的 (状态, 版本) 之后版本若再变，
              返回的就是该版本对应的历史状态——它真实存在过，且不会返回
              比刷新开始时更旧的状态（第一遍保证状态 ≥ 刷新起点 T0）。

* 工作量有上界：每块最多取两次锁、读两次盘，**即使一直有写入也必然完成**，
  不会无限重试。缓存命中时第一遍只做锁内整数版本比对（无磁盘 I/O），
  完全不读盘；无写入时第二遍也零读盘。
* 读盘失败不拖垮整段：该块以 ``error`` 占位返回，错误状态不进入可信缓存
  （版本钉为 -1，下一次刷新会强制重试），同段其他块照常返回。
* 等某个块读盘时只持有该块自己的块锁，同段其他块的写入、打洞完全不被阻塞；
  段级锁仅用于串行化同一段的刷新请求（合并重复刷新），不跨块锁。
"""
from __future__ import annotations

import threading
from collections import OrderedDict
from dataclasses import dataclass, field

from .constants import (
    SEGMENT_BLOCKS,
    SEGMENT_CACHE_SIZE,
    STATE_ERROR,
)
from .disk import DiskImage


def segment_count(block_count: int, per_segment: int = SEGMENT_BLOCKS) -> int:
    """总段数：末段只含剩余块。block_count 为 0 时定义为 0 段。"""
    if block_count <= 0:
        return 0
    return (block_count + per_segment - 1) // per_segment


def segment_span(
    segment: int, block_count: int, per_segment: int = SEGMENT_BLOCKS
) -> tuple[int, int]:
    """返回段内块号区间 [start, end)；段号越界抛 IndexError。"""
    total = segment_count(block_count, per_segment)
    if not isinstance(segment, int) or not (0 <= segment < total):
        raise IndexError(f"段号越界: {segment}，合法范围 0..{total - 1}")
    start = segment * per_segment
    end = min(start + per_segment, block_count)
    return start, end


def segment_of_block(
    index: int, per_segment: int = SEGMENT_BLOCKS
) -> int:
    """块号所在段。"""
    return index // per_segment


@dataclass
class _Entry:
    """一个段的缓存：逐块的状态与钉住的版本号。"""

    segment: int
    start: int
    end: int
    states: list[str]
    versions: list[int]
    errors: dict[int, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.size = self.end - self.start

    def slot(self, index: int) -> int:
        return index - self.start


class SegmentCache:
    """最多保留 ``max_segments`` 个段的 LRU 缓存。"""

    def __init__(
        self,
        disk: DiskImage,
        per_segment: int = SEGMENT_BLOCKS,
        max_segments: int = SEGMENT_CACHE_SIZE,
    ):
        self.disk = disk
        self.per_segment = per_segment
        self.max_segments = max_segments
        self._entries: "OrderedDict[int, _Entry]" = OrderedDict()
        # 段级锁：只串行化同段刷新，不保护块锁、不阻塞块读写
        self._seg_locks: dict[int, threading.Lock] = {}
        self._meta_lock = threading.Lock()

    # -- 对外元数据 --------------------------------------------------------
    @property
    def block_count(self) -> int:
        return self.disk.block_count

    def total_segments(self) -> int:
        return segment_count(self.disk.block_count, self.per_segment)

    def meta(self) -> dict:
        return {
            "per_segment": self.per_segment,
            "segment_count": self.total_segments(),
            "block_count": self.disk.block_count,
            "cache_max_segments": self.max_segments,
            "cached_segments": list(self._entries.keys()),
        }

    def _get_seg_lock(self, segment: int) -> threading.Lock:
        with self._meta_lock:
            lock = self._seg_locks.get(segment)
            if lock is None:
                lock = threading.Lock()
                self._seg_locks[segment] = lock
            return lock

    # -- 刷新主流程 --------------------------------------------------------
    def refresh(self, segment: int) -> dict:
        """刷新（或首次加载）一个段，返回可直接序列化的段状态。

        同一段的并发刷新在段锁上合并：后来的请求等前一个刷完后复用其结果，
        避免同一批块被重复读盘。
        """
        start, end = segment_span(segment, self.disk.block_count, self.per_segment)
        with self._get_seg_lock(segment):
            entry = self._entries.get(segment)
            if entry is None:
                entry = _Entry(
                    segment=segment,
                    start=start,
                    end=end,
                    states=[""] * (end - start),
                    versions=[-1] * (end - start),
                )

            dirty_slots: list[int] = []
            errors: dict[int, str] = {}

            # 第一遍：
            #   先做锁内整数版本比对（block_version 不碰磁盘）；
            #   版本一致且有可信缓存 → 直接复用，零读盘；
            #   版本变化 / 无缓存 / 上次失败 → 在同一把块锁内一次取齐
            #   (最新状态, 版本)，二者不可能错位。
            for index in range(start, end):
                slot = entry.slot(index)
                try:
                    version = self.disk.block_version(index)
                    if (
                        version == entry.versions[slot]
                        and entry.states[slot]
                        and entry.states[slot] != STATE_ERROR
                    ):
                        continue
                    state, pinned = self.disk.read_block_state(index)
                    entry.states[slot] = state
                    entry.versions[slot] = pinned
                    dirty_slots.append(slot)
                except Exception as exc:  # 单块失败不影响整段
                    errors[index] = f"{type(exc).__name__}: {exc}"
                    entry.states[slot] = STATE_ERROR
                    entry.versions[slot] = -1  # 错误结果不缓存，下次强制重读
                    # 注意：错误块不放进 dirty_slots，避免同轮第二遍重复读；
                    # 版本已钉为 -1，下一轮刷新第一遍就会强制重试。

            # 第二遍：只复核第一遍中成功读到、且版本发生过变化的块，
            # 吸收刷新期间的写入/打洞，保证返回的整段是一组真实共存过的
            # 状态（无新旧混杂的错配）。每个块在本段刷新中最多读两次盘。
            for slot in dirty_slots:
                index = start + slot
                try:
                    ver_now = self.disk.block_version(index)
                    if ver_now != entry.versions[slot]:
                        state, pinned = self.disk.read_block_state(index)
                        entry.states[slot] = state
                        entry.versions[slot] = pinned
                except Exception as exc:
                    errors[index] = f"{type(exc).__name__}: {exc}"
                    entry.states[slot] = STATE_ERROR
                    entry.versions[slot] = -1

            entry.errors = errors
            self._put(segment, entry)
            return self._build_response(entry, errors)

    # -- LRU ----------------------------------------------------------------
    def _put(self, segment: int, entry: _Entry) -> None:
        with self._meta_lock:
            self._entries.pop(segment, None)
            self._entries[segment] = entry
            while len(self._entries) > self.max_segments:
                old_seg, _ = self._entries.popitem(last=False)
                # 淘汰时清理对应段锁（下次访问再建）
                self._seg_locks.pop(old_seg, None)

    def _build_response(self, entry: _Entry, errors: dict[int, str]) -> dict:
        return {
            "segment": entry.segment,
            "start_block": entry.start,
            "end_block": entry.end,
            "per_segment": self.per_segment,
            "block_count": self.disk.block_count,
            "segment_count": self.total_segments(),
            "blocks": list(entry.states),
            "versions": list(entry.versions),
            "errors": [
                {"index": index, "message": message}
                for index, message in sorted(errors.items())
            ],
        }
