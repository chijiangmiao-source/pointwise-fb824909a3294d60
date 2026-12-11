#!/usr/bin/env python3
"""inkcard 统一测试入口：依次跑冒烟与故障/并发测试，失败即非零退出。"""

import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from tests import test_smoke, test_fault, test_edge


def main():
    with tempfile.TemporaryDirectory(prefix="inkcard_verify_") as tmp:
        test_smoke.test_basic(tmp)
        test_smoke.test_validation(tmp)
        test_smoke.test_full_shift(tmp)
        test_smoke.test_cold_reopen(tmp)
        test_fault.test_pause_allows_other_block(tmp)
        test_fault.test_force_stop_cold_reopen(tmp)
        test_fault.test_seventeenth_erase_rejected(tmp)
        test_fault.test_concurrent_mix_snapshot(tmp)
        test_fault.test_mix_during_heavy_reclaim(tmp)
        test_edge.test_spec_example(tmp)
        test_edge.test_threshold_boundaries(tmp)
        test_edge.test_bytearray_accepted(tmp)
        test_edge.test_zone_boundaries(tmp)
        test_edge.test_overwrite_keeps_latest(tmp)
        test_edge.test_torn_last_calibration_atomic(tmp)
        test_edge.test_reopen_idempotent(tmp)
    print("ALL VERIFY CHECKS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
