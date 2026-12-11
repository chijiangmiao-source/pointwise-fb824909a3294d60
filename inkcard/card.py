"""文件卡：在单一文件上模拟 NAND 闪存。

布局：
- 头部 1 页（544 字节）：魔数、版本、每块磨损计数、半擦暂停状态
- 数据区 16 块 x 8 页 x 544 字节

并发与故障模型：
- 元数据锁保护磨损计数/暂停状态；IO 锁串行化文件读写；
  每块一把锁串行化同块的 program/erase。
- pause 模式：erase 清空前四页并持久化后立即抛 HalfErasePaused（不持锁
  阻塞），该块的暂停 Event 保持未放行；wait_resume 在锁外等待，
  resume 完成后四页擦除并放行。只阻塞该块，其他块完全可用。
- force 模式：erase 完成前四页清空后持久化半擦状态并抛 ForcedStop；
  冷开后前四页可重新编程，后四页保留，已扣额度照计。
- 其余页操作原子持久（每次写后 fsync）。
"""

import os
import struct
import threading

from .constants import (
    BLOCKS,
    PAGES_PER_BLOCK,
    PAGE_SIZE,
    ERASE_LIMIT,
)

_MAGIC = b"INKCARD1"
_HEADER_SIZE = PAGE_SIZE
_DATA_OFFSET = _HEADER_SIZE
_FF = b"\xff" * PAGE_SIZE


class CardError(RuntimeError):
    """卡操作违反 NAND 语义（写非空页、参数非法等）。"""


class CardEndOfLife(CardError):
    """某块第 17 次擦除请求被拒绝。"""


class HalfErasePaused(CardError):
    """半擦暂停：前四页已清空持久化，等待 resume 完成擦除。"""


class ForcedStop(CardError):
    """强停：擦除仅完成前四页清空并已持久化。"""


def _page_offset(b, p):
    return _DATA_OFFSET + (b * PAGES_PER_BLOCK + p) * PAGE_SIZE


