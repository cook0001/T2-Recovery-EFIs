# T2-Recovery-EFIs

Known-good, reproducibly built OpenCore Recovery EFIs and a macOS Recovery Terminal restore script for the 10 Intel T2 Macs dropped from macOS 26 Tahoe.

Overview and T2 Tahoe guide: [t2oclp.patchcraft.dev/t2-drivers.html](https://t2oclp.patchcraft.dev/t2-drivers.html#t2-recovery-efis) · [Models & Troubleshooting](https://t2oclp.patchcraft.dev/t2-tahoe-guide.html)

These archives are built in GitHub Actions from a pinned, hardware-verified `bridgepatcher/BridgePatcher` commit recorded in [`baseline.json`](./baseline.json), validated with `ocvalidate`, published with `SHA256SUMS.txt` and Sigstore build provenance attestations, and updated only after at least **3 distinct dropped T2 models** pass real-hardware testing on an RC cycle.

## Intended Use

Use these recovery EFIs only to recover an **existing** macOS 26 Tahoe installation when an EFI update or macOS Software Update prevents booting.

Do not use them for a first-time macOS Tahoe installation. First-time installs must go through [BridgePatcher](https://github.com/bridgepatcher/BridgePatcher) (or [T2-OCLP-RnD](https://github.com/cook0001/T2-OCLP-RnD)) so the T2 pre-flight gate verifies `bridgeOS >= 22P` and `Startup Security Utility` set to `No Security`.

## Option 1: Restore Directly from macOS Recovery Terminal

If you do not have a second Mac or a USB flash drive, boot **native macOS Recovery** (`Command+R` without OpenCore), connect to Wi-Fi or Ethernet, open **Utilities -> Terminal**, and run:

```sh
cd /tmp
curl -fsSLO https://github.com/cook0001/T2-Recovery-EFIs/releases/latest/download/Restore-T2-EFI.command
curl -fsSLO https://github.com/cook0001/T2-Recovery-EFIs/releases/latest/download/SHA256SUMS.txt
grep "  Restore-T2-EFI.command$" SHA256SUMS.txt | shasum -a 256 -c -
zsh ./Restore-T2-EFI.command
```

To test an RC pre-release before promotion, pass `--tag v1.0.0-rc.1`. To inspect without modifying any disk, pass `--dry-run`.

What `Restore-T2-EFI.command` does:
- Detects your authentic T2 Mac model via `sysctl -n hw.model` (refuses to auto-trust `hw.model` if OpenCore NVRAM variables are present; rejects non-T2 and native Tahoe T2 Macs).
- Scans internal and external disks for EFI and FAT32 partitions and displays a numbered menu marking existing OpenCore installs, Windows Boot Manager (`EFI/Microsoft`), Apple EFI (`EFI/APPLE`), and Linux bootloaders so you pick the exact target partition.
- Downloads the matching `T2-Recovery-EFI-<Model>.zip` and verifies its SHA-256 digest against `SHA256SUMS.txt` before touching any disk.
- Moves an existing `EFI/OC` folder into `EFI/OC-Backup-<timestamp>/` on the same partition when space permits (pruning older backup folders if needed) and replaces only OpenCore's own files (`EFI/OC`, `System`, and root `boot.efi`/`BridgeVersion.bin`), leaving `EFI/APPLE`, `EFI/Microsoft`, and `EFI/BOOT` untouched.

## Option 2: Boot from a FAT32 USB Flash Drive

1. Download `T2-Recovery-EFI-<Model>.zip` (dots instead of commas, e.g. `T2-Recovery-EFI-MacBookPro15.1.zip`) and `SHA256SUMS.txt` from [GitHub Releases](https://github.com/cook0001/T2-Recovery-EFIs/releases).
2. Verify the download:
   ```sh
   grep "  T2-Recovery-EFI-MacBookPro15.1.zip$" SHA256SUMS.txt | shasum -a 256 -c -
   ```
3. Format a USB flash drive as **MS-DOS (FAT)** / FAT32 with **GUID Partition Map**.
4. Extract the archive and copy `EFI` and `System` (plus `boot.efi` and `BridgeVersion.bin` for `iMacPro1,1`) to the root of the USB drive.
5. Plug the USB drive into the T2 Mac, hold `Option` at startup, select `EFI Boot` for the USB drive, and boot your existing macOS Tahoe volume.
6. Once back at the desktop, open BridgePatcher to rebuild and reinstall OpenCore onto your internal disk.

## Option 3: T2 S4 Standby Sleep/Wake Test Helper (`T2-S4-Sleep-Test.command`)

For controlled S4 Standby (`type 5`) testing on an existing OpenCore EFI without hand-editing `EFI/OC/config.plist`, [`scripts/T2-S4-Sleep-Test.command`](./scripts/T2-S4-Sleep-Test.command) uses only stock macOS tools (`zsh`, `PlistBuddy`, `plutil`, `diskutil`, `pmset`, `nvram`, `log`) to:
- Snapshot the working internal `EFI/` locally (`/Users/Shared/T2-S4-Sleep-Test/`) and mirror an immutable `config.plist.t2s4-baseline.bak` + SHA-256 directly onto the ESP, plus optionally create a bootable external FAT32 USB escape hatch (`LauncherOption = Disabled`).
- Switch cleanly between the saved baseline, `Test B1` (`ConnectDrivers = false`, `DisableWatchDog = true`), and `Test B2` (`ForceBooterSignature = true`, `HibernateSkipsPicker = true`, temporary removal of the four `#1148` hibernate `NVRAM -> Delete` keys) with `plutil -lint`, read-back verification, and an exact unified diff before writing.
- Roll back to the SHA-256-verified baseline `config.plist` from macOS Tahoe, a dual-booted native macOS installation, or macOS Recovery Terminal (`Command+R`).
- Collect redacted sleep/wake, battery, NVRAM, kernel `PMRD`/hibernate, `ResetCounter`, and OpenCore logs into a shareable text report.

## Supported Dropped Intel T2 Models

| Model | Archive | Notes |
| :--- | :--- | :--- |
| `MacBookAir8,1` | `T2-Recovery-EFI-MacBookAir8.1.zip` | SSV-safe `BCM4355` Wi-Fi kexts, `ProvideCurrentCpuInfo` |
| `MacBookAir8,2` | `T2-Recovery-EFI-MacBookAir8.2.zip` | SSV-safe `BCM4355` Wi-Fi kexts, `ProvideCurrentCpuInfo` |
| `MacBookAir9,1` | `T2-Recovery-EFI-MacBookAir9.1.zip` | SSV-safe `BCM4377b` Wi-Fi kexts |
| `MacBookPro15,1` | `T2-Recovery-EFI-MacBookPro15.1.zip` | Native `BCM4364` Wi-Fi |
| `MacBookPro15,2` | `T2-Recovery-EFI-MacBookPro15.2.zip` | Native `BCM4364` Wi-Fi |
| `MacBookPro15,3` | `T2-Recovery-EFI-MacBookPro15.3.zip` | Native `BCM4364` Wi-Fi |
| `MacBookPro15,4` | `T2-Recovery-EFI-MacBookPro15.4.zip` | SSV-safe `BCM4377b` Wi-Fi kexts |
| `MacBookPro16,3` | `T2-Recovery-EFI-MacBookPro16.3.zip` | SSV-safe `BCM4377b` Wi-Fi kexts |
| `Macmini8,1` | `T2-Recovery-EFI-Macmini8.1.zip` | Native `BCM4364` Wi-Fi |
| `iMacPro1,1` | `T2-Recovery-EFI-iMacPro1.1.zip` | 5K Dual-DisplayPort `diags.efi` (`boot.efi`) chainloader |

## Config Profile and Safety Properties

Every archive is built from [`baseline.json`](./baseline.json) with:
- `Misc -> Boot -> LauncherOption = Disabled` so USB recovery boots never register a removable drive as the top firmware boot entry.
- `NVRAM -> WriteFlash = false` so `NVRAM -> Add` variables are not persisted to SPI NVRAM flash (`NVRAM -> Delete` still clears listed stale boot and hibernation variables on boot).
- Authentic SMBIOS pass-through (`UpdateSMBIOS = false`, empty serial, MLB, ROM, and UUID).
- `SecureBootModel = Disabled`, `DmgLoading = Any`, `ApECID = 0`, `DisableIoMapper = false`, `DisableIoMapperMapping = false`, `HibernateMode = None`, `BridgeVersion.bin`, and BridgePatcher's T2 default `csr-active-config = 0x0803` (SSV stays sealed with zero root patching).

## Troubleshooting

### `initproc failed to start` (`no dyld cache`) on `v1.0.0-rc.1`

`v1.0.0-rc.1` is pinned to BridgePatcher `4.0.0.2024000` (`T2TahoeFixup 1.2.0`, targeting `j214kap`). It matches Tahoe volumes installed or OTA-updated under `T2TahoeFixup 1.2.0` (BridgePatcher `beta 1`–`beta 21` and `beta 24+`, or `T2-OCLP-RnD 3.0.0-t2-beta.7`).

If your Tahoe volume was installed or OTA-updated under `T2TahoeFixup 1.2.1` (BridgePatcher `beta 22`–`beta 23` or `T2-OCLP-RnD 3.0.0-t2-beta.6`) on one of the four models whose target changed (`iMacPro1,1 -> j185fap`, `Macmini8,1 -> j185ap`, `MacBookPro15,1` / `MacBookPro15,3 -> j152fap`), Preboot only holds `apticket.<target>.im4m` and booting with `1.2.0` fails with `initproc failed to start`:

- **Workaround until `v1.0.0-rc.2`**: Copy the RC1 recovery EFI to a FAT32 USB drive and replace only `EFI/OC/Kexts/T2TahoeFixup.kext` with `T2TahoeFixup 1.2.1` (or `v1.2.2-rc.1` from [cook0001/T2TahoeFixup](https://github.com/cook0001/T2TahoeFixup/releases)).
- **Forward fix**: `v1.0.0-rc.2` will pin `T2TahoeFixup 1.2.2` (per-model target with automatic `j214kap` legacy fallback, tracked in [cook0001/T2TahoeFixup#35](https://github.com/cook0001/T2TahoeFixup/issues/35)) so a single recovery EFI boots both `1.2.0`-sealed and `1.2.1`-sealed volumes.

## Hardware Verification and Updates

Updates to [`baseline.json`](./baseline.json) are never promoted straight to `latest`:
1. Tag an RC pre-release (`vX.Y.Z-rc.N`) to publish CI-built, `ocvalidate`-checked, Sigstore-attested RC assets and open a `Test Cycle` tracking issue.
2. Collect maintainer-verified (`verified-report`) PASS reports from at least **3 distinct dropped T2 models** with zero unresolved `FAIL`/`PARTIAL` reports. See [`TESTING.md`](./TESTING.md).
3. Tag `vX.Y.Z` to pass the release gate and promote the verified baseline to `latest`.

## License

Scripts and repository tooling are licensed under the BSD 3-Clause License ([`LICENSE`](./LICENSE)). Generated OpenCore EFI archives bundle upstream components from Acidanthera (`OpenCorePkg`, `Lilu`), Dortania (`EFICheckDisabler`), and `cook0001/T2TahoeFixup` under their respective open-source licenses.
