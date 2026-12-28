import hashlib
import os
import shutil
import stat
import subprocess
import tempfile
import unittest
import zipfile
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
RESTORE_SCRIPT = REPO_ROOT / "scripts" / "Restore-T2-EFI.command"


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _create_fake_release_dir(release_dir: Path, model: str, *, corrupt_zip: bool = False) -> Path:
    slug = model.replace(",", ".")
    zip_name = f"T2-Recovery-EFI-{slug}.zip"
    zip_path = release_dir / zip_name
    prefix = f"T2-Recovery-EFI-{slug}/"
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(f"{prefix}EFI/OC/OpenCore.efi", b"NEW-OC")
        zf.writestr(f"{prefix}EFI/OC/config.plist", b"<plist>NEW-CONFIG</plist>")
        zf.writestr(f"{prefix}EFI/OC/BridgeVersion.bin", b"\x15" * 32)
        zf.writestr(f"{prefix}System/Library/CoreServices/BridgeVersion.bin", b"\x15" * 32)
        if model == "iMacPro1,1":
            zf.writestr(f"{prefix}boot.efi", b"NEW-DIAGS")
            zf.writestr(f"{prefix}BridgeVersion.bin", b"\x15" * 32)
            zf.writestr(f"{prefix}System/Library/CoreServices/.diagnostics/Drivers/HardwareDrivers/Product.efi", b"PROD")
        else:
            zf.writestr(f"{prefix}System/Library/CoreServices/boot.efi", b"NEW-BOOT")
        zf.writestr(f"{prefix}README.txt", b"Test recovery README\n")

    good_sha = _sha256_bytes(zip_path.read_bytes())
    if corrupt_zip:
        zip_path.write_bytes(zip_path.read_bytes() + b"TAMPERED")
    (release_dir / "SHA256SUMS.txt").write_text(f"{good_sha}  {zip_name}\n", encoding="utf-8")
    return zip_path


