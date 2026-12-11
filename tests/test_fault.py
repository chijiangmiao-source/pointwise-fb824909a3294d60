"""故障与并发测试：半擦暂停、强停、冷开续完、第 17 次拒绝。"""

import os
import struct
import tempfile
import threading

import sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from inkcard import open as ink_open, ZONES, CURVE_SIZE, ERASE_LIMIT
from inkcard.card import FileCard, ForcedStop, CardEndOfLife


def make_curve(seed):
    buf = bytearray(CURVE_SIZE)
    for g in range(256):
        struct.pack_into("<H", buf, g * 2, (seed * 7 + g * 13) & 0xFFFF)
    return bytes(buf)


def fill_initial(card):
    saved = {}
    for i in range(ZONES):
        c = make_curve(i + 1)
        saved[i] = c
        card.calibrate(i, c)
    return saved


def test_pause_allows_other_block(tmp):
    """半擦暂停只阻塞该块，另一线程可校正其他区并配墨。"""
    path = os.path.join(tmp, "p.card")
    fc = FileCard(path)
    card = ink_open(fc)
    saved = fill_initial(card)
    for k in range(200):
        c = make_curve(7000 + k)
        card.calibrate(37, c)
        saved[37] = c

    fc.arm_pause()
    done_evt = threading.Event()
    err_box = []

    def worker():
        try:
            # 持续写：命中暂停时该线程阻塞在 wait_resume，
            # 主线程 resume 后自动继续并写完
            for k in range(200, 1024):
                c = make_curve(7000 + k)
                card.calibrate(37, c)
                saved[37] = c
        except Exception as e:   # noqa: BLE001
            err_box.append(e)
        finally:
            done_evt.set()

    t = threading.Thread(target=worker)
    t.start()
    # 主线程轮询等待卡片进入半擦暂停（工作线程此时阻塞）
    pb = -1
    for _ in range(150):
        pb = fc.paused_block()
        if pb >= 0:
            break
        done_evt.wait(timeout=0.1)
    assert pb >= 0, "未进入半擦暂停"
    # 暂停块的页仍可读（含后四页原内容）
    assert len(fc.read(pb, 7)) == 544
    # 另一线程：为热区以外的区再确认一条曲线
    extra = make_curve(55555)
    card.calibrate(40, extra)
    saved[40] = extra
    # 放行前完成包含两区的配墨读取（同一时点快照）
    r = card.mix([37, 40], 0)
    assert r[0] is not None and r[0][0] == saved[37]
    assert r[1] is not None and r[1][0] == extra
    # 前四页确为 FF
    for p in range(4):
        assert fc.read(pb, p) == b"\xff" * 544
    wear_during = fc.wear(pb)
    assert wear_during >= 1
    # 放行，工作线程续完
    fc.resume()
    done_evt.wait(timeout=20)
    t.join(timeout=5)
    assert not t.is_alive()
    assert not err_box, err_box
    # resume 本身不重复扣额；该块累计额度只增不减且含暂停那次
    assert fc.wear(pb) >= wear_during
    # 最终数据一致
    assert card.mix([40], 0)[0][0] == extra
    wears = [card.wear(b) for b in range(16)]
    assert max(wears) <= ERASE_LIMIT, wears
    card.close()
    print("pause allows other block OK; paused block=%d wear_at_pause=%d "
          "wear_end=%d" % (pb, wear_during, fc.wear(pb)))


