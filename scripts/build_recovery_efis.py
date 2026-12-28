#!/usr/bin/env python3
"""
build_recovery_efis.py: Deterministically build and validate per-model USB-safe
Recovery EFI archives for the 10 Intel T2 Macs dropped from macOS 26 Tahoe,
pinned to a hardware-verified BridgePatcher baseline in baseline.json.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import os
import platform
import plistlib
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_BASELINE_PATH = REPO_ROOT / "baseline.json"

APPLE_BOOT_NVRAM_GUID = "7C436110-AB2A-4BBB-A880-FE41995C9F82"
APPLE_SECURE_BOOT_GUID = "94B73556-2197-4702-82A8-3E1337DAFBFB"

EXPECTED_DROPPED_T2_MODELS = (
    "MacBookAir8,1",
    "MacBookAir8,2",
    "MacBookAir9,1",
    "MacBookPro15,1",
    "MacBookPro15,2",
    "MacBookPro15,3",
    "MacBookPro15,4",
    "MacBookPro16,3",
    "Macmini8,1",
    "iMacPro1,1",
)

DROPPED_WIFI_MODELS = frozenset(
    {
        "MacBookAir8,1",
        "MacBookAir8,2",
        "MacBookAir9,1",
        "MacBookPro15,4",
        "MacBookPro16,3",
    }
)

PROVIDE_CURRENT_CPU_INFO_MODELS = frozenset(
    {
        "MacBookAir8,1",
        "MacBookAir8,2",
    }
)

DUAL_DP_MODELS = frozenset({"iMacPro1,1"})

FIXED_ZIP_DATE = (2025, 1, 1, 0, 0, 0)
SEMVER_RE = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+$")
COMMIT_SHA_RE = re.compile(r"^[0-9a-f]{40}$")


def model_slug(model: str) -> str:
    return model.replace(",", ".")


def recovery_archive_name(model: str) -> str:
    return f"T2-Recovery-EFI-{model_slug(model)}.zip"


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def load_baseline(path: Path = DEFAULT_BASELINE_PATH) -> dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8"))
    version = str(data.get("version", ""))
    if not SEMVER_RE.match(version):
        raise ValueError(f"baseline.json version must be X.Y.Z, got {version!r}")

    min_verified = data.get("min_verified_models")
    if not isinstance(min_verified, int) or not (1 <= min_verified <= 10):
        raise ValueError(f"baseline.json min_verified_models must be 1..10, got {min_verified!r}")

    source = data.get("source")
    if not isinstance(source, dict):
        raise ValueError("baseline.json missing source object")

    commit = str(source.get("commit", ""))
    if not COMMIT_SHA_RE.match(commit):
        raise ValueError(f"baseline.json source.commit must be a 40-char lowercase SHA, got {commit!r}")

    for field in ("repository", "release_tag", "opencore_version", "lilu_version", "t2tahoefixup_version", "t2wlan_version"):
        if not str(source.get(field, "")).strip():
            raise ValueError(f"baseline.json missing source.{field}")

    return data


def verify_source_checkout(bridgepatcher_root: Path, baseline: dict[str, Any], *, allow_commit_mismatch: bool = False) -> str:
    if not (bridgepatcher_root / "bridgepatcher" / "constants.py").is_file():
        raise FileNotFoundError(f"BridgePatcher checkout not found at {bridgepatcher_root}")
    proc = subprocess.run(
        ["git", "-C", str(bridgepatcher_root), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=False,
    )
    head_sha = proc.stdout.strip() if proc.returncode == 0 else ""
    expected = baseline["source"]["commit"]
    if not allow_commit_mismatch and head_sha != expected:
        raise RuntimeError(
            f"BridgePatcher checkout at {bridgepatcher_root} is at {head_sha or 'unknown'}, "
            f"expected pinned baseline commit {expected}"
        )
    return head_sha or expected


def _install_headless_stubs(bridgepatcher_root: Path) -> None:
    if sys.platform == "darwin":
        try:
            import objc  # noqa: F401
            import wx  # noqa: F401
            return
        except ImportError:
            pass
    scripts_dir = str(bridgepatcher_root / ".github" / "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    from check_secure_boot_model import _install_stubs

    _install_stubs()


def _load_bridgepatcher_modules(bridgepatcher_root: Path):
    _install_headless_stubs(bridgepatcher_root)
    root_str = str(bridgepatcher_root.resolve())
    if root_str not in sys.path:
        sys.path.insert(0, root_str)

    from bridgepatcher import constants
    from bridgepatcher.datasets import model_array, os_data
    from bridgepatcher.efi_builder import build, security
    from bridgepatcher.support import defaults

    return constants, model_array, os_data, build, security, defaults


def dropped_t2_models(bridgepatcher_root: Path) -> list[str]:
    _, model_array, _, _, security, _ = _load_bridgepatcher_modules(bridgepatcher_root)
    models = sorted(m for m in model_array.T2Macs if security.is_unsupported_t2_mac(m))
    if tuple(models) != EXPECTED_DROPPED_T2_MODELS:
        raise RuntimeError(
            f"Dropped T2 model set drifted: got {models}, expected {list(EXPECTED_DROPPED_T2_MODELS)}"
        )
    return models


def resolve_ocvalidate(payloads_dir: Path) -> Path | None:
    system = platform.system().lower()
    if system == "darwin":
        candidate = payloads_dir / "OpenCore" / "ocvalidate"
    elif system == "linux":
        candidate = payloads_dir / "OpenCore" / "ocvalidate.linux"
    else:
        return None
    return candidate if candidate.is_file() else None


def _simulated_computer(model: str):
    return type(
        "SimulatedHost",
        (),
        {
            "real_model": "iMac20,1",
            "build_model": model,
            "t2_chip": True,
            "gpus": [],
            "dgpu": None,
            "igpu": None,
            "wifi": None,
            "ethernet": [],
            "storage": [],
            "usb_controllers": [],
            "internal_keyboard_type": None,
            "trackpad_type": None,
            "pcie_webcam": False,
            "rosetta_active": False,
            "sys_patch_signed": None,
            "sys_patch_version": None,
            "sys_patch_psp_version": None,
            "sys_patch_psp_source": None,
            "ioregistry": None,
        },
    )()


def _render_recovery_readme(model: str, baseline: dict[str, Any], release_tag: str | None) -> str:
    src = baseline["source"]
    dual_dp = model in DUAL_DP_MODELS
    wifi = model in DROPPED_WIFI_MODELS
    copy_items = "EFI, System, boot.efi, and BridgeVersion.bin" if dual_dp else "EFI and System"
    extras = []
    if wifi:
        extras.append(
            "- Includes T2WLANInjector.kext and T2WLANHashstore.kext for SSV-safe Broadcom Wi-Fi "
            "(uses staged firmware in /usr/local/share/firmware/wifi/)."
        )
    if model in PROVIDE_CURRENT_CPU_INFO_MODELS:
        extras.append("- Enables Kernel -> Quirks -> ProvideCurrentCpuInfo for Amber Lake CPU topology.")
    if dual_dp:
        extras.append("- Includes the iMacPro1,1 5K Dual-DisplayPort diags.efi (boot.efi) chainloader.")
    extras_block = ("\n" + "\n".join(extras) + "\n") if extras else ""

    ver_label = release_tag or f"v{baseline['version']}"
    return (
        f"T2 Recovery EFI {ver_label} for {model}\n"
        f"====================================================\n\n"
        f"Target model:     {model}\n"
        f"Baseline source:  {src['repository']} @ {src['release_tag']} ({src['commit'][:12]})\n"
        f"OpenCore:         {src['opencore_version']}\n"
        f"Lilu:             {src['lilu_version']}\n"
        f"T2TahoeFixup:     {src['t2tahoefixup_version']}\n"
        f"Recovery safety:  Misc->Boot->LauncherOption=Disabled, NVRAM->WriteFlash=false\n"
        f"SIP default:      0x0803 (BridgePatcher T2 default; SSV stays sealed, zero root patches)\n"
        f"SMBIOS:           Authentic pass-through (UpdateSMBIOS=false, zero serials/MLB/ROM/UUID)\n"
        f"{extras_block}\n"
        f"IMPORTANT - EXISTING MACOS TAHOE INSTALLS ONLY\n"
        f"----------------------------------------------\n"
        f"1. This archive is a known-good recovery EFI for an EXISTING macOS 26 Tahoe\n"
        f"   installation on a {model}. Use it to boot back into macOS if an update or\n"
        f"   EFI change prevents booting.\n"
        f"2. Do NOT use this pre-built EFI for a first-time macOS Tahoe installation.\n"
        f"   First-time installs must go through BridgePatcher or OCLP T2 pre-flight checks\n"
        f"   (bridgeOS >= 22P and Startup Security Utility set to No Security).\n"
        f"3. Booting this EFI leaves your internal EFI partition untouched when run from\n"
        f"   USB, does not register a USB drive as a firmware boot entry\n"
        f"   (LauncherOption=Disabled), and does not persist NVRAM -> Add entries to flash\n"
        f"   (WriteFlash=false; NVRAM -> Delete still clears listed stale boot and\n"
        f"   hibernation variables on boot).\n\n"
        f"OPTION 1 - BOOT FROM A FAT32 USB FLASH DRIVE\n"
        f"--------------------------------------------\n"
        f"1. Format a USB flash drive as MS-DOS (FAT) / FAT32 with GUID Partition Map.\n"
        f"2. Copy {copy_items} from this folder to the ROOT of the USB flash drive\n"
        f"   (or to the USB drive's EFI partition).\n"
        f"3. Eject the USB drive, plug it into your {model}, hold Option (Alt) while\n"
        f"   powering on, choose 'EFI Boot' for the USB drive, and select macOS Tahoe.\n"
        f"4. Once back in macOS, open BridgePatcher to rebuild and reinstall OpenCore\n"
        f"   onto your internal disk.\n\n"
        f"OPTION 2 - RESTORE DIRECTLY FROM MACOS RECOVERY TERMINAL\n"
        f"--------------------------------------------------------\n"
        f"If you do not have a second Mac or USB flash drive, boot native macOS Recovery\n"
        f"(Command+R without OpenCore), open Utilities -> Terminal, and use\n"
        f"Restore-T2-EFI.command from https://github.com/cook0001/T2-Recovery-EFIs\n"
        f"(always verify SHA256SUMS.txt before running).\n\n"
        f"RECOVERY NOTE (AppleKeyStore: sks timeout strike)\n"
        f"-------------------------------------------------\n"
        f"If an unclean shutdown or panic wedged the T2 Secure Enclave:\n"
        f"  1. Boot native macOS Recovery (Command+R, without OpenCore).\n"
        f"  2. Choose Apple menu -> Restart (do not run 'nvram -c').\n"
        f"  3. Boot macOS Tahoe again through OpenCore.\n"
    )


def _strip_macos_junk(root: Path) -> None:
    for path in list(root.rglob("*")):
        if path.name == "__MACOSX" and path.is_dir():
            shutil.rmtree(path, ignore_errors=True)
        elif path.name == ".DS_Store" or path.name.startswith("._"):
            if path.is_file() or path.is_symlink():
                path.unlink(missing_ok=True)


def _write_deterministic_zip(source_dir: Path, top_folder_name: str, zip_path: Path) -> None:
    zip_path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        for path in sorted(source_dir.rglob("*")):
            if path.is_dir():
                continue
            st = os.lstat(path)
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                raise ValueError(f"Refusing non-regular file in built EFI: {path}")
            rel = path.relative_to(source_dir).as_posix()
            arcname = f"{top_folder_name}/{rel}"
            zi = zipfile.ZipInfo(arcname, date_time=FIXED_ZIP_DATE)
            zi.compress_type = zipfile.ZIP_DEFLATED
            zi.external_attr = (stat.S_IFREG | (st.st_mode & 0o777)) << 16
            zf.writestr(zi, path.read_bytes())


def verify_recovery_efi_zip(
    zip_path: Path,
    model: str,
    *,
    bridge_version_bytes: bytes,
    ocvalidate_bin: Path | None,
) -> None:
    slug = model_slug(model)
    prefix = f"T2-Recovery-EFI-{slug}/"
    with zipfile.ZipFile(zip_path) as zf:
        names = set(zf.namelist())
        if not names:
            raise AssertionError(f"{zip_path.name}: empty archive")
        for name in names:
            if not name.startswith(prefix):
                raise AssertionError(f"{zip_path.name}: unexpected top-level entry {name!r}")
            if name.endswith(".DS_Store") or "/__MACOSX/" in name or "/._" in name:
                raise AssertionError(f"{zip_path.name}: stray macOS metadata {name!r}")

        config_bytes = zf.read(f"{prefix}EFI/OC/config.plist")
        cfg = plistlib.loads(config_bytes)

        bv_paths = [
            f"{prefix}EFI/OC/BridgeVersion.bin",
            f"{prefix}System/Library/CoreServices/BridgeVersion.bin",
        ]
        if model in DUAL_DP_MODELS:
            bv_paths.append(f"{prefix}BridgeVersion.bin")
        for bv in bv_paths:
            if zf.read(bv) != bridge_version_bytes:
                raise AssertionError(f"{zip_path.name}: {bv} payload mismatch")

        if model in DUAL_DP_MODELS:
            for req in (
                f"{prefix}boot.efi",
                f"{prefix}System/Library/CoreServices/.diagnostics/Drivers/HardwareDrivers/Product.efi",
            ):
                if req not in names:
                    raise AssertionError(f"{zip_path.name}: missing dual-DP file {req}")
            if cfg["Misc"]["Boot"]["LauncherPath"] != "\\boot.efi":
                raise AssertionError(f"{zip_path.name}: iMacPro1,1 LauncherPath must be \\boot.efi")
        else:
            if f"{prefix}System/Library/CoreServices/boot.efi" not in names:
                raise AssertionError(f"{zip_path.name}: missing System/Library/CoreServices/boot.efi")

        enabled_kexts = [k["BundlePath"] for k in cfg["Kernel"]["Add"] if k.get("Enabled")]
        expected_kexts = ["Lilu.kext", "T2TahoeFixup.kext"]
        if model in DROPPED_WIFI_MODELS:
            expected_kexts.extend(["T2WLANInjector.kext", "T2WLANHashstore.kext"])
        expected_kexts.append("EFICheckDisabler.kext")
        if enabled_kexts != expected_kexts:
            raise AssertionError(f"{zip_path.name}: enabled kexts {enabled_kexts} != {expected_kexts}")

        for k in cfg["Kernel"]["Add"]:
            if not k.get("Enabled"):
                continue
            plist_member = f"{prefix}EFI/OC/Kexts/{k['BundlePath']}/{k['PlistPath']}"
            if plist_member not in names:
                raise AssertionError(f"{zip_path.name}: missing {plist_member}")
            if k.get("ExecutablePath"):
                exe_member = f"{prefix}EFI/OC/Kexts/{k['BundlePath']}/{k['ExecutablePath']}"
                if exe_member not in names:
                    raise AssertionError(f"{zip_path.name}: missing {exe_member}")

        if cfg["Misc"]["Security"]["SecureBootModel"] != "Disabled":
            raise AssertionError(f"{zip_path.name}: SecureBootModel must be Disabled")
        if cfg["Misc"]["Security"]["ApECID"] != 0 or cfg["Misc"]["Security"]["DmgLoading"] != "Any":
            raise AssertionError(f"{zip_path.name}: ApECID/DmgLoading mismatch")
        if cfg["PlatformInfo"]["Automatic"] is not False or cfg["PlatformInfo"]["UpdateSMBIOS"] is not False:
            raise AssertionError(f"{zip_path.name}: PlatformInfo must preserve authentic SMBIOS")
        gen = cfg["PlatformInfo"]["Generic"]
        for field in ("SystemProductName", "SystemSerialNumber", "MLB", "SystemUUID"):
            if gen.get(field) != "":
                raise AssertionError(f"{zip_path.name}: PlatformInfo.Generic.{field} must be empty")
        if gen.get("ROM") != b"":
            raise AssertionError(f"{zip_path.name}: PlatformInfo.Generic.ROM must be empty")
        if cfg["Kernel"]["Quirks"]["DisableIoMapper"] is not False or cfg["Kernel"]["Quirks"]["DisableIoMapperMapping"] is not False:
            raise AssertionError(f"{zip_path.name}: AppleVTD quirks must stay False")
        if cfg["Kernel"]["Quirks"]["ProvideCurrentCpuInfo"] is not (model in PROVIDE_CURRENT_CPU_INFO_MODELS):
            raise AssertionError(f"{zip_path.name}: ProvideCurrentCpuInfo mismatch for {model}")
        if cfg["NVRAM"]["WriteFlash"] is not False:
            raise AssertionError(f"{zip_path.name}: NVRAM.WriteFlash must be False")
        if cfg["Misc"]["Boot"]["LauncherOption"] != "Disabled":
            raise AssertionError(f"{zip_path.name}: Misc.Boot.LauncherOption must be Disabled")
        if cfg["Misc"]["Boot"]["HibernateMode"] != "None":
            raise AssertionError(f"{zip_path.name}: Misc.Boot.HibernateMode must be None")
        if cfg["UEFI"]["ProtocolOverrides"]["DataHub"] is not False:
            raise AssertionError(f"{zip_path.name}: UEFI.ProtocolOverrides.DataHub must be False")
        if cfg["UEFI"]["APFS"]["EnableJumpstart"] is not False:
            raise AssertionError(f"{zip_path.name}: UEFI.APFS.EnableJumpstart must be False")

        enabled_booter_patches = {p["Comment"] for p in cfg["Booter"]["Patch"] if p.get("Enabled")}
        if "Redirect T2 ARV root-hash manifest to x86legacyap" not in enabled_booter_patches:
            raise AssertionError(f"{zip_path.name}: missing enabled ARV root-hash redirect patch")
        for section in ("Add", "Delete", "Block"):
            if APPLE_SECURE_BOOT_GUID in cfg["NVRAM"].get(section, {}):
                raise AssertionError(f"{zip_path.name}: NVRAM.{section} must never touch {APPLE_SECURE_BOOT_GUID}")
        if cfg["NVRAM"]["Add"][APPLE_BOOT_NVRAM_GUID].get("csr-active-config") != b"\x03\x08\x00\x00":
            raise AssertionError(f"{zip_path.name}: expected BridgePatcher T2 default csr-active-config 0x0803")

        readme = zf.read(f"{prefix}README.txt").decode("utf-8")
        if "NVRAM -> Delete" not in readme or "EXISTING MACOS TAHOE" not in readme:
            raise AssertionError(f"{zip_path.name}: README.txt missing required recovery guidance")

        if ocvalidate_bin is not None:
            with tempfile.TemporaryDirectory(prefix="t2-recovery-ocvalidate-") as td:
                td_path = Path(td)
                ocv_copy = td_path / ocvalidate_bin.name
                shutil.copy2(ocvalidate_bin, ocv_copy)
                ocv_copy.chmod(0o755)
                plist_tmp = td_path / "config.plist"
                plist_tmp.write_bytes(config_bytes)
                proc = subprocess.run(
                    [str(ocv_copy), str(plist_tmp)],
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=60,
                )
                if proc.returncode != 0:
                    raise AssertionError(
                        f"{zip_path.name}: ocvalidate failed (exit {proc.returncode}):\n"
                        f"{proc.stdout}\n{proc.stderr}"
                    )


def build_model_recovery_efi(
    model: str,
    bridgepatcher_root: Path,
    out_dir: Path,
    baseline: dict[str, Any],
    *,
    release_tag: str | None = None,
    ocvalidate_bin: Path | None = None,
) -> Path:
    constants, _, os_data, build, _, defaults = _load_bridgepatcher_modules(bridgepatcher_root)
    if model not in EXPECTED_DROPPED_T2_MODELS:
        raise ValueError(f"Refusing to build recovery EFI for unsupported/non-dropped model: {model}")

    archive_path = out_dir / recovery_archive_name(model)
    top_folder = f"T2-Recovery-EFI-{model_slug(model)}"
    kexts_dir = bridgepatcher_root / "payloads" / "Kexts"
    pre_existing_kexts = {p.name for p in kexts_dir.iterdir()} if kexts_dir.is_dir() else set()

    with tempfile.TemporaryDirectory(prefix=f"t2-recovery-{model_slug(model)}-") as td:
        stage_dir = Path(td) / "efi"
        c = constants.Constants()

        src = baseline["source"]
        if c.t2tahoefixup_version != src["t2tahoefixup_version"]:
            raise RuntimeError(
                f"Source T2TahoeFixup version {c.t2tahoefixup_version} != baseline {src['t2tahoefixup_version']}"
            )
        if c.lilu_version != src["lilu_version"]:
            raise RuntimeError(f"Source Lilu version {c.lilu_version} != baseline {src['lilu_version']}")

        c.custom_model = model
        c.validate = True
        c.detected_os = os_data.os_data.tahoe
        c.computer = _simulated_computer(model)
        defaults.GenerateDefaults(model, False, c, ignore_settings_file=True)
        c.nvram_write = False
        c.oc_build_path = stage_dir

        saved_argv = sys.argv
        sys.argv = [saved_argv[0]]
        try:
            build.BuildOpenCore(model, c)
        finally:
            sys.argv = saved_argv
            # Clean any temporary kext/dSYM extractions BuildOpenCore leaves in payloads/Kexts.
            if kexts_dir.is_dir():
                for entry in list(kexts_dir.iterdir()):
                    if entry.name not in pre_existing_kexts and (
                        entry.name.endswith(".kext") or entry.name.endswith(".dSYM")
                    ):
                        shutil.rmtree(entry, ignore_errors=True)

        plist_path = stage_dir / "EFI" / "OC" / "config.plist"
        cfg = plistlib.loads(plist_path.read_bytes())
        cfg["Misc"]["Boot"]["LauncherOption"] = "Disabled"
        cfg.setdefault("#Revision", {})["Build-Type"] = (
            f"T2 Recovery EFI {release_tag or 'v' + baseline['version']} "
            f"(baseline {src['release_tag']} @ {src['commit'][:12]})"
        )
        plist_path.write_bytes(plistlib.dumps(cfg, sort_keys=True))

        _strip_macos_junk(stage_dir)
        (stage_dir / "README.txt").write_text(
            _render_recovery_readme(model, baseline, release_tag),
            encoding="utf-8",
        )

        _write_deterministic_zip(stage_dir, top_folder, archive_path)

    verify_recovery_efi_zip(
        archive_path,
        model,
        bridge_version_bytes=build.T2_BRIDGE_VERSION_BIN,
        ocvalidate_bin=ocvalidate_bin,
    )
    return archive_path


def write_checksums(out_dir: Path, files: list[Path]) -> Path:
    sums_path = out_dir / "SHA256SUMS.txt"
    lines = [f"{sha256_file(p)}  {p.name}" for p in sorted(files, key=lambda x: x.name)]
    sums_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return sums_path


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bridgepatcher-root", type=Path, required=True, help="Path to checked-out BridgePatcher baseline")
    parser.add_argument("--out-dir", type=Path, required=True, help="Output directory for Recovery EFI ZIPs and SHA256SUMS.txt")
    parser.add_argument("--baseline", type=Path, default=DEFAULT_BASELINE_PATH, help="Path to baseline.json")
    parser.add_argument("--release-tag", type=str, default=None, help="Release tag label stamped into README.txt and config.plist")
    parser.add_argument("--include-script", type=Path, default=None, help="Optional Restore-T2-EFI.command path to copy into out-dir and hash")
    parser.add_argument("--models", nargs="*", default=None, help="Optional subset of the 10 dropped T2 models")
    parser.add_argument("--allow-commit-mismatch", action="store_true", help="Allow building from a different git commit than baseline.json")
    parser.add_argument("--skip-ocvalidate", action="store_true", help="Skip ocvalidate verification")
    parser.add_argument("--verbose", action="store_true", help="Show BridgePatcher EFI builder log output")
    args = parser.parse_args()

    if not args.verbose:
        logging.disable(logging.CRITICAL)

    baseline = load_baseline(args.baseline)
    bp_root = args.bridgepatcher_root.resolve()
    verify_source_checkout(bp_root, baseline, allow_commit_mismatch=args.allow_commit_mismatch)

    allowed = dropped_t2_models(bp_root)
    if args.models:
        invalid = [m for m in args.models if m not in allowed]
        if invalid:
            print(f"ERROR: Only the 10 dropped T2 models are allowed; rejected: {invalid}", file=sys.stderr)
            return 2
        selected = list(args.models)
    else:
        selected = allowed

    ocvalidate_bin = None if args.skip_ocvalidate else resolve_ocvalidate(bp_root / "payloads")
    if not args.skip_ocvalidate and ocvalidate_bin is None:
        print(f"ERROR: ocvalidate binary not found for platform {platform.system()}", file=sys.stderr)
        return 2

    args.out_dir.mkdir(parents=True, exist_ok=True)
    produced: list[Path] = []
    for model in selected:
        zip_path = build_model_recovery_efi(
            model,
            bp_root,
            args.out_dir,
            baseline,
            release_tag=args.release_tag,
            ocvalidate_bin=ocvalidate_bin,
        )
        produced.append(zip_path)
        print(f"OK: {zip_path.name} ({zip_path.stat().st_size:,} B, sha256={sha256_file(zip_path)[:12]}...)")

    if args.include_script is not None:
        script_src = args.include_script.resolve()
        if not script_src.is_file():
            print(f"ERROR: --include-script not found: {script_src}", file=sys.stderr)
            return 2
        script_dst = args.out_dir / script_src.name
        shutil.copy2(script_src, script_dst)
        script_dst.chmod(0o755)
        produced.append(script_dst)
        print(f"OK: {script_dst.name} ({script_dst.stat().st_size:,} B, sha256={sha256_file(script_dst)[:12]}...)")

    sums_path = write_checksums(args.out_dir, produced)
    print(f"OK: {sums_path.name} ({len(produced)} entries)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
