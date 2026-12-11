"""inkcard_demo —— 文件卡故障与并发实做演示。

运行：python3 -m inkcard_demo

三个场景（均使用真实文件卡）：
1. 半擦暂停：erase 清空前四页后阻塞，打印暂停时实读档号，
   另一线程并行确认非热区曲线并做两区配墨，再放行续完。
2. 强停 + 冷开：强停后重开同一文件，打印原目录读数，续完剩余校正。
3. 逐块擦除次数：打印最终每块 wear，验证均不超过 16。
"""

import os
import struct
import tempfile
import threading

from inkcard import open as ink_open, ZONES, CURVE_SIZE, ERASE_LIMIT
from inkcard.card import FileCard, ForcedStop

HOT = 37
EXTRA = 40
THRESHOLD = 10


def make_curve(seed):
    buf = bytearray(CURVE_SIZE)
    for g in range(256):
        struct.pack_into("<H", buf, g * 2, (seed * 7 + g * 13) & 0xFFFF)
    return bytes(buf)


def first_gear(curve, t):
    for g in range(256):
        if struct.unpack_from("<H", curve, g * 2)[0] >= t:
            return g
    return None


def fill_nine_six(card):
    saved = {}
    for i in range(ZONES):
        c = make_curve(i + 1)
        card.calibrate(i, c)
        saved[i] = c
    return saved


def scenario_half_erase(path):
    print("=" * 64)
    print("场景 1：半擦暂停 + 并行校正")
    print("=" * 64)
    fc = FileCard(path)
    card = ink_open(fc)
    saved = fill_nine_six(card)
    # 先写 24 条热区曲线，使下一轮分配很快触发回收擦除
    for k in range(24):
        c = make_curve(7000 + k)
        card.calibrate(HOT, c)
        saved[HOT] = c

    fc.arm_pause()
    done = threading.Event()
    errors = []

    def worker():
        try:
            for k in range(24, 1024):
                c = make_curve(7000 + k)
                card.calibrate(HOT, c)
                saved[HOT] = c
        except Exception as e:   # noqa: BLE001
            errors.append(e)
        finally:
            done.set()

    t = threading.Thread(target=worker, name="hot-writer")
    t.start()

    # 等待进入半擦暂停（工作线程阻塞在该块）
    pb = -1
    for _ in range(200):
        pb = fc.paused_block()
        if pb >= 0:
            break
        done.wait(timeout=0.1)
    assert pb >= 0, "未能在预期时间内进入半擦暂停"
    print("[暂停] 块 %d 前四页已清空并持久化，磨损已扣至 %d"
          % (pb, fc.wear(pb)))
    print("[暂停] 前四页实读是否全 FF: %s"
          % all(fc.read(pb, p) == b"\xff" * 544 for p in range(4)))
    print("[暂停] 后四页保留原内容: %s"
          % all(fc.read(pb, p) != b"\xff" * 544 for p in range(4, 8)))

    # 暂停时实读热区档号（通过只读接口，不触发分配）
    hot_curve = card.mix([HOT], THRESHOLD)[0]
    print("[暂停] 热区 %d 阈值 %d 实读档号: %s"
          % (HOT, THRESHOLD, hot_curve[1]))

    # 另一线程为热区以外的区再确认一条曲线（每班至多一次的额外校正）
    extra_curve = make_curve(55555)
    card.calibrate(EXTRA, extra_curve)
    saved[EXTRA] = extra_curve

    # 放行前完成包含两区的配墨读取（同一时点快照）
    mix_r = card.mix([HOT, EXTRA], THRESHOLD)
    print("[暂停] 两区配墨档号: 热区=%s 额外区=%s"
          % (mix_r[0][1], mix_r[1][1]))
    assert mix_r[0][0] == saved[HOT]
    assert mix_r[1][0] == extra_curve

    # 放行，工作线程续完本班剩余校正
    fc.resume()
    done.wait(timeout=30)
    t.join(timeout=5)
    assert not t.is_alive() and not errors, errors
    print("[放行] 工作线程续完，热区最终档号: %s"
          % card.mix([HOT], THRESHOLD)[0][1])
    wears = [card.wear(b) for b in range(16)]
    card.close()
    return saved, wears


def scenario_force_stop(path, saved):
    print("=" * 64)
    print("场景 2：强停 + 原目录冷开（同一班内续完）")
    print("=" * 64)
    # 新卡重建本班：96 条冷写后，热区写到第 400 条附近强停，
    # 冷开后续完到第 1024 条，全程不超过单班 16 次/块预算。
    fc = FileCard(path)
    card = ink_open(fc)
    saved = fill_nine_six(card)
    for k in range(400):
        c = make_curve(9000 + k)
        card.calibrate(HOT, c)
        saved[HOT] = c

    fc.arm_force_stop()
    stopped = False
    last_k = 399
    try:
        for k in range(400, 1024):
            c = make_curve(9000 + k)
            card.calibrate(HOT, c)
            saved[HOT] = c
            last_k = k
    except ForcedStop:
        stopped = True
    assert stopped, "未触发强停"
    pb = fc.paused_block()
    n_before = fc.wear(pb)
    print("[强停] 块 %d 前四页清空、后四页保留，磨损照计=%d；最后确认序号=%d"
          % (pb, n_before, last_k))
    card.close()

    # 冷开同一文件：所有已返回校正仍有效；失答的末次校正整条生效或缺席
    fc2 = FileCard(path)
    card2 = ink_open(fc2)
    print("[冷开] 重开原目录，逐区核对已确认曲线")
    missing = []
    for i in range(ZONES):
        got = card2.mix([i], 0)[0]
        if got is None or got[0] != saved[i]:
            missing.append(i)
    assert not missing, ("冷开数据不一致区: %s" % missing)
    print("[冷开] 全部 %d 个已校正区读数与最后确认一致；强停块磨损=%d（照计）"
          % (ZONES, fc2.wear(pb)))
    # 续完本班剩余校正（从强停后下一条到本班 1024 条上限）
    done = 0
    for k in range(last_k + 1, 1024):
        c = make_curve(9000 + k)
        card2.calibrate(HOT, c)
        saved[HOT] = c
        done += 1
    assert card2.mix([HOT], 0)[0][0] == saved[HOT]
    print("[续完] 冷开后补完本班剩余 %d 条热区曲线，读数一致" % done)
    wears = [card2.wear(b) for b in range(16)]
    card2.close()
    return wears, pb, n_before


def main():
    with tempfile.TemporaryDirectory(prefix="inkcard_demo_") as d:
        path1 = os.path.join(d, "half_erase.card")
        path2 = os.path.join(d, "force_stop.card")
        saved, wears1 = scenario_half_erase(path1)
        wears2, pb, n_before = scenario_force_stop(path2, saved)

        print("=" * 64)
        print("场景 3：逐块擦除次数")
        print("=" * 64)
        print("半擦暂停班结束 wear:", wears1)
        print("强停+冷开续完 wear :", wears2)
        for b in range(16):
            assert wears2[b] <= ERASE_LIMIT, (b, wears2[b])
        print("每块均 <= %d 次上限：是（最大 %d，总和 %d）"
              % (ERASE_LIMIT, max(wears2), sum(wears2)))
        print("强停块 %d 受理即扣额，冷开后磨损保留为 %d" % (pb, n_before))
        print("DEMO OK")


if __name__ == "__main__":
    main()
