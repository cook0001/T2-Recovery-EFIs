# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026 Daniel Cook (cook0001). All Rights Reserved.

import hashlib
import os
import plistlib
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
HELPER_SCRIPT = REPO_ROOT / "scripts" / "T2-S4-Sleep-Test.command"
APPLE_NVRAM_GUID = "7C436110-AB2A-4BBB-A880-FE41995C9F82"


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _write_shim(bin_dir: Path, name: str, body: str) -> Path:
    p = bin_dir / name
    p.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    p.chmod(p.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    return p


def _write_python_plist_shims(bin_dir: Path) -> tuple[str, str]:
    """Provide stdlib plistlib shims when running unit tests on Linux."""
    py = sys.executable
    plutil_path = bin_dir / "plutil"
    plutil_path.write_text(
        f"#!{py}\n"
        "import plistlib, sys\n"
        "args = sys.argv[1:]\n"
        "if args and args[0] == '-lint':\n"
        "    with open(args[1], 'rb') as f:\n"
        "        plistlib.load(f)\n"
        "    print(f'{args[1]}: OK')\n"
        "    sys.exit(0)\n"
        "if len(args) >= 5 and args[0] == '-convert' and args[1] == 'xml1' and args[2] == '-o':\n"
        "    with open(args[4], 'rb') as f:\n"
        "        obj = plistlib.load(f)\n"
        "    with open(args[3], 'wb') as f:\n"
        "        plistlib.dump(obj, f, fmt=plistlib.FMT_XML, sort_keys=True)\n"
        "    sys.exit(0)\n"
        "sys.exit(2)\n",
        encoding="utf-8",
    )
    plutil_path.chmod(0o755)

    pb_path = bin_dir / "PlistBuddy"
    pb_path.write_text(
        f"#!{py}\n"
        "import plistlib, sys\n"
        "if len(sys.argv) != 4 or sys.argv[1] != '-c':\n"
        "    sys.exit(2)\n"
        "cmd_str, plist_path = sys.argv[2], sys.argv[3]\n"
        "parts = cmd_str.split()\n"
        "op = parts[0]\n"
        "keypath = [p for p in parts[1].split(':') if p != '']\n"
        "with open(plist_path, 'rb') as f:\n"
        "    data = plistlib.load(f)\n"
        "def walk(obj, keys):\n"
        "    cur = obj\n"
        "    for k in keys:\n"
        "        if isinstance(cur, list):\n"
        "            idx = int(k)\n"
        "            cur = cur[idx]\n"
        "        else:\n"
        "            cur = cur[k]\n"
        "    return cur\n"
        "try:\n"
        "    if op == 'Print':\n"
        "        val = walk(data, keypath)\n"
        "        if isinstance(val, bool):\n"
        "            print('true' if val else 'false')\n"
        "        elif isinstance(val, list):\n"
        "            print('Array {')\n"
        "            for x in val:\n"
        "                print(f'    {x}')\n"
        "            print('}')\n"
        "        else:\n"
        "            print(val)\n"
        "        sys.exit(0)\n"
        "    elif op == 'Set':\n"
        "        parent = walk(data, keypath[:-1])\n"
        "        k = keypath[-1]\n"
        "        if isinstance(parent, list):\n"
        "            k = int(k)\n"
        "        elif k not in parent:\n"
        "            sys.exit(1)\n"
        "        raw = ' '.join(parts[2:])\n"
        "        if isinstance(parent[k], bool):\n"
        "            parent[k] = raw.lower() == 'true'\n"
        "        else:\n"
        "            parent[k] = raw\n"
        "    elif op == 'Add':\n"
        "        parent = walk(data, keypath[:-1])\n"
        "        k, typ, raw = keypath[-1], parts[2], ' '.join(parts[3:])\n"
        "        parent[k] = (raw.lower() == 'true') if typ == 'bool' else raw\n"
        "    elif op == 'Delete':\n"
        "        parent = walk(data, keypath[:-1])\n"
        "        k = keypath[-1]\n"
        "        if isinstance(parent, list):\n"
        "            del parent[int(k)]\n"
        "        else:\n"
        "            del parent[k]\n"
        "    else:\n"
        "        sys.exit(2)\n"
        "except Exception:\n"
        "    sys.exit(1)\n"
        "with open(plist_path, 'wb') as f:\n"
        "    plistlib.dump(data, f, fmt=plistlib.FMT_XML, sort_keys=True)\n",
        encoding="utf-8",
    )
    pb_path.chmod(0o755)
    return str(pb_path), str(plutil_path)


def _make_beta24_config() -> dict:
    return {
        "Booter": {
            "Quirks": {
                "ForceBooterSignature": False,
                "ProtectSecureBoot": False,
            }
        },
        "Misc": {
            "Boot": {
                "HibernateMode": "None",
                "HibernateSkipsPicker": False,
                "LauncherOption": "Full",
                "PickerMode": "External",
            },
            "Debug": {
                "DisableWatchDog": False,
                "Target": 3,
            },
        },
        "NVRAM": {
            "Delete": {
                APPLE_NVRAM_GUID: [
                    "boot-args",
                    "csr-active-config",
                    "amfi-allow-arguments",
                    "boot-image",
                    "boot-image-key",
                    "boot-signature",
                    "IOHibernateRTCVariables",
                ]
            },
            "WriteFlash": True,
        },
        "PlatformInfo": {
            "Generic": {
                "MLB": "C0281234567J12345",
                "ROM": b"\x11\x22\x33\x44\x55\x66",
                "SystemProductName": "MacBookPro15,1",
                "SystemSerialNumber": "C02X1234KGYG",
                "SystemUUID": "11111111-2222-3333-4444-555555555555",
            },
            "UpdateSMBIOS": False,
        },
        "UEFI": {
            "ConnectDrivers": True,
            "Drivers": [{"Path": "OpenRuntime.efi", "Enabled": True}],
        },
    }


def _populate_esp(esp_dir: Path, cfg: dict) -> Path:
    (esp_dir / "EFI" / "OC").mkdir(parents=True, exist_ok=True)
    (esp_dir / "EFI" / "BOOT").mkdir(parents=True, exist_ok=True)
    (esp_dir / "System" / "Library" / "CoreServices").mkdir(parents=True, exist_ok=True)
    (esp_dir / "EFI" / "OC" / "OpenCore.efi").write_bytes(b"OC-1.0.9-NIGHTLY")
    (esp_dir / "EFI" / "BOOT" / "BOOTx64.efi").write_bytes(b"BOOTX64")
    (esp_dir / "System" / "Library" / "CoreServices" / "boot.efi").write_bytes(b"BOOT-EFI")
    (esp_dir / "EFI" / "OC" / "BridgeVersion.bin").write_bytes(b"\x15" * 16)
    cfg_path = esp_dir / "EFI" / "OC" / "config.plist"
    with cfg_path.open("wb") as f:
        plistlib.dump(cfg, f, fmt=plistlib.FMT_XML, sort_keys=True)
    return cfg_path


class TestT2S4SleepTestScript(unittest.TestCase):
    def setUp(self):
        if shutil.which("zsh") is None:
            self.skipTest("zsh not installed")

    def _build_env(
        self,
        tmp: Path,
        *,
        esp_internal: Path,
        esp_usb: Path,
        apfs_usb: Path | None = None,
        pmset_log_file: Path | None = None,
    ) -> dict[str, str]:
        bin_dir = tmp / "shims"
        bin_dir.mkdir(exist_ok=True)

        if shutil.which("shasum") is None and shutil.which("sha256sum") is not None:
            _write_shim(bin_dir, "shasum", 'shift 2; exec sha256sum "$@"\n')

        _write_shim(
            bin_dir,
            "sysctl",
            'if [ "$1" = "-n" ] && [ "$2" = "hw.model" ]; then echo "MacBookPro15,1"; exit 0; fi\nexit 1\n',
        )
        _write_shim(
            bin_dir,
            "sw_vers",
            'if [ "$1" = "-productVersion" ]; then echo "26.7.4"; elif [ "$1" = "-buildVersion" ]; then echo "25G429"; else echo "ProductVersion: 26.7.4"; fi\n',
        )
        _write_shim(
            bin_dir,
            "scutil",
            'echo "TestHostSecretName"\n',
        )
        _write_shim(
            bin_dir,
            "nvram",
            f"""
case "$1" in
  4D1FDA02-38C7-4A6A-9CC6-4BCCA8B30102:opencore-version)
    printf '4D1FDA02-38C7-4A6A-9CC6-4BCCA8B30102:opencore-version\\tREL-109-2026-12-20\\n'
    ;;
  {APPLE_NVRAM_GUID}:boot-args)
    printf '{APPLE_NVRAM_GUID}:boot-args\\tkeepsysms=1 -lilubetaall\\n'
    ;;
  {APPLE_NVRAM_GUID}:boot-image-key)
    printf '{APPLE_NVRAM_GUID}:boot-image-key\\tSUPER_SECRET_HIBERNATE_KEY_BYTES_DO_NOT_LEAK\\n'
    ;;
  *)
    exit 1
    ;;
esac
""",
        )
        pm_rec = str(pmset_log_file) if pmset_log_file else str(tmp / "pmset_calls.log")
        _write_shim(
            bin_dir,
            "pmset",
            f"""
echo "pmset $*" >> "{pm_rec}"
if [ "$1" = "-g" ] && [ "$2" = "log" ]; then
  echo "2027-01-02 01:00:00 -0600 Sleep Entering Sleep state due to Clamshell Sleep"
  echo "2027-01-02 01:04:00 -0600 Wake Wake from Standby [CDNVA]"
elif [ "$1" = "-g" ]; then
  echo " hibernatemode        3"
  echo " standby              1"
  echo " standbydelaylow      60"
  echo " standbydelayhigh     60"
fi
exit 0
""",
        )
        _write_shim(
            bin_dir,
            "system_profiler",
            """
cat <<'EOF'
      Model Name: MacBook Pro
      Model Identifier: MacBookPro15,1
      System Firmware Version: 2103.160.2.0.0 (iBridge: 24.16.6005.0.0,0)
      Serial Number (system): C02X1234KGYG
      Hardware UUID: AAAAAAAA-BBBB-CCCC-DDDD-EEEEEEEEEEEE
      Provisioning UDID: AAAAAAAA-BBBB-CCCC-DDDD-EEEEEEEEEEEE
EOF
""",
        )
        _write_shim(
            bin_dir,
            "ioreg",
            'echo "  \\"CycleCount\\" = 320"\necho "  \\"DesignCapacity\\" = 7336"\n',
        )
        _write_shim(
            bin_dir,
            "log",
            'echo "2027-01-02 01:04:00 Df kernel[0:0] PMRD: Wake from S4; MAC aa:bb:cc:dd:ee:ff; path /Users/krupakar07/test"\n',
        )

        apfs_block = ""
        if apfs_usb is not None:
            apfs_block = f"""
  elif [ "$dev" = "disk3s1" ] || [ "$dev" = "{apfs_usb}" ]; then
    cat <<'EOF'
   Device Identifier:         disk3s1
   Volume Name:               APFS_EXT
   Mount Point:               {apfs_usb}
   Type (Bundle):             apfs
   Partition Type:            Apple_APFS
   Device Location:           External
   Virtual:                   No
EOF
    exit 0
"""

        _write_shim(
            bin_dir,
            "diskutil",
            f"""
cmd="$1"
dev="$2"
if [ "$cmd" = "list" ]; then
  cat <<'EOF'
/dev/disk0 (internal, physical):
   #:                       TYPE NAME                    SIZE       IDENTIFIER
   0:      GUID_partition_scheme                        *500.3 GB   disk0
   1:                        EFI EFI                     314.6 MB   disk0s1
   2:                 Apple_APFS Container disk1         499.9 GB   disk0s2
/dev/disk2 (external, physical):
   #:                       TYPE NAME                    SIZE       IDENTIFIER
   0:      GUID_partition_scheme                        *32.0 GB    disk2
   1:       Microsoft Basic Data RESCUE                  32.0 GB    disk2s1
EOF
  exit 0
fi
if [ "$cmd" = "info" ]; then
  if [ "$dev" = "disk0s1" ] || [ "$dev" = "/dev/disk0s1" ]; then
    cat <<'EOF'
   Device Identifier:         disk0s1
   Volume Name:               EFI
   Mount Point:               {esp_internal}
   Type (Bundle):             msdos
   Partition Type:            EFI
   Device Location:           Internal
   Virtual:                   No
EOF
    exit 0
  elif [ "$dev" = "disk2s1" ] || [ "$dev" = "/dev/disk2s1" ] || [ "$dev" = "{esp_usb}" ]; then
    cat <<'EOF'
   Device Identifier:         disk2s1
   Volume Name:               RESCUE
   Mount Point:               {esp_usb}
   Type (Bundle):             msdos
   Partition Type:            Microsoft Basic Data
   Device Location:           External
   Virtual:                   No
EOF
    exit 0
{apfs_block}
  fi
  exit 1
fi
if [ "$cmd" = "mount" ] || [ "$cmd" = "unmount" ]; then
  exit 0
fi
exit 1
""",
        )

        diag_dir = tmp / "diag_reports"
        diag_dir.mkdir(exist_ok=True)
        env = os.environ.copy()
        env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"
        env["T2_S4_ALLOW_NONROOT"] = "1"
        env["T2_S4_DIAG_DIR"] = str(diag_dir)
        env["USER"] = "krupakar07"

        # Use real macOS PlistBuddy + plutil on macOS unless T2_S4_FORCE_SHIM=1 (to test Linux CI shims).
        if os.environ.get("T2_S4_FORCE_SHIM") == "1" or not (
            Path("/usr/libexec/PlistBuddy").is_file() and Path("/usr/bin/plutil").is_file()
        ):
            pb_bin, plutil_bin = _write_python_plist_shims(bin_dir)
            env["PLISTBUDDY_BIN"] = pb_bin
            env["PLUTIL_BIN"] = plutil_bin
        return env

    def test_backup_and_usb_escape_hatch_safety_guards(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            esp_int = tmp / "esp_int"
            esp_usb = tmp / "esp_usb"
            apfs_usb = tmp / "apfs_usb"
            state_dir = tmp / "state"
            esp_usb.mkdir()
            apfs_usb.mkdir()

            cfg_path = _populate_esp(esp_int, _make_beta24_config())
            orig_sha = _sha256_bytes(cfg_path.read_bytes())
            env = self._build_env(tmp, esp_internal=esp_int, esp_usb=esp_usb, apfs_usb=apfs_usb)

            # Backup + FAT32 USB rescue copy
            proc = subprocess.run(
                ["zsh", str(HELPER_SCRIPT), "backup", "--usb", str(esp_usb), "--state-dir", str(state_dir), "--yes"],
                text=True,
                capture_output=True,
                env=env,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")

            # Verify immutable baseline mirrors on both local disk and ESP
            esp_bak = esp_int / "EFI" / "OC" / "config.plist.t2s4-baseline.bak"
            local_bak = state_dir / "baseline" / "EFI" / "OC" / "config.plist"
            self.assertTrue(esp_bak.is_file())
            self.assertTrue(local_bak.is_file())
            self.assertEqual(_sha256_bytes(esp_bak.read_bytes()), orig_sha)
            self.assertEqual(_sha256_bytes(local_bak.read_bytes()), orig_sha)

            # Verify USB copy has LauncherOption=Disabled while internal baseline keeps Full
            usb_cfg = plistlib.loads((esp_usb / "EFI" / "OC" / "config.plist").read_bytes())
            int_cfg = plistlib.loads(cfg_path.read_bytes())
            self.assertEqual(usb_cfg["Misc"]["Boot"]["LauncherOption"], "Disabled")
            self.assertEqual(int_cfg["Misc"]["Boot"]["LauncherOption"], "Full")
            self.assertEqual((esp_usb / "EFI" / "OC" / "OpenCore.efi").read_bytes(), b"OC-1.0.9-NIGHTLY")
            self.assertTrue((esp_usb / "T2-S4-Sleep-Test.command").is_file())

            # Must refuse internal disk as USB target
            p_int = subprocess.run(
                ["zsh", str(HELPER_SCRIPT), "backup", "--usb", "disk0s1", "--state-dir", str(state_dir), "--yes"],
                text=True,
                capture_output=True,
                env=env,
                check=False,
            )
            self.assertNotEqual(p_int.returncode, 0)
            self.assertIn("non-external", p_int.stderr)

            # Must refuse APFS external disk as USB target
            p_apfs = subprocess.run(
                ["zsh", str(HELPER_SCRIPT), "backup", "--usb", "disk3s1", "--state-dir", str(state_dir), "--yes"],
                text=True,
                capture_output=True,
                env=env,
                check=False,
            )
            self.assertNotEqual(p_apfs.returncode, 0)
            self.assertIn("MS-DOS (FAT32)", p_apfs.stderr)

    def test_apply_b1_b2_baseline_invariants_and_immutable_baseline_recovery(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            esp_int = tmp / "esp_int"
            esp_usb = tmp / "esp_usb"
            state_dir = tmp / "state"
            esp_usb.mkdir()

            orig_cfg = _make_beta24_config()
            cfg_path = _populate_esp(esp_int, orig_cfg)
            orig_sha = _sha256_bytes(cfg_path.read_bytes())
            env = self._build_env(tmp, esp_internal=esp_int, esp_usb=esp_usb)

            # Apply Test B1
            p_b1 = subprocess.run(
                ["zsh", str(HELPER_SCRIPT), "apply", "b1", "--state-dir", str(state_dir), "--yes"],
                text=True,
                capture_output=True,
                env=env,
                check=False,
            )
            self.assertEqual(p_b1.returncode, 0, f"STDOUT:\n{p_b1.stdout}\nSTDERR:\n{p_b1.stderr}")
            b1_cfg = plistlib.loads(cfg_path.read_bytes())
            self.assertIs(b1_cfg["UEFI"]["ConnectDrivers"], False)
            self.assertIs(b1_cfg["Misc"]["Debug"]["DisableWatchDog"], True)
            self.assertIs(b1_cfg["Booter"]["Quirks"]["ForceBooterSignature"], False)
            self.assertIs(b1_cfg["Misc"]["Boot"]["HibernateSkipsPicker"], False)
            self.assertEqual(
                b1_cfg["NVRAM"]["Delete"][APPLE_NVRAM_GUID],
                orig_cfg["NVRAM"]["Delete"][APPLE_NVRAM_GUID],
            )

            p_st1 = subprocess.run(
                ["zsh", str(HELPER_SCRIPT), "status", "--state-dir", str(state_dir)],
                text=True,
                capture_output=True,
                env=env,
                check=False,
            )
            self.assertEqual(p_st1.returncode, 0, p_st1.stderr)
            self.assertIn("Active EFI profile: b1", p_st1.stdout)

            # Apply Test B2 directly after B1
            p_b2 = subprocess.run(
                ["zsh", str(HELPER_SCRIPT), "apply", "b2", "--state-dir", str(state_dir), "--yes"],
                text=True,
                capture_output=True,
                env=env,
                check=False,
            )
            self.assertEqual(p_b2.returncode, 0, f"STDOUT:\n{p_b2.stdout}\nSTDERR:\n{p_b2.stderr}")
            b2_cfg = plistlib.loads(cfg_path.read_bytes())
            self.assertIs(b2_cfg["UEFI"]["ConnectDrivers"], False)
            self.assertIs(b2_cfg["Misc"]["Debug"]["DisableWatchDog"], True)
            self.assertEqual(b2_cfg["Misc"]["Boot"]["HibernateMode"], "None")
            self.assertIs(b2_cfg["Booter"]["Quirks"]["ForceBooterSignature"], True)
            self.assertIs(b2_cfg["Misc"]["Boot"]["HibernateSkipsPicker"], True)
            self.assertEqual(
                b2_cfg["NVRAM"]["Delete"][APPLE_NVRAM_GUID],
                ["boot-args", "csr-active-config", "amfi-allow-arguments"],
            )
            # Unrelated keys preserved identically
            self.assertEqual(b2_cfg["PlatformInfo"], orig_cfg["PlatformInfo"])
            self.assertEqual(b2_cfg["UEFI"]["Drivers"], orig_cfg["UEFI"]["Drivers"])

            # Running backup while on B2 must NOT overwrite immutable baseline
            p_bak2 = subprocess.run(
                ["zsh", str(HELPER_SCRIPT), "backup", "--state-dir", str(state_dir), "--yes"],
                text=True,
                capture_output=True,
                env=env,
                check=False,
            )
            self.assertEqual(p_bak2.returncode, 0, p_bak2.stderr)
            self.assertEqual(
                _sha256_bytes((state_dir / "baseline" / "EFI" / "OC" / "config.plist").read_bytes()),
                orig_sha,
            )

            # Wipe local state dir; switching back to B1 must recover baseline from ESP mirror
            shutil.rmtree(state_dir)
            p_b1_again = subprocess.run(
                ["zsh", str(HELPER_SCRIPT), "apply", "b1", "--state-dir", str(state_dir), "--yes"],
                text=True,
                capture_output=True,
                env=env,
                check=False,
            )
            self.assertEqual(p_b1_again.returncode, 0, p_b1_again.stderr)
            b1_restored = plistlib.loads(cfg_path.read_bytes())
            self.assertIs(b1_restored["Booter"]["Quirks"]["ForceBooterSignature"], False)
            self.assertIn("boot-image", b1_restored["NVRAM"]["Delete"][APPLE_NVRAM_GUID])

    def test_rollback_works_in_recovery_without_plutil_or_plistbuddy_and_rejects_tampered_backup(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            esp_int = tmp / "esp_int"
            esp_usb = tmp / "esp_usb"
            state_dir = tmp / "state"
            esp_usb.mkdir()

            cfg_path = _populate_esp(esp_int, _make_beta24_config())
            orig_bytes = cfg_path.read_bytes()
            env = self._build_env(tmp, esp_internal=esp_int, esp_usb=esp_usb)

            p_b2 = subprocess.run(
                ["zsh", str(HELPER_SCRIPT), "apply", "b2", "--state-dir", str(state_dir), "--yes"],
                text=True,
                capture_output=True,
                env=env,
                check=False,
            )
            self.assertEqual(p_b2.returncode, 0, p_b2.stderr)
            self.assertNotEqual(cfg_path.read_bytes(), orig_bytes)

            # Simulate macOS Recovery Terminal: no PlistBuddy, no plutil, no local state dir
            shutil.rmtree(state_dir)
            rec_env = env.copy()
            rec_env["PLISTBUDDY_BIN"] = "/nonexistent/PlistBuddy"
            rec_env["PLUTIL_BIN"] = "/nonexistent/plutil"

            p_rb = subprocess.run(
                ["zsh", str(HELPER_SCRIPT), "rollback", "--no-pmset", "--state-dir", str(state_dir)],
                text=True,
                capture_output=True,
                env=rec_env,
                check=False,
            )
            self.assertEqual(p_rb.returncode, 0, f"STDOUT:\n{p_rb.stdout}\nSTDERR:\n{p_rb.stderr}")
            self.assertEqual(cfg_path.read_bytes(), orig_bytes)

            # Tampered ESP backup must fail SHA-256 check
            (esp_int / "EFI" / "OC" / "config.plist.t2s4-baseline.bak").write_bytes(b"CORRUPTED")
            p_bad = subprocess.run(
                ["zsh", str(HELPER_SCRIPT), "rollback", "--no-pmset", "--state-dir", str(state_dir)],
                text=True,
                capture_output=True,
                env=rec_env,
                check=False,
            )
            self.assertNotEqual(p_bad.returncode, 0)
            self.assertIn("SHA-256 mismatch", p_bad.stderr)
            self.assertEqual(cfg_path.read_bytes(), orig_bytes)

    def test_optional_ocvalidate_diff_check_and_fail_closed(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            esp_int = tmp / "esp_int"
            esp_usb = tmp / "esp_usb"
            state_dir = tmp / "state"
            esp_usb.mkdir()

            cfg_path = _populate_esp(esp_int, _make_beta24_config())
            orig_bytes = cfg_path.read_bytes()
            env = self._build_env(tmp, esp_internal=esp_int, esp_usb=esp_usb)

            # Fake ocvalidate with identical pre-existing warning on both -> PASS
            oc_same = _write_shim(
                tmp,
                "ocvalidate_same",
                'echo "Misc->BlessOverride: redundant!"\necho "Completed validating $1 in 1 ms."\nexit 1\n',
            )
            p_ok = subprocess.run(
                [
                    "zsh", str(HELPER_SCRIPT), "apply", "b1",
                    "--ocvalidate", str(oc_same),
                    "--state-dir", str(state_dir), "--yes",
                ],
                text=True,
                capture_output=True,
                env=env,
                check=False,
            )
            self.assertEqual(p_ok.returncode, 0, f"STDOUT:\n{p_ok.stdout}\nSTDERR:\n{p_ok.stderr}")

            # Fake ocvalidate reporting a new error on candidate -> FAIL CLOSED
            oc_fail = _write_shim(
                tmp,
                "ocvalidate_fail",
                'if echo "$1" | grep -q "baseline"; then echo "Completed validating $1 in 1 ms."; exit 0; fi\necho "CheckBooter returns 1 error!"\nexit 1\n',
            )
            b1_bytes = cfg_path.read_bytes()
            p_fail = subprocess.run(
                [
                    "zsh", str(HELPER_SCRIPT), "apply", "b2",
                    "--ocvalidate", str(oc_fail),
                    "--state-dir", str(state_dir), "--yes",
                ],
                text=True,
                capture_output=True,
                env=env,
                check=False,
            )
            self.assertNotEqual(p_fail.returncode, 0)
            self.assertIn("ocvalidate reported new issues", p_fail.stderr)
            self.assertEqual(cfg_path.read_bytes(), b1_bytes)
            self.assertNotEqual(b1_bytes, orig_bytes)

    def test_pmset_helpers_and_collect_redaction(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            esp_int = tmp / "esp_int"
            esp_usb = tmp / "esp_usb"
            state_dir = tmp / "state"
            pmset_log = tmp / "pmset_calls.log"
            out_report = tmp / "report.txt"
            esp_usb.mkdir()

            _populate_esp(esp_int, _make_beta24_config())
            (esp_int / "opencore-2027-01-02-010000.txt").write_text(
                "00:000 00:000 OC: Booted Beta 24; Serial Number: C02X1234KGYG\n",
                encoding="utf-8",
            )
            env = self._build_env(tmp, esp_internal=esp_int, esp_usb=esp_usb, pmset_log_file=pmset_log)
            # Also drop a huge single-line JSON panic file to prove stackshot blobs are omitted & capped
            big_blob = "A" * 200000
            (Path(env["T2_S4_DIAG_DIR"]) / "Sleep Wake failure_2027-01-02.panic").write_text(
                f'{{"macOSProcessedStackshotData":"{big_blob}","macOSPanicString":"Sleep Wake failure in EFI 0x04000030 0x0000001f"}}\n',
                encoding="utf-8",
            )

            subprocess.run(
                ["zsh", str(HELPER_SCRIPT), "apply", "b2", "--state-dir", str(state_dir), "--yes"],
                text=True, capture_output=True, env=env, check=True,
            )
            subprocess.run(
                ["zsh", str(HELPER_SCRIPT), "pmset-test", "--delay", "90", "--state-dir", str(state_dir)],
                text=True, capture_output=True, env=env, check=True,
            )
            subprocess.run(
                ["zsh", str(HELPER_SCRIPT), "pmset-safe", "--state-dir", str(state_dir)],
                text=True, capture_output=True, env=env, check=True,
            )
            calls = pmset_log.read_text(encoding="utf-8")
            self.assertIn("pmset -b hibernatemode 3 standby 1 standbydelaylow 90 standbydelayhigh 90", calls)
            self.assertIn("pmset -a hibernatemode 0 standby 0", calls)

            p_col = subprocess.run(
                ["zsh", str(HELPER_SCRIPT), "collect", "--state-dir", str(state_dir), "--out", str(out_report)],
                text=True,
                capture_output=True,
                env=env,
                check=False,
            )
            self.assertEqual(p_col.returncode, 0, f"STDOUT:\n{p_col.stdout}\nSTDERR:\n{p_col.stderr}")
            report = out_report.read_text(encoding="utf-8")

            # Verify expected technical details are present
            self.assertIn("Active profile: b2", report)
            self.assertIn("opencore-2027-01-02-010000.txt", report)
            self.assertIn("boot-image-key: PRESENT", report)
            self.assertIn(APPLE_NVRAM_GUID, report)
            self.assertIn("PMRD: Wake from S4", report)
            self.assertIn("Sleep Wake failure in EFI 0x04000030 0x0000001f", report)
            self.assertIn('"macOSProcessedStackshotData":"<OMITTED>"', report)
            self.assertLess(len(report), 65536)

            # Verify ALL sensitive values were redacted
            self.assertNotIn("C02X1234KGYG", report)
            self.assertNotIn("AAAAAAAA-BBBB-CCCC-DDDD-EEEEEEEEEEEE", report)
            self.assertNotIn("SUPER_SECRET_HIBERNATE_KEY_BYTES_DO_NOT_LEAK", report)
            self.assertNotIn("aa:bb:cc:dd:ee:ff", report)
            self.assertNotIn("krupakar07", report)
            self.assertNotIn("TestHostSecretName", report)


if __name__ == "__main__":
    unittest.main()
