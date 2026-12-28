import json
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import test_cycle


def _make_report(num: int, model: str, tag: str, result: str, *, verified: bool = True, labels=None):
    lbls = [{"name": "hardware-test-report"}]
    if verified:
        lbls.append({"name": "verified-report"})
    for extra in labels or []:
        lbls.append({"name": extra})
    body = (
        f"### Release / RC Tag\n{tag}\n\n"
        f"### Mac Model\n{model}\n\n"
        "### Test Method\nBoth USB drop-in and Recovery Terminal Restore-T2-EFI.command\n\n"
        "### macOS Tahoe Version / Build\n26.7.6\n\n"
        f"### Overall Result\n{result}\n\n"
        "### Observations / Notes\nBooted cleanly to desktop.\n"
    )
    return {
        "number": num,
        "title": f"[Test Report] {model} - {tag}",
        "user": {"login": f"tester{num}"},
        "labels": lbls,
        "body": body,
    }


class TestRecoveryTestCycleGate(unittest.TestCase):
    def test_requires_three_distinct_verified_dropped_t2_models(self):
        reports = [
            _make_report(1, "MacBookPro15,1 (2018-2019 15-inch Polaris)", "v1.0.0-rc.1", "PASS - OK", verified=True),
            _make_report(2, "MacBookPro15,1 (2018-2019 15-inch Polaris)", "v1.0.0-rc.1", "PASS - OK", verified=True),
            _make_report(3, "Macmini8,1 (2018 Mac mini)", "v1.0.0-rc.1", "PASS - OK", verified=True),
            _make_report(4, "iMacPro1,1 (2017 iMac Pro)", "v1.0.0-rc.1", "PASS - OK", verified=False),
        ]
        ev = test_cycle.evaluate_cycle("v1.0.0-rc.1", reports)
        self.assertEqual(ev.min_verified, 3)
        self.assertEqual(ev.verified_pass_models, {"MacBookPro15,1", "Macmini8,1"})
        self.assertEqual(ev.unverified_pass_models, {"iMacPro1,1"})
        self.assertFalse(ev.ready)

        # Verifying the 3rd distinct dropped model unlocks READY.
        reports[3]["labels"].append({"name": "verified-report"})
        ev2 = test_cycle.evaluate_cycle("v1.0.0-rc.1", reports)
        self.assertEqual(len(ev2.verified_pass_models), 3)
        self.assertTrue(ev2.ready)

    def test_fail_or_partial_report_blocks_promotion(self):
        reports = [
            _make_report(1, "MacBookPro15,1", "v1.0.0-rc.1", "PASS - OK", verified=True),
            _make_report(2, "Macmini8,1", "v1.0.0-rc.1", "PASS - OK", verified=True),
            _make_report(3, "MacBookAir9,1", "v1.0.0-rc.1", "PASS - OK", verified=True),
            _make_report(4, "iMacPro1,1", "v1.0.0-rc.1", "FAIL - Black screen", verified=False),
        ]
        ev = test_cycle.evaluate_cycle("v1.0.0-rc.1", reports)
        self.assertFalse(ev.ready)
        self.assertEqual(len(ev.blocking_reports), 1)

        # Marking invalid removes the blocker.
        reports[3]["labels"].append({"name": "invalid"})
        ev2 = test_cycle.evaluate_cycle("v1.0.0-rc.1", reports)
        self.assertTrue(ev2.ready)

    def test_check_gate_cli_blocks_and_passes(self):
        with tempfile.TemporaryDirectory() as tmp:
            td = Path(tmp)
            cycles_path = td / "cycles.json"
            reports_path = td / "reports.json"
            cycles_path.write_text(
                json.dumps(
                    [
                        {
                            "number": 10,
                            "title": "Test Cycle: v1.0.0-rc.1",
                            "body": '<!-- t2recovery-cycle-meta:{"tag":"v1.0.0-rc.1","version":"1.0.0","min_verified":3} -->',
                        }
                    ]
                ),
                encoding="utf-8",
            )
            reports_path.write_text(
                json.dumps(
                    [
                        _make_report(1, "MacBookPro15,1", "v1.0.0-rc.1", "PASS", verified=True),
                        _make_report(2, "Macmini8,1", "v1.0.0-rc.1", "PASS", verified=True),
                    ]
                ),
                encoding="utf-8",
            )
            ns = type(
                "Args",
                (),
                {
                    "version": "1.0.0",
                    "cycles_json": str(cycles_path),
                    "reports_json": str(reports_path),
                    "min_verified": 3,
                    "summary": "",
                    "skip": False,
                },
            )()
            self.assertEqual(test_cycle.cmd_check_gate(ns), 1)

            reports_path.write_text(
                json.dumps(
                    [
                        _make_report(1, "MacBookPro15,1", "v1.0.0-rc.1", "PASS", verified=True),
                        _make_report(2, "Macmini8,1", "v1.0.0-rc.1", "PASS", verified=True),
                        _make_report(3, "MacBookAir8,2", "v1.0.0-rc.1", "PASS", verified=True),
                    ]
                ),
                encoding="utf-8",
            )
            self.assertEqual(test_cycle.cmd_check_gate(ns), 0)


if __name__ == "__main__":
    unittest.main()
