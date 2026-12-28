# Hardware Testing Checklist

Before any `baseline.json` update is promoted to a stable `vX.Y.Z` release (`latest`), an RC test cycle (`vX.Y.Z-rc.N`) must collect maintainer-verified (`verified-report`) PASS reports from at least **3 distinct dropped Intel T2 models** with zero unresolved `FAIL` or `PARTIAL` reports.

## Prerequisites

- A backed-up, existing macOS 26 Tahoe installation on one of the 10 dropped Intel T2 Macs.
- Keep your existing working internal EFI intact while testing on a spare FAT32 USB flash drive first.

## Test A: FAT32 USB Drop-In Boot

1. Download `T2-Recovery-EFI-<Model>.zip` and `SHA256SUMS.txt` from the RC pre-release page.
2. Verify the SHA-256 checksum:
   ```sh
   grep "  T2-Recovery-EFI-<Model>.zip$" SHA256SUMS.txt | shasum -a 256 -c -
   ```
3. Format a spare USB flash drive as **MS-DOS (FAT)** / FAT32 with **GUID Partition Map** and copy `EFI` and `System` (plus `boot.efi` and `BridgeVersion.bin` on `iMacPro1,1`) to its root.
4. Reboot, hold `Option`, select the USB drive's `EFI Boot`, and boot your existing macOS Tahoe volume.
5. Verify:
   - Reaches login and desktop cleanly (including FileVault unlock if enabled).
   - Metal graphics acceleration, Wi-Fi (for `BCM4355`/`BCM4377b` models, confirms staged firmware loads SSV-safe), Bluetooth, and audio work normally.
   - Removing the USB drive and restarting still boots your internal EFI (confirms `LauncherOption=Disabled` did not overwrite firmware boot order).

## Test B: macOS Recovery Terminal Restore (`Restore-T2-EFI.command`)

1. Boot **native macOS Recovery** (`Command+R` without OpenCore) and open **Utilities -> Terminal**.
2. Download and verify `Restore-T2-EFI.command` for the RC tag (e.g. `v1.0.0-rc.1`):
   ```sh
   cd /tmp
   curl -fsSLO https://github.com/cook0001/T2-Recovery-EFIs/releases/download/v1.0.0-rc.1/Restore-T2-EFI.command
   curl -fsSLO https://github.com/cook0001/T2-Recovery-EFIs/releases/download/v1.0.0-rc.1/SHA256SUMS.txt
   grep "  Restore-T2-EFI.command$" SHA256SUMS.txt | shasum -a 256 -c -
   ```
3. Run a non-destructive check first:
   ```sh
   zsh ./Restore-T2-EFI.command --tag v1.0.0-rc.1 --dry-run
   ```
   Confirm your authentic model is auto-detected, the numbered partition menu lists your internal/USB FAT32 partitions accurately, and SHA-256 verification succeeds.
4. Run an interactive restore onto a spare USB flash drive or your internal EFI partition:
   ```sh
   zsh ./Restore-T2-EFI.command --tag v1.0.0-rc.1
   ```
   Confirm any existing `EFI/OC` was backed up to `EFI/OC-Backup-<timestamp>/`, `EFI/APPLE` and `EFI/Microsoft` (if present) remained untouched, and the restored partition boots Tahoe cleanly after **Apple menu -> Restart**.

## Submitting Your Report

Open a new issue using the **Hardware Test Report (T2 Recovery EFI)** template and include the RC tag, exact Mac model, macOS Tahoe build, test method, and observations.