class FileCard:
    """文件支持的 NAND 卡，线程安全。"""

    def __init__(self, path):
        self.path = str(path)
        self._meta_lock = threading.Lock()
        self._io_lock = threading.Lock()
        self._block_locks = [threading.Lock() for _ in range(BLOCKS)]
        # 暂停放行事件：初始全部放行
        self._resume_events = [threading.Event() for _ in range(BLOCKS)]
        for ev in self._resume_events:
            ev.set()
        self._mode = None
        new = not os.path.exists(self.path)
        if new:
            with open(self.path, "wb") as f:
                f.write(self._encode_header([0] * BLOCKS, -1))
                f.write(b"\xff" * (BLOCKS * PAGES_PER_BLOCK * PAGE_SIZE))
                f.flush()
                os.fsync(f.fileno())
        self._fh = open(self.path, "r+b")
        self._wear, self._paused = self._read_header()
        # 冷开遗留的半擦块（强停）：不再阻塞，仅告知 FTL 其前四页为空
        self._reopened_paused = self._paused if self._paused >= 0 else -1
        if new:
            assert self._paused == -1

    # ---------- 头部持久化 ----------
    @staticmethod
    def _encode_header(wear, paused_block):
        buf = bytearray(_HEADER_SIZE)
        for i in range(_HEADER_SIZE):
            buf[i] = 0xFF
        buf[0:8] = _MAGIC
        struct.pack_into("<H", buf, 8, 1)
        struct.pack_into("<h", buf, 12, paused_block)
        for i, w in enumerate(wear):
            struct.pack_into("<H", buf, 16 + i * 2, w)
        return bytes(buf)

    def _read_header(self):
        with self._io_lock:
            self._fh.seek(0)
            hdr = self._fh.read(_HEADER_SIZE)
        if hdr[0:8] != _MAGIC:
            raise CardError("不是有效的 inkcard 文件: %s" % self.path)
        paused = struct.unpack_from("<h", hdr, 12)[0]
        wear = [struct.unpack_from("<H", hdr, 16 + i * 2)[0]
                for i in range(BLOCKS)]
        return wear, paused

    def _write_header_locked(self):
        # 调用方持有 io_lock
        self._fh.seek(0)
        self._fh.write(self._encode_header(self._wear, self._paused))
        self._fh.flush()
        os.fsync(self._fh.fileno())

    # ---------- 故障注入 ----------
    def arm_pause(self):
        """下一次 erase 在清空前四页后进入半擦暂停。"""
        with self._meta_lock:
            self._mode = "pause"

    def arm_force_stop(self):
        """下一次 erase 完成前四页清空后强停。"""
        with self._meta_lock:
            self._mode = "force"

    def disarm(self):
        with self._meta_lock:
            self._mode = None

    def fault_armed(self):
        with self._meta_lock:
            return self._mode

    def paused_block(self):
        with self._meta_lock:
            return self._paused

    def reopened_paused_block(self):
        """冷开时发现的强停遗留半擦块（一次性告知 FTL）。"""
        return self._reopened_paused

    def clear_reopened_paused(self):
        """FTL 恢复完成后，清掉冷开遗留的暂停标记（额度保留）。"""
        with self._meta_lock:
            b = self._reopened_paused
            self._reopened_paused = -1
        if b >= 0:
            with self._io_lock:
                self._paused = -1
                self._write_header_locked()

    def wait_resume(self, b, timeout=None):
        """在锁外等待某块的半擦暂停被放行。"""
        return self._resume_events[b].wait(timeout=timeout)

    def resume(self):
        """放行半擦暂停：完成后四页擦除并解除阻塞。"""
        with self._meta_lock:
            b = self._paused
            if b < 0:
                return
        with self._block_locks[b]:
            with self._io_lock:
                for p in range(4, PAGES_PER_BLOCK):
                    self._fh.seek(_page_offset(b, p))
                    self._fh.write(_FF)
                self._paused = -1
                self._write_header_locked()
        self._resume_events[b].set()

    # ---------- 参数与原始 NAND 接口 ----------
    @staticmethod
    def _check_block_page(b, p):
        if not isinstance(b, int) or isinstance(b, bool) \
                or not 0 <= b < BLOCKS:
            raise ValueError("块号越界: %r" % (b,))
        if not isinstance(p, int) or isinstance(p, bool) \
                or not 0 <= p < PAGES_PER_BLOCK:
            raise ValueError("页号越界: %r" % (p,))

    def read(self, b, p):
        """返回整页 544 字节。暂停块的页仍可读。"""
        self._check_block_page(b, p)
        with self._io_lock:
            self._fh.seek(_page_offset(b, p))
            return bytes(self._fh.read(PAGE_SIZE))

    def program(self, b, p, data):
        """把整页写入全 FF 空页；暂停块在锁外等待放行。"""
        self._check_block_page(b, p)
        if not isinstance(data, (bytes, bytearray)) or len(data) != PAGE_SIZE:
            raise ValueError("program 数据必须是 %d 字节" % PAGE_SIZE)
        # 暂停中的块：锁外等待，只阻塞涉及该块的调用
        self._resume_events[b].wait()
        with self._block_locks[b]:
            self._resume_events[b].wait()
            with self._io_lock:
                self._fh.seek(_page_offset(b, p))
                cur = self._fh.read(PAGE_SIZE)
                if cur != _FF:
                    raise CardError("页 %d:%d 非空，无法编程" % (b, p))
                self._fh.seek(_page_offset(b, p))
                self._fh.write(bytes(data))
                self._fh.flush()
                os.fsync(self._fh.fileno())

    def erase(self, b):
        """擦除整块；受理即扣额。暂停/强停在清空前四页后抛信号。"""
        if not isinstance(b, int) or isinstance(b, bool) \
                or not 0 <= b < BLOCKS:
            raise ValueError("块号越界: %r" % (b,))
        with self._block_locks[b]:
            with self._meta_lock:
                # 第 17 次请求拒绝（不扣额）
                if self._wear[b] >= ERASE_LIMIT:
                    raise CardEndOfLife(
                        "块 %d 已达 %d 次擦除上限" % (b, ERASE_LIMIT))
                mode = self._mode
                self._mode = None
                # 受理即扣额
                self._wear[b] += 1
                wear_now = self._wear[b]
            if mode in ("pause", "force"):
                with self._io_lock:
                    for p in range(4):
                        self._fh.seek(_page_offset(b, p))
                        self._fh.write(_FF)
                    self._paused = b
                    self._write_header_locked()
                self._resume_events[b].clear()
                if mode == "force":
                    # 强停：保持半擦状态，额度已扣
                    raise ForcedStop(
                        "块 %d 强停：前四页已清空，额度照计（第 %d 次）"
                        % (b, wear_now))
                # 暂停：抛信号，等待在 FTL 层锁外完成
                raise HalfErasePaused(
                    "块 %d 半擦暂停：前四页已清空，等待 resume" % b)
            # 正常整擦
            with self._io_lock:
                for p in range(PAGES_PER_BLOCK):
                    self._fh.seek(_page_offset(b, p))
                    self._fh.write(_FF)
                self._write_header_locked()

    def wear(self, b):
        """返回该块累计受理的擦除次数。"""
        if not isinstance(b, int) or isinstance(b, bool) \
                or not 0 <= b < BLOCKS:
            raise ValueError("块号越界: %r" % (b,))
        with self._meta_lock:
            return self._wear[b]

    def close(self):
        with self._io_lock:
            self._fh.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
