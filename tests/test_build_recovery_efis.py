import os
import plistlib
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import build_recovery_efis as builder


class TestBuildRecoveryEfis(unittest.TestCase):
    def test_baseline_json_schema_and_defaults(self):
        baseline = builder.load_baseline()
        self.assertEqual(baseline["min_verified_models"], 3)
        self.assertEqual(len(baseline["source"]["commit"]), 40)
        self.assertEqual(baseline["source"]["repository"], "bridgepatcher/BridgePatcher")
        self.assertEqual(baseline["source"]["t2tahoefixup_version"], "1.2.0")

    def test_builds_representative_t2_profiles_when_bridgepatcher_checkout_available(self):
        bp_env = os.environ.get("BRIDGEPATCHER_ROOT")
        if not bp_env:
            self.skipTest("BRIDGEPATCHER_ROOT not set")
        bp_root = Path(bp_env)
        baseline = builder.load_baseline()
        models = builder.dropped_t2_models(bp_root)
        self.assertEqual(tuple(models), builder.EXPECTED_DROPPED_T2_MODELS)

        for excluded in ("MacBookPro16,1", "MacPro7,1", "iMac20,1", "iMac19,1"):
            self.assertNotIn(excluded, models)
            with tempfile.TemporaryDirectory() as tmp:
                with self.assertRaises(ValueError):
                    builder.build_model_recovery_efi(excluded, bp_root, Path(tmp), baseline, ocvalidate_bin=None)

        ocvalidate = builder.resolve_ocvalidate(bp_root / "payloads")
        representative = ("Macmini8,1", "MacBookPro15,4", "MacBookAir8,1", "iMacPro1,1")
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp)
            zips = []
            for model in representative:
                zp = builder.build_model_recovery_efi(
                    model,
                    bp_root,
                    out_dir,
                    baseline,
                    release_tag="v1.0.0-rc.1",
                    ocvalidate_bin=ocvalidate,
                )
                zips.append(zp)
                prefix = f"T2-Recovery-EFI-{builder.model_slug(model)}/"
                with zipfile.ZipFile(zp) as zf:
                    cfg = plistlib.loads(zf.read(f"{prefix}EFI/OC/config.plist"))
                    self.assertIs(cfg["NVRAM"]["WriteFlash"], False)
                    self.assertEqual(cfg["Misc"]["Boot"]["LauncherOption"], "Disabled")
                    self.assertIs(cfg["PlatformInfo"]["UpdateSMBIOS"], False)
                    self.assertEqual(cfg["PlatformInfo"]["Generic"]["SystemSerialNumber"], "")
                    self.assertEqual(cfg["Misc"]["Security"]["SecureBootModel"], "Disabled")
                    self.assertEqual(cfg["NVRAM"]["Add"][builder.APPLE_BOOT_NVRAM_GUID]["csr-active-config"], b"\x03\x08\x00\x00")
                    readme = zf.read(f"{prefix}README.txt").decode("utf-8")
                    self.assertIn("NVRAM -> Delete", readme)
                    self.assertIn(baseline["source"]["release_tag"], readme)
            sums = builder.write_checksums(out_dir, zips)
            lines = sums.read_text(encoding="utf-8").strip().splitlines()
            self.assertEqual(len(lines), len(representative))


if __name__ == "__main__":
    unittest.main()