def test_force_stop_cold_reopen(tmp):
    """强停后冷开：已确认校正有效，可续完剩余校正。"""
    path = os.path.join(tmp, "f.card")
    fc = FileCard(path)
    card = ink_open(fc)
    saved = fill_initial(card)
    n = 150
    for k in range(n):
        c = make_curve(8000 + k)
        card.calibrate(37, c)
        saved[37] = c

    fc.arm_force_stop()
    stopped = False
    try:
        for k in range(n, 400):
            c = make_curve(8000 + k)
            card.calibrate(37, c)
            saved[37] = c
    except ForcedStop:
        stopped = True
    assert stopped, "未触发强停"
    pb = fc.paused_block()
    assert pb >= 0
    # 前四页 FF，后四页保留
    for p in range(4):
        assert fc.read(pb, p) == b"\xff" * 544
    assert fc.read(pb, 7) != b"\xff" * 544
    wear_before = fc.wear(pb)
    card.close()

    # 冷开：所有已返回校正仍有效
    fc2 = FileCard(path)
    card2 = ink_open(fc2)
    for i in range(ZONES):
        got = card2.mix([i], 0)[0]
        assert got is not None, "区 %d 丢失" % i
        assert got[0] == saved[i], "区 %d 数据不一致" % i
    # 半擦块磨损照计
    assert fc2.wear(pb) == wear_before
    # 续完本班剩余校正（凑满 1024 条热区）
    for k in range(400, 1024):
        c = make_curve(8000 + k)
        card2.calibrate(37, c)
        saved[37] = c
    for i in range(ZONES):
        got = card2.mix([i], 0)[0]
        assert got[0] == saved[i]
    wears = [card2.wear(b) for b in range(16)]
    assert max(wears) <= ERASE_LIMIT, wears
    card2.close()
    print("force stop cold reopen OK; wears:", wears)


def test_seventeenth_erase_rejected(tmp):
    """第 17 次擦除请求被拒绝，前 16 次受理。"""
    path = os.path.join(tmp, "e.card")
    fc = FileCard(path)
    page = b"\x00" * 544
    for n in range(16):
        for p in range(8):
            fc.program(0, p, page)
        fc.erase(0)
        assert fc.wear(0) == n + 1
    for p in range(8):
        fc.program(0, p, page)
    try:
        fc.erase(0)
        raise AssertionError("第 17 次擦除应被拒绝")
    except CardEndOfLife:
        pass
    assert fc.wear(0) == 16
    # 拒绝后页内容不变
    assert fc.read(0, 0) == page
    fc.close()
    print("17th erase rejected OK")


def test_concurrent_mix_snapshot(tmp):
    """并发 calibrate 时 mix 清单各项取自同一时点。"""
    path = os.path.join(tmp, "s.card")
    card = ink_open(path)
    saved = fill_initial(card)
    stop = threading.Event()
    errors = []

    def writer():
        k = 0
        try:
            while not stop.is_set():
                c = make_curve(20000 + k)
                card.calibrate(37, c)
                saved[37] = c
                k += 1
        except Exception as e:   # noqa: BLE001
            errors.append(e)

    t = threading.Thread(target=writer)
    t.start()
    try:
        for _ in range(300):
            r = card.mix([1, 37, 37, 2], 0)
            assert len(r) == 4
            assert r[0][0] == saved[1]
            assert r[3][0] == saved[2]
            # 两个重复项必须完全一致（同一快照）
            assert r[1] == r[2] and r[1] is not None
    finally:
        stop.set()
        t.join(timeout=10)
    assert not errors, errors
    card.close()
    print("concurrent mix snapshot OK")


def test_mix_during_heavy_reclaim(tmp):
    """重回收压力下 mix 快照始终自洽（重复区号结果一致）。"""
    path = os.path.join(tmp, "h.card")
    card = ink_open(path)
    fill_initial(card)
    stop = threading.Event()
    errors = []

    def writer():
        k = 0
        try:
            while not stop.is_set():
                card.calibrate(37, make_curve(40000 + k))
                # 偶尔也更新冷区，制造更多搬迁
                if k % 50 == 0:
                    card.calibrate(10, make_curve(50000 + k))
                k += 1
        except Exception as e:   # noqa: BLE001
            errors.append(e)

    t = threading.Thread(target=writer)
    t.start()
    try:
        for _ in range(500):
            r = card.mix([10, 37, 37, 10, 0], 0)
            assert r[0] == r[3]          # 同一区同一快照
            assert r[1] == r[2]
            assert all(x is not None for x in r)
    finally:
        stop.set()
        t.join(timeout=10)
    assert not errors, errors
    card.close()
    print("mix during heavy reclaim OK")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp:
        test_pause_allows_other_block(tmp)
        test_force_stop_cold_reopen(tmp)
        test_seventeenth_erase_rejected(tmp)
        test_concurrent_mix_snapshot(tmp)
        test_mix_during_heavy_reclaim(tmp)
    print("ALL FAULT TESTS PASSED")