def _write_shim(bin_dir: Path, name: str, script_body: str) -> None:
    p = bin_dir / name
    p.write_text("#!/bin/sh\n" + script_body, encoding="utf-8")
    p.chmod(p.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


class TestRestoreT2EfiScript(unittest.TestCase):
    def setUp(self):
        if shutil.which("zsh") is None:
            self.skipTest("zsh not installed")

    def _build_env(
        self,
        tmp: Path,
        *,
        hw_model: str = "MacBookPro15,1",
        oc_booted: bool = False,
        release_dir: Path,
        esp_internal: Path,
        esp_usb: Path,
    ) -> dict[str, str]:
        bin_dir = tmp / "shims"
        bin_dir.mkdir(exist_ok=True)

        _write_shim(
            bin_dir,
            "sysctl",
            f'if [ "$1" = "-n" ] && [ "$2" = "hw.model" ]; then echo "{hw_model}"; exit 0; fi\nexit 1\n',
        )
        if oc_booted:
            _write_shim(bin_dir, "nvram", 'echo "4D1FDA02-38C7-4A6A-9CC6-4BCCA8B30102:opencore-version\tREL-109-2026"\n')
        else:
            _write_shim(bin_dir, "nvram", "exit 1\n")

        _write_shim(
            bin_dir,
            "curl",
            f"""
out=""
url=""
while [ "$#" -gt 0 ]; do
  case "$1" in
    -o) out="$2"; shift 2 ;;
    --retry|--connect-timeout) shift 2 ;;
    -*) shift ;;
    *) url="$1"; shift ;;
  esac
done
fname="$(basename "$url")"
src="{release_dir}/$fname"
if [ ! -f "$src" ]; then exit 22; fi
cp "$src" "$out"
""",
        )

        # Portable shasum shim in case Linux test host only has sha256sum.
        if shutil.which("shasum") is None and shutil.which("sha256sum") is not None:
            _write_shim(bin_dir, "shasum", 'shift 2; exec sha256sum "$@"\n')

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
   1:       Microsoft Basic Data RECOVERY                32.0 GB    disk2s1
EOF
  exit 0
fi
if [ "$cmd" = "info" ]; then
  if [ "$dev" = "disk0s1" ]; then
    cat <<'EOF'
   Device Identifier:         disk0s1
   Volume Name:               EFI
   Mount Point:               {esp_internal}
   Type (Bundle):             msdos
   Partition Type:            EFI
   Disk Size:                 314.6 MB (314572800 Bytes)
   Device Location:           Internal
   Virtual:                   No
EOF
    exit 0
  elif [ "$dev" = "disk2s1" ]; then
    cat <<'EOF'
   Device Identifier:         disk2s1
   Volume Name:               RECOVERY
   Mount Point:               {esp_usb}
   Type (Bundle):             msdos
   Partition Type:            Microsoft Basic Data
   Disk Size:                 32.0 GB (32000000000 Bytes)
   Device Location:           External
   Virtual:                   No
EOF
    exit 0
  fi
  exit 1
fi
if [ "$cmd" = "mount" ] || [ "$cmd" = "unmount" ]; then
  exit 0
fi
exit 1
""",
        )

        env = os.environ.copy()
        env["PATH"] = f"{bin_dir}:{env.get('PATH', '')}"
        return env

    def test_interactive_menu_restores_internal_esp_backs_up_old_oc_and_preserves_windows_and_apple(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            release_dir = tmp / "release"
            release_dir.mkdir()
            esp_int = tmp / "esp_internal"
            esp_usb = tmp / "esp_usb"
            (esp_int / "EFI" / "OC").mkdir(parents=True)
            (esp_int / "EFI" / "OC" / "OpenCore.efi").write_bytes(b"BROKEN-OC")
            (esp_int / "EFI" / "OC" / "config.plist").write_bytes(
                b"<key>BridgePatcher-Version</key><string>4.0.0.2023000</string>"
            )
            (esp_int / "EFI" / "Microsoft" / "Boot").mkdir(parents=True)
            (esp_int / "EFI" / "Microsoft" / "Boot" / "bootmgfw.efi").write_bytes(b"WIN-BOOT")
            (esp_int / "EFI" / "APPLE").mkdir(parents=True)
            (esp_int / "EFI" / "APPLE" / "FIRMWARE.bin").write_bytes(b"APPLE-FW")
            (esp_int / "System" / "Library" / "CoreServices").mkdir(parents=True)
            (esp_int / "System" / "Library" / "CoreServices" / "boot.efi").write_bytes(b"OLD-BOOT")
            esp_usb.mkdir()

            _create_fake_release_dir(release_dir, "MacBookPro15,1")
            env = self._build_env(tmp, hw_model="MacBookPro15,1", release_dir=release_dir, esp_internal=esp_int, esp_usb=esp_usb)

            proc = subprocess.run(
                ["zsh", str(RESTORE_SCRIPT), "--base-url", "https://example.invalid/dl"],
                input="1\ny\n",
                text=True,
                capture_output=True,
                env=env,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")
            self.assertIn("EXISTING OPENCORE (4.0.0.2023000)", proc.stdout)
            self.assertIn("Windows - preserved", proc.stdout)
            self.assertEqual((esp_int / "EFI" / "OC" / "OpenCore.efi").read_bytes(), b"NEW-OC")
            self.assertEqual((esp_int / "System" / "Library" / "CoreServices" / "boot.efi").read_bytes(), b"NEW-BOOT")
            self.assertEqual((esp_int / "EFI" / "Microsoft" / "Boot" / "bootmgfw.efi").read_bytes(), b"WIN-BOOT")
            self.assertEqual((esp_int / "EFI" / "APPLE" / "FIRMWARE.bin").read_bytes(), b"APPLE-FW")

            backups = list((esp_int / "EFI").glob("OC-Backup-*"))
            self.assertEqual(len(backups), 1)
            self.assertEqual((backups[0] / "OpenCore.efi").read_bytes(), b"BROKEN-OC")

    def test_corrupted_sha256_aborts_before_modifying_esp(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            release_dir = tmp / "release"
            release_dir.mkdir()
            esp_int = tmp / "esp_internal"
            esp_usb = tmp / "esp_usb"
            (esp_int / "EFI" / "OC").mkdir(parents=True)
            (esp_int / "EFI" / "OC" / "OpenCore.efi").write_bytes(b"ORIG-OC")
            esp_usb.mkdir()

            _create_fake_release_dir(release_dir, "MacBookPro15,1", corrupt_zip=True)
            env = self._build_env(tmp, hw_model="MacBookPro15,1", release_dir=release_dir, esp_internal=esp_int, esp_usb=esp_usb)

            proc = subprocess.run(
                ["zsh", str(RESTORE_SCRIPT), "--device", "disk0s1", "--yes", "--base-url", "https://example.invalid/dl"],
                text=True,
                capture_output=True,
                env=env,
                check=False,
            )
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("SHA-256 mismatch", proc.stderr)
            self.assertEqual((esp_int / "EFI" / "OC" / "OpenCore.efi").read_bytes(), b"ORIG-OC")

    def test_refuses_non_dropped_t2_model_and_spoofed_opencore_boot_in_yes_mode(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            release_dir = tmp / "release"
            release_dir.mkdir()
            esp_int = tmp / "esp_internal"
            esp_usb = tmp / "esp_usb"
            esp_int.mkdir()
            esp_usb.mkdir()

            # Native Tahoe T2 Mac must be refused.
            env_native = self._build_env(tmp, hw_model="MacBookPro16,1", release_dir=release_dir, esp_internal=esp_int, esp_usb=esp_usb)
            p1 = subprocess.run(
                ["zsh", str(RESTORE_SCRIPT), "--device", "disk0s1", "--yes"],
                text=True,
                capture_output=True,
                env=env_native,
                check=False,
            )
            self.assertNotEqual(p1.returncode, 0)
            self.assertIn("not one of the 10 Tahoe-dropped Intel T2 Macs", p1.stderr)

            # OpenCore active in --yes mode without --model must be refused.
            env_oc = self._build_env(tmp, hw_model="MacBookPro15,1", oc_booted=True, release_dir=release_dir, esp_internal=esp_int, esp_usb=esp_usb)
            p2 = subprocess.run(
                ["zsh", str(RESTORE_SCRIPT), "--device", "disk0s1", "--yes"],
                text=True,
                capture_output=True,
                env=env_oc,
                check=False,
            )
            self.assertNotEqual(p2.returncode, 0)
            self.assertIn("Refusing to trust hw.model under OpenCore", p2.stderr)

    def test_dry_run_and_imacpro11_dual_dp_usb_restore(self):
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            release_dir = tmp / "release"
            release_dir.mkdir()
            esp_int = tmp / "esp_internal"
            esp_usb = tmp / "esp_usb"
            esp_int.mkdir()
            esp_usb.mkdir()

            _create_fake_release_dir(release_dir, "iMacPro1,1")
            env = self._build_env(tmp, hw_model="iMacPro1,1", release_dir=release_dir, esp_internal=esp_int, esp_usb=esp_usb)

            p_dry = subprocess.run(
                ["zsh", str(RESTORE_SCRIPT), "--device", "disk2s1", "--dry-run", "--base-url", "https://example.invalid/dl"],
                text=True,
                capture_output=True,
                env=env,
                check=False,
            )
            self.assertEqual(p_dry.returncode, 0, p_dry.stderr)
            self.assertIn("[DRY RUN]", p_dry.stdout)
            self.assertEqual(list(esp_usb.iterdir()), [])

            p_real = subprocess.run(
                ["zsh", str(RESTORE_SCRIPT), "--device", "disk2s1", "--yes", "--base-url", "https://example.invalid/dl"],
                text=True,
                capture_output=True,
                env=env,
                check=False,
            )
            self.assertEqual(p_real.returncode, 0, p_real.stderr)
            self.assertEqual((esp_usb / "boot.efi").read_bytes(), b"NEW-DIAGS")
            self.assertEqual((esp_usb / "BridgeVersion.bin").read_bytes(), b"\x15" * 32)
            self.assertEqual((esp_usb / "EFI" / "OC" / "OpenCore.efi").read_bytes(), b"NEW-OC")


if __name__ == "__main__":
    unittest.main()
