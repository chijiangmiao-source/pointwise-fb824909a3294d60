"""冒烟测试：基本语义 + 全班次磨损预算。"""

import os
import struct
import tempfile

from inkcard import open as ink_open, ZONES, CURVE_SIZE, ERASE_LIMIT
from inkcard.card import FileCard


def make_curve(seed):
    buf = bytearray(CURVE_SIZE)
    for g in range(256):
        struct.pack_into("<H", buf, g * 2, (seed * 7 + g * 13) & 0xFFFF)
    return bytes(buf)


def test_basic(tmp):
    path = os.path.join(tmp, "a.card")
    card = ink_open(path)
    # 未校正区
    assert card.mix([], 10) == []
    assert card.mix([0, 1], 10) == [None, None]
    # 题目示例：前四档 0,12,7,12
    curve = bytearray(CURVE_SIZE)
    struct.pack_into("<HHHH", curve, 0, 0, 12, 7, 12)
    curve = bytes(curve)
    assert card.calibrate(5, curve) is None
    r = card.mix([5, 5], 10)
    assert r[0] == (curve, 1), r[0]
    assert r[1] == (curve, 1)
    r2 = card.mix([5], 13)
    assert r2[0] == (curve, None), r2[0]
    # 阈值 0：第 0 档达标
    assert card.mix([5], 0)[0][1] == 0
    # 重复区号
    r3 = card.mix([5, 5, 5], 10)
    assert len(r3) == 3 and all(x == (curve, 1) for x in r3)
    card.close()
    print("basic OK")


def test_validation(tmp):
    path = os.path.join(tmp, "b.card")
    card = ink_open(path)
    good = b"\x00" * CURVE_SIZE
    for bad_i in (-1, 96, 1.0, "0", None, True):
        try:
            card.calibrate(bad_i, good)
            raise AssertionError("应拒绝 i=%r" % (bad_i,))
        except ValueError:
            pass
    for bad_c in (b"", b"\x00" * 511, b"\x00" * 513, bytearray(511), "x" * 512):
        try:
            card.calibrate(0, bad_c)
            raise AssertionError("应拒绝 curve len=%d" % len(bad_c))
        except ValueError:
            pass
    for bad_t in (-1, 65536, 1.0, "1", None):
        try:
            card.mix([0], bad_t)
            raise AssertionError("应拒绝 t=%r" % (bad_t,))
        except ValueError:
            pass
    try:
        card.mix("01", 10)
        raise AssertionError("应拒绝非 list ids")
    except ValueError:
        pass
    # 原曲线保持有效
    curve = make_curve(42)
    card.calibrate(7, curve)
    try:
        card.calibrate(7, b"bad")
    except ValueError:
        pass
    assert card.mix([7], 0)[0][0] == curve
    card.close()
    print("validation OK")


def test_full_shift(tmp):
    path = os.path.join(tmp, "c.card")
    fc = FileCard(path)
    card = ink_open(fc)
    curves = {}
    for i in range(ZONES):
        c = make_curve(i + 1)
        curves[i] = c
        card.calibrate(i, c)
    hot = 37
    last = curves[hot]
    for k in range(1024):
        c = make_curve(1000 + k)
        last = c
        card.calibrate(hot, c)
    # 班末逐区读到最后确认的原样
    for i in range(ZONES):
        got = card.mix([i], 0)[0]
        assert got is not None
        if i == hot:
            assert got[0] == last, "hot zone mismatch"
        else:
            assert got[0] == curves[i], "zone %d mismatch" % i
    wears = [card.wear(b) for b in range(16)]
    print("wears:", wears, "max:", max(wears), "sum:", sum(wears))
    assert max(wears) <= ERASE_LIMIT, "超过单块擦除上限"
    card.close()
    print("full shift OK")


def test_cold_reopen(tmp):
    path = os.path.join(tmp, "d.card")
    card = ink_open(path)
    saved = {}
    for i in range(ZONES):
        c = make_curve(200 + i)
        saved[i] = c
        card.calibrate(i, c)
    for k in range(300):
        c = make_curve(9000 + k)
        card.calibrate(37, c)
        saved[37] = c
    card.close()
    # 冷开
    card2 = ink_open(path)
    for i in range(ZONES):
        got = card2.mix([i], 0)[0]
        assert got is not None and got[0] == saved[i]
    # 续完剩余校正
    for k in range(724):
        c = make_curve(30000 + k)
        card2.calibrate(37, c)
        saved[37] = c
    for i in range(ZONES):
        got = card2.mix([i], 0)[0]
        assert got[0] == saved[i]
    wears = [card2.wear(b) for b in range(16)]
    assert max(wears) <= ERASE_LIMIT
    card2.close()
    print("cold reopen OK, wears:", wears)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp:
        test_basic(tmp)
        test_validation(tmp)
        test_full_shift(tmp)
        test_cold_reopen(tmp)
    print("ALL SMOKE TESTS PASSED")
