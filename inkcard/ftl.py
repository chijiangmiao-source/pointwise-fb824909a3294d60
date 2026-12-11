"""日志结构 FTL：在 FileCard 上实现墨区曲线的可靠存储。

页格式（544 字节）：
- 0..511   ：曲线 bytes（512）
- 512..515 ：魔数 b'INKP'
- 516..519 ：全局递增序号（uint32 小端）
- 520..523 ：墨区号（uint32 小端）
- 524..543 ：保留 FF

恢复：扫描全部页，按 (zone, seq) 取每个区最新有效曲线；
半擦块（前四页 FF、后四页非 FF）按卡片头部暂停状态识别。
"""

import struct
import threading

from .constants import (
    BLOCKS,
    PAGES_PER_BLOCK,
    PAGE_SIZE,
    CURVE_SIZE,
    ZONES,
    MAX_DENSITY,
)
from .card import (
    CardEndOfLife,
    ForcedStop,
    HalfErasePaused,
)

_PAGE_MAGIC = b"INKP"
# 页状态
_FF_BYTE = 0xFF
_LIVE, _DEAD, _FREE = 1, 2, 3
_SWAP_PERIOD = 8


class InkCard:
    """对外的墨区卡句柄。"""

    def __init__(self, card):
        self._card = card
        self._lock = threading.RLock()
        self._state = [[_FREE] * PAGES_PER_BLOCK for _ in range(BLOCKS)]
        self._zone_page = {}        # zone -> (b, p)
        self._zone_seq = {}         # zone -> 最新序号
        self._log_block = None
        self._since_cold = 0
        self._seq = 0
        self._paused_blocks = set()   # 半擦暂停中的块（不可分配/搬迁）
        self._recover()

    # ---------- 页编解码 ----------
    @staticmethod
    def _encode_page(zone, seq, curve):
        buf = bytearray(PAGE_SIZE)
        for i in range(PAGE_SIZE):
            buf[i] = _FF_BYTE
        buf[0:CURVE_SIZE] = curve
        buf[512:516] = _PAGE_MAGIC
        struct.pack_into("<I", buf, 516, seq)
        struct.pack_into("<I", buf, 520, zone)
        return bytes(buf)

    @staticmethod
    def _decode_page(data):
        if data[512:516] != _PAGE_MAGIC:
            return None
        seq = struct.unpack_from("<I", data, 516)[0]
        zone = struct.unpack_from("<I", data, 520)[0]
        if seq == 0xFFFFFFFF or zone == 0xFFFFFFFF:
            return None
        if not 0 <= zone < ZONES or seq == 0:
            return None
        return zone, seq, bytes(data[0:CURVE_SIZE])

    # ---------- 冷启动恢复 ----------
    def _recover(self):
        card = self._card
        # 冷开时可能存在强停遗留的半擦块（前四页 FF、后四页保留）
        reopened = card.reopened_paused_block()
        latest = {}   # zone -> (seq, b, p, curve)
        for b in range(BLOCKS):
            for p in range(PAGES_PER_BLOCK):
                data = card.read(b, p)
                rec = self._decode_page(data)
                if rec is None:
                    # 非编程页：FF 视为 FREE
                    self._state[b][p] = _FREE
                    continue
                zone, seq, curve = rec
                self._state[b][p] = _LIVE
                old = latest.get(zone)
                if old is None or seq > old[0]:
                    latest[zone] = (seq, b, p, curve)
        # 建立区映射，旧版本页标记 DEAD
        for zone, (seq, b, p, curve) in latest.items():
            self._zone_page[zone] = (b, p)
            self._zone_seq[zone] = seq
            self._seq = max(self._seq, seq)
        for b in range(BLOCKS):
            for p in range(PAGES_PER_BLOCK):
                if self._state[b][p] != _LIVE:
                    continue
                data = card.read(b, p)
                rec = self._decode_page(data)
                zone = rec[0]
                if self._zone_page.get(zone) != (b, p):
                    self._state[b][p] = _DEAD
        # 强停遗留半擦块：前四页 FREE（可重新编程），后四页保留原内容
        if reopened >= 0:
            for p in range(4):
                self._state[reopened][p] = _FREE
            # 告知卡：FTL 已接管，头部暂停标记可清除（磨损额度保留）
            card.clear_reopened_paused()
        # 任何含非 FF 内容但无法解码的页标 DEAD
        for b in range(BLOCKS):
            for p in range(PAGES_PER_BLOCK):
                if self._state[b][p] == _FREE:
                    data = card.read(b, p)
                    if data != b"\xff" * PAGE_SIZE:
                        self._state[b][p] = _DEAD

    # ---------- 内部工具 ----------
    def _free_count(self):
        return sum(self._state[b].count(_FREE)
                   for b in range(BLOCKS)
                   if b not in self._paused_blocks)

    def _external_free(self, victim):
        return sum(self._state[x].count(_FREE)
                   for x in range(BLOCKS)
                   if x != victim and x not in self._paused_blocks)

    def _relocate(self, victim):
        """把 victim 的 LIVE 页逐页搬到其他非暂停块的 FREE 页。

        搬迁目标排除当前日志块，避免消耗热写预留空间。
        """
        card = self._card
        for p in range(PAGES_PER_BLOCK):
            if self._state[victim][p] != _LIVE:
                continue
            data = card.read(victim, p)
            rec = self._decode_page(data)
            zone, seq, curve = rec
            tb = next(x for x in range(BLOCKS)
                      if x != victim and x not in self._paused_blocks
                      and x != self._log_block
                      and _FREE in self._state[x])
            tp = self._state[tb].index(_FREE)
            card.program(tb, tp, data)
            self._state[tb][tp] = _LIVE
            self._zone_page[zone] = (tb, tp)
            self._state[victim][p] = _DEAD

    def _do_erase(self, b):
        """擦除并同步状态。

        - 强停 ForcedStop：前四页已清空持久化，状态置前四 FREE 后四保留，
          异常上抛（本次 calibrate 整条缺席，因为新页尚未编程）。
        - 半擦暂停 HalfErasePaused：释放 FTL 锁在锁外等待放行，
          resume 完成整块擦除后重新持锁，仅阻塞涉及该块的流程。
        """
        try:
            self._card.erase(b)
        except ForcedStop:
            for p in range(4):
                self._state[b][p] = _FREE
            raise
        except HalfErasePaused:
            # 前四页已清空并持久化；暂停期间该块不参与分配/搬迁
            for p in range(4):
                self._state[b][p] = _FREE
            self._paused_blocks.add(b)
            if self._log_block == b:
                self._log_block = None
            # 锁外等待放行，使其他线程的校正/配墨能够进行
            self._lock.release()
            try:
                self._card.wait_resume(b)
            finally:
                self._lock.acquire()
            # resume 已完成后四页擦除：整块可用
            self._paused_blocks.discard(b)
        for p in range(PAGES_PER_BLOCK):
            self._state[b][p] = _FREE
        if self._log_block == b:
            self._log_block = None

    def _fault_armed(self):
        return self._card.fault_armed() is not None

    def _normal_reclaim(self):
        base = [b for b in range(BLOCKS)
                if _DEAD in self._state[b]
                and b not in self._paused_blocks]
        # 容量可行：外部 FREE 足以容纳该块 LIVE
        feasible = [b for b in base
                    if self._external_free(b) >= self._state[b].count(_LIVE)]
        if self._fault_armed():
            # 故障注入时选更安全的 victim：搬迁后至少留 2 个外部 FREE 页，
            # 保证暂停期间另一线程还能再确认一条曲线
            safe = [b for b in feasible
                    if self._external_free(b) - self._state[b].count(_LIVE)
                    >= 2]
            if safe:
                feasible = safe
        pool = feasible if feasible else base
        if not pool:
            raise CardEndOfLife("无含失效页的块可回收")
        victim = max(pool, key=lambda b:
                     (self._state[b].count(_DEAD),
                      -self._card.wear(b), -b))
        self._relocate(victim)
        self._do_erase(victim)
        self._since_cold += 1

    def _cold_swap(self):
        if self._fault_armed():
            # 暂停/强停期间避免冷交换（其 LIVE 多、外部余量小）
            return False
        cold = min(range(BLOCKS),
                   key=lambda b: (self._card.wear(b), b))
        if cold in self._paused_blocks:
            return False
        if self._external_free(cold) < self._state[cold].count(_LIVE):
            return False
        self._relocate(cold)
        self._do_erase(cold)
        self._since_cold = 0
        return True

    def _reclaim(self):
        # 两级回收：到周期先造空间再冷交换
        if self._since_cold >= _SWAP_PERIOD:
            cold = min(range(BLOCKS),
                       key=lambda b: (self._card.wear(b), b))
            if cold not in self._paused_blocks and \
                    self._external_free(cold) < \
                    self._state[cold].count(_LIVE):
                self._normal_reclaim()
            if self._cold_swap():
                return
        self._normal_reclaim()

    def _get_log_page(self):
        if self._log_block is not None \
                and self._log_block not in self._paused_blocks \
                and _FREE in self._state[self._log_block]:
            b = self._log_block
            return b, self._state[b].index(_FREE)
        # 水位线：非暂停块空闲页不足 1.5 块即回收，确保回收时
        # 当前日志块之外仍有足够 FREE 页承接搬迁
        if self._free_count() < PAGES_PER_BLOCK + 4:
            self._reclaim()
        ff = [b for b in range(BLOCKS)
              if b not in self._paused_blocks and _FREE in self._state[b]]
        # 空闲页最多、磨损最低者优先
        self._log_block = min(
            ff,
            key=lambda b: (-self._state[b].count(_FREE),
                           self._card.wear(b), b))
        b = self._log_block
        return b, self._state[b].index(_FREE)

    # ---------- 参数校验 ----------
    @staticmethod
    def _validate_zone(i):
        if not isinstance(i, int) or isinstance(i, bool) \
                or not 0 <= i < ZONES:
            raise ValueError("区号必须是 0..%d 的整数" % (ZONES - 1))

    @staticmethod
    def _validate_threshold(t):
        if not isinstance(t, int) or isinstance(t, bool) \
                or not 0 <= t <= MAX_DENSITY:
            raise ValueError("阈值必须是 0..%d 的整数" % MAX_DENSITY)

    # ---------- 公开业务接口 ----------
    def calibrate(self, i, curve):
        """保存墨区 i 的曲线。成功返回 None；参数错误抛 ValueError。"""
        self._validate_zone(i)
        if not isinstance(curve, (bytes, bytearray)) \
                or len(curve) != CURVE_SIZE:
            raise ValueError("曲线必须是 %d 字节的 bytes" % CURVE_SIZE)
        curve = bytes(curve)
        with self._lock:
            self._seq += 1
            seq = self._seq
            page = self._encode_page(i, seq, curve)
            b, p = self._get_log_page()
            # 编程是原子持久：崩溃后此页要么完整可见，要么仍为 FF
            self._card.program(b, p, page)
            self._state[b][p] = _LIVE
            old = self._zone_page.pop(i, None)
            if old is not None:
                ob, op = old
                self._state[ob][op] = _DEAD
            self._zone_page[i] = (b, p)
            self._zone_seq[i] = seq
            return None

    def mix(self, ids, t):
        """按清单顺序返回配墨结果。各项取自同一时点快照。"""
        self._validate_threshold(t)
        if not isinstance(ids, list):
            raise ValueError("ids 必须是 list")
        for x in ids:
            self._validate_zone(x)
        with self._lock:
            snapshot = dict(self._zone_page)
            result = []
            for i in ids:
                loc = snapshot.get(i)
                if loc is None:
                    result.append(None)
                    continue
                b, p = loc
                data = self._card.read(b, p)
                rec = self._decode_page(data)
                # 快照内有效页必定可解码
                _, _, curve = rec
                gear = self._first_gear(curve, t)
                result.append((curve, gear))
            return result

    @staticmethod
    def _first_gear(curve, t):
        for gear in range(256):
            d = struct.unpack_from("<H", curve, gear * 2)[0]
            if d >= t:
                return gear
        return None

    # ---------- 原始卡接口透传 ----------
    def read(self, b, p):
        return self._card.read(b, p)

    def program(self, b, p, data):
        with self._lock:
            self._card.program(b, p, data)

    def erase(self, b):
        with self._lock:
            self._card.erase(b)

    def wear(self, b):
        return self._card.wear(b)

    def close(self):
        self._card.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def open(card):
    """打开新卡或接着使用原卡。

    card 可以是文件路径（str/os.PathLike）或已实现
    read/program/erase/wear 的卡对象。
    """
    import os
    from .card import FileCard
    if isinstance(card, (str, os.PathLike)):
        card = FileCard(card)
    return InkCard(card)
