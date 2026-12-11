"""边界与原子性测试。"""

import os
import struct
import tempfile

import sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from inkcard import open as ink_open, ZONES, CURVE_SIZE, MAX_DENSITY
from inkcard.card import FileCard


def test_spec_example(tmp):
    """题目原文示例：前四档 0,12,7,12。"""
    path = os.path.join(tmp, "ex.card")
    card = ink_open(path)
    curve = bytearray(CURVE_SIZE)
    struct.pack_into("<HHHH", curve, 0, 0, 12, 7, 12)
    curve = bytes(curve)
    card.calibrate(0, curve)
    # 阈值 10 -> 第 1 档
    assert card.mix([0], 10) == [(curve, 1)]
    # 阈值 13 -> 无达标档
    assert card.mix([0], 13) == [(curve, None)]
    card.close()
    print("spec example OK")


def test_threshold_boundaries(tmp):
    path = os.path.join(tmp, "tb.card")
    card = ink_open(path)
    curve = bytearray(CURVE_SIZE)
    struct.pack_into("<H", curve, 0, 0)
    struct.pack_into("<H", curve, 2, 65535)
    curve = bytes(curve)
    card.calibrate(1, curve)
    # t=0：第 0 档密度 0 达标
    assert card.mix([1], 0)[0][1] == 0
    # t=65535：第 1 档
    assert card.mix([1], 65535)[0][1] == 1
    # 边界阈值类型
    for bad in (-1, 65536):
        try:
            card.mix([1], bad)
            raise AssertionError
        except ValueError:
            pass
    card.close()
    print("threshold boundaries OK")


def test_bytearray_accepted(tmp):
    path = os.path.join(tmp, "ba.card")
    card = ink_open(path)
    ba = bytearray(CURVE_SIZE)
    struct.pack_into("<H", ba, 0, 100)
    assert card.calibrate(2, ba) is None
    # 读回为 bytes，内容一致
    got = card.mix([2], 100)[0]
    assert got == (bytes(ba), 0)
    assert isinstance(got[0], bytes)
    card.close()
    print("bytearray accepted OK")


def test_zone_boundaries(tmp):
    path = os.path.join(tmp, "zb.card")
    card = ink_open(path)
    c = b"\x00" * CURVE_SIZE
    card.calibrate(0, c)
    card.calibrate(95, c)
    assert card.mix([0, 95], 0) == [(c, 0), (c, 0)]
    for bad in (-1, 96):
        try:
            card.calibrate(bad, c)
            raise AssertionError
        except ValueError:
            pass
    card.close()
    print("zone boundaries OK")


def test_overwrite_keeps_latest(tmp):
    """同一区反复校正，mix 永远返回最后确认的曲线。"""
    path = os.path.join(tmp, "ow.card")
    card = ink_open(path)
    last = None
    for k in range(50):
        c = bytearray(CURVE_SIZE)
        struct.pack_into("<H", c, 0, k)
        c = bytes(c)
        card.calibrate(3, c)
        last = c
    assert card.mix([3], 0)[0][0] == last
    card.close()
    # 冷开仍是最后一条
    card2 = ink_open(path)
    assert card2.mix([3], 0)[0][0] == last
    card2.close()
    print("overwrite keeps latest OK")


def test_torn_last_calibration_atomic(tmp):
    """模拟末次校正失答：新页未编程则整条缺席，已编程则整条生效。

    直接在文件卡层面构造：写一条曲线后，手动制造一条「只有部分写入」
    的页不可表示（program 原子），因此验证的是：未完成的 calibrate
    不会留下半截映射，恢复后要么是旧曲线、要么是完整新曲线。
    """
    path = os.path.join(tmp, "torn.card")
    fc = FileCard(path)
    card = ink_open(fc)
    old = b"\x01" * CURVE_SIZE
    card.calibrate(5, old)
    # 找到当前映射页，伪造一个损坏页（非 INKP 魔数），不应影响区 5
    b, p = card._zone_page[5]
    junk = b"\x00" * 544
    # 该页非空无法直接写；换一个 FREE 页写 junk
    free_loc = None
    for x in range(16):
        for y in range(8):
            if card._state[x][y] == 3:
                free_loc = (x, y)
                break
        if free_loc:
            break
    fb, fp = free_loc
    fc.program(fb, fp, junk)
    card.close()
    # 冷开：junk 页被标 DEAD，区 5 仍是完整旧曲线
    card2 = ink_open(path)
    got = card2.mix([5], 0)[0]
    assert got is not None and got[0] == old
    card2.close()
    print("torn last calibration atomic OK")


def test_reopen_idempotent(tmp):
    """多次冷开结果稳定。"""
    path = os.path.join(tmp, "ri.card")
    card = ink_open(path)
    saved = {}
    for i in range(ZONES):
        c = bytes(((i * 3 + g) & 0xFF for g in range(CURVE_SIZE)))
        card.calibrate(i, c)
        saved[i] = c
    card.close()
    for _ in range(3):
        c2 = ink_open(path)
        for i in range(ZONES):
            assert c2.mix([i], 0)[0][0] == saved[i]
        c2.close()
    print("reopen idempotent OK")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp:
        test_spec_example(tmp)
        test_threshold_boundaries(tmp)
        test_bytearray_accepted(tmp)
        test_zone_boundaries(tmp)
        test_overwrite_keeps_latest(tmp)
        test_torn_last_calibration_atomic(tmp)
        test_reopen_idempotent(tmp)
    print("ALL EDGE TESTS PASSED")
