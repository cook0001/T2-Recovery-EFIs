#!/bin/zsh
# SPDX-License-Identifier: BSD-3-Clause
# Copyright (c) 2026 Daniel Cook (cook0001). All Rights Reserved.
#
# T2-S4-Sleep-Test.command: Automated backup, profile switcher (Baseline / Test B1 /
# Test B2), rollback, and redacted diagnostic collector for testing T2 Mac S4 Standby
# wake transitions on an existing OpenCore EFI without manual config.plist editing.
#
# Uses only stock macOS tools (zsh, diskutil, PlistBuddy, plutil, pmset, nvram, log,
# ioreg, shasum, diff). No Python, Homebrew, or Xcode Command Line Tools required.
# The `rollback` subcommand works even from macOS Recovery Terminal (Command+R) or
# a dual-booted native macOS installation.

set -euo pipefail

SCRIPT_VERSION="1.0.0"
SCRIPT_PATH="$0"
SCRIPT_NAME="${SCRIPT_PATH:t}"

EFI_OVERRIDE=""
USB_TARGET=""
STATE_DIR="${T2_S4_STATE_DIR:-/Users/Shared/T2-S4-Sleep-Test}"
DIAG_DIR="${T2_S4_DIAG_DIR:-/Library/Logs/DiagnosticReports}"
OCVALIDATE_BIN=""
OUT_PATH=""
LOG_WINDOW="4h"
STANDBY_DELAY="60"
AUTO_YES=0
REFRESH_BASELINE=0
SKIP_PMSET=0

PLISTBUDDY_BIN="${PLISTBUDDY_BIN:-/usr/libexec/PlistBuddy}"
PLUTIL_BIN="${PLUTIL_BIN:-/usr/bin/plutil}"

APPLE_NVRAM_GUID="7C436110-AB2A-4BBB-A880-FE41995C9F82"
OC_NVRAM_GUID="4D1FDA02-38C7-4A6A-9CC6-4BCCA8B30102"

typeset -a HIBERNATE_NVRAM_KEYS
HIBERNATE_NVRAM_KEYS=(
  "boot-image"
  "boot-image-key"
  "boot-signature"
  "IOHibernateRTCVariables"
)

typeset -a MOUNTED_BY_SCRIPT
MOUNTED_BY_SCRIPT=()
TMP_WORK_DIR=""

usage() {
  cat <<'EOF'
Usage: sudo zsh T2-S4-Sleep-Test.command <command> [options]

Automated EFI backup, profile switcher, rollback, and redacted log collector
for testing Intel T2 Mac S4 Standby (type 5) wake behavior on an existing
OpenCore EFI without hand-editing config.plist.

Commands:
  status                    Show current Mac, OpenCore, pmset, backup, and EFI profile status
  backup [--usb <target>]   Back up internal EFI locally (+ baseline copy on ESP);
                            optionally write a bootable FAT32 USB escape hatch
  apply <b1|b2|baseline>    Apply Test B1, Test B2, or baseline config.plist onto internal ESP
  rollback                  Restore original baseline config.plist (SHA-256 verified) and
                            set safe daily sleep (hibernatemode 0, standby 0)
  pmset-test                Set fast battery standby trigger (hibernatemode 3, standby 1,
                            standbydelay 60s; override with --delay <seconds>)
  pmset-safe                Set safe S3-only daily sleep (hibernatemode 0, standby 0)
  pmset-restore             Restore macOS default power management settings
  collect                   Collect redacted sleep/wake, battery, NVRAM, kernel, and EFI logs

Options:
  --efi <diskXsY>           Override internal EFI partition (auto-detected by default)
  --usb <diskXsY|/Vol/...>  External FAT32 USB drive for bootable recovery backup
  --state-dir <path>        Override local backup directory (default: /Users/Shared/T2-S4-Sleep-Test)
  --ocvalidate <path>       Optional matching ocvalidate binary (diffed against baseline)
  --delay <seconds>         Standby delay for pmset-test (default: 60)
  --last <window>           Unified log lookback for collect (default: 4h)
  --out <file>              Output report path for collect (default: ~/Desktop/T2-S4-Report-<ts>.txt)
  --refresh-baseline        Replace saved baseline during `backup` (use after BridgePatcher upgrades)
  --no-pmset                Do not modify pmset during `rollback`
  --yes                     Skip interactive confirmation prompts
  -h, --help                Show this help message

Profiles:
  b1        UEFI -> ConnectDrivers = false, Misc -> Debug -> DisableWatchDog = true
            (keeps #1148 cold-boot NVRAM-delete fallback intact)
  b2        b1 + Misc -> Boot -> HibernateMode = None,
            Booter -> Quirks -> ForceBooterSignature = true,
            Misc -> Boot -> HibernateSkipsPicker = true,
            and removes only the 4 hibernate keys (boot-image, boot-image-key,
            boot-signature, IOHibernateRTCVariables) from NVRAM -> Delete
  baseline  Restores the exact untouched baseline config.plist
EOF
}

die() {
  print -u2 "ERROR: $*"
  exit 1
}

warn() {
  print -u2 "WARNING: $*"
}

info() {
  print -- "$*"
}

cleanup() {
  local dev
  for dev in "${MOUNTED_BY_SCRIPT[@]}"; do
    if [[ -n "$dev" ]]; then
      diskutil unmount "$dev" >/dev/null 2>&1 || true
    fi
  done
  if [[ -n "$TMP_WORK_DIR" && -d "$TMP_WORK_DIR" ]]; then
    rm -rf "$TMP_WORK_DIR" >/dev/null 2>&1 || true
  fi
}
trap cleanup EXIT INT TERM

require_root() {
  if [[ "${T2_S4_ALLOW_NONROOT:-0}" == "1" ]]; then
    return 0
  fi
  if (( EUID != 0 )); then
    die "This command requires administrator privileges. Re-run with: sudo zsh ${SCRIPT_NAME} $*"
  fi
}

require_plist_tools() {
  [[ -x "$PLISTBUDDY_BIN" ]] || die "PlistBuddy not found at $PLISTBUDDY_BIN (run from full macOS, not Recovery)."
  [[ -x "$PLUTIL_BIN" ]] || die "plutil not found at $PLUTIL_BIN (run from full macOS, not Recovery)."
}

sha256_file() {
  shasum -a 256 "$1" | awk '{ print tolower($1) }'
}

diskutil_field() {
  local info_text="$1"
  local label="$2"
  print -r -- "$info_text" | awk -F':' -v key="$label" '
    {
      field = $1
      gsub(/^[[:space:]]+|[[:space:]]+$/, "", field)
      if (field == key) {
        sub(/^[^:]*:[[:space:]]*/, "", $0)
        gsub(/[[:space:]]+$/, "", $0)
        print $0
        exit
      }
    }
  '
}

mark_mounted_by_script() {
  local dev="$1"
  local existing
  for existing in "${MOUNTED_BY_SCRIPT[@]}"; do
    [[ "$existing" == "$dev" ]] && return 0
  done
  MOUNTED_BY_SCRIPT+=("$dev")
}

mount_partition_if_needed() {
  local dev="$1"
  local info_text mnt
  info_text="$(diskutil info "$dev" 2>/dev/null || true)"
  mnt="$(diskutil_field "$info_text" "Mount Point")"
  if [[ -n "$mnt" && -d "$mnt" ]]; then
    REPLY="$mnt"
    return 0
  fi

  if ! diskutil mount "$dev" >/dev/null 2>&1; then
    REPLY=""
    return 1
  fi
  mark_mounted_by_script "$dev"

  info_text="$(diskutil info "$dev" 2>/dev/null || true)"
  mnt="$(diskutil_field "$info_text" "Mount Point")"
  if [[ -n "$mnt" && -d "$mnt" ]]; then
    REPLY="$mnt"
    return 0
  fi
  REPLY=""
  return 1
}

resolve_internal_esp() {
  if [[ -n "$EFI_OVERRIDE" ]]; then
    local dev="${EFI_OVERRIDE#/dev/}"
    if [[ "$dev" != disk<->s<-> ]]; then
      die "Invalid --efi '$EFI_OVERRIDE' (expected diskXsY, e.g. disk0s1)."
    fi
    mount_partition_if_needed "$dev" || die "Could not mount $dev."
    ESP_DEV="$dev"
    ESP_MNT="$REPLY"
    return 0
  fi

  local raw_list
  raw_list="$(diskutil list 2>/dev/null || true)"
  [[ -n "$raw_list" ]] || die "diskutil list returned no output."

  local -a efi_devs
  efi_devs=(${(f)"$(print -r -- "$raw_list" | awk '
    /^[[:space:]]+[0-9]+:/ {
      if ($0 ~ /EFI|C12A7328-F81F-11D2-BA4B-00A0C93EC93B/) {
        dev = $NF
        if (dev ~ /^disk[0-9]+s[0-9]+$/) print dev
      }
    }
  ')"})

  local -a matches_dev matches_mnt
  matches_dev=()
  matches_mnt=()

  local dev info_text loc virt ptype mnt
  for dev in "${efi_devs[@]}"; do
    info_text="$(diskutil info "$dev" 2>/dev/null || true)"
    [[ -n "$info_text" ]] || continue
    virt="$(diskutil_field "$info_text" "Virtual")"
    [[ "$virt" == "Yes" ]] && continue
    loc="$(diskutil_field "$info_text" "Device Location")"
    [[ "$loc" == "Internal" ]] || continue
    ptype="$(diskutil_field "$info_text" "Partition Type")"
    if [[ "$ptype" != "EFI" && "$ptype" != "C12A7328-F81F-11D2-BA4B-00A0C93EC93B" ]]; then
      continue
    fi
    if mount_partition_if_needed "$dev"; then
      mnt="$REPLY"
      if [[ -f "$mnt/EFI/OC/config.plist" && -f "$mnt/EFI/OC/OpenCore.efi" ]]; then
        matches_dev+=("$dev")
        matches_mnt+=("$mnt")
      fi
    fi
  done

  if (( ${#matches_dev[@]} == 0 )); then
    die "Could not auto-detect an internal EFI partition containing EFI/OC/config.plist. Pass --efi <diskXsY> explicitly."
  fi
  if (( ${#matches_dev[@]} > 1 )); then
    die "Multiple internal EFI partitions contain OpenCore (${matches_dev[*]}). Pass --efi <diskXsY> explicitly."
  fi

  ESP_DEV="${matches_dev[1]}"
  ESP_MNT="${matches_mnt[1]}"
}

pb_print() {
  local plist="$1"
  local keypath="$2"
  "$PLISTBUDDY_BIN" -c "Print :${keypath}" "$plist" 2>/dev/null
}

pb_set_bool() {
  local plist="$1"
  local keypath="$2"
  local val="$3"
  if "$PLISTBUDDY_BIN" -c "Print :${keypath}" "$plist" >/dev/null 2>&1; then
    "$PLISTBUDDY_BIN" -c "Set :${keypath} ${val}" "$plist" >/dev/null
  else
    "$PLISTBUDDY_BIN" -c "Add :${keypath} bool ${val}" "$plist" >/dev/null
  fi
}

pb_set_string() {
  local plist="$1"
  local keypath="$2"
  local val="$3"
  if "$PLISTBUDDY_BIN" -c "Print :${keypath}" "$plist" >/dev/null 2>&1; then
    "$PLISTBUDDY_BIN" -c "Set :${keypath} ${val}" "$plist" >/dev/null
  else
    "$PLISTBUDDY_BIN" -c "Add :${keypath} string ${val}" "$plist" >/dev/null
  fi
}

pb_array_items() {
  local plist="$1"
  local keypath="$2"
  local idx=0
  local val=""
  while val="$("$PLISTBUDDY_BIN" -c "Print :${keypath}:${idx}" "$plist" 2>/dev/null)"; do
    print -r -- "$val"
    (( idx += 1 ))
  done
}

pb_array_contains() {
  local plist="$1"
  local keypath="$2"
  local needle="$3"
  local item
  while IFS= read -r item; do
    if [[ "$item" == "$needle" ]]; then
      return 0
    fi
  done < <(pb_array_items "$plist" "$keypath")
  return 1
}

pb_array_remove_values() {
  local plist="$1"
  local keypath="$2"
  shift 2
  local -a remove_list
  remove_list=("$@")

  local -a items
  items=(${(f)"$(pb_array_items "$plist" "$keypath")"})
  local count=${#items[@]}
  (( count > 0 )) || return 0

  # Delete from highest index down to 0 so earlier indices never shift.
  local i val target
  for (( i = count; i >= 1; i-- )); do
    val="${items[$i]}"
    for target in "${remove_list[@]}"; do
      if [[ "$val" == "$target" ]]; then
        "$PLISTBUDDY_BIN" -c "Delete :${keypath}:$(( i - 1 ))" "$plist" >/dev/null
        break
      fi
    done
  done
}

detect_profile_name() {
  local plist="$1"
  if [[ ! -x "$PLISTBUDDY_BIN" || ! -f "$plist" ]]; then
    print -r -- "unknown"
    return 0
  fi

  local cd wd fbs hsp hm
  cd="$(pb_print "$plist" "UEFI:ConnectDrivers" || true)"
  wd="$(pb_print "$plist" "Misc:Debug:DisableWatchDog" || true)"
  fbs="$(pb_print "$plist" "Booter:Quirks:ForceBooterSignature" || true)"
  hsp="$(pb_print "$plist" "Misc:Boot:HibernateSkipsPicker" || true)"
  hm="$(pb_print "$plist" "Misc:Boot:HibernateMode" || true)"

  local has_hib_del=0
  local k
  for k in "${HIBERNATE_NVRAM_KEYS[@]}"; do
    if pb_array_contains "$plist" "NVRAM:Delete:${APPLE_NVRAM_GUID}" "$k"; then
      has_hib_del=1
      break
    fi
  done

  if [[ "$cd" == "false" && "$wd" == "true" && "$fbs" == "true" && "$hsp" == "true" && "$hm" == "None" && $has_hib_del -eq 0 ]]; then
    print -r -- "b2"
  elif [[ "$cd" == "false" && "$wd" == "true" && "$fbs" == "false" && "$hsp" == "false" && $has_hib_del -eq 1 ]]; then
    print -r -- "b1"
  elif [[ -f "$STATE_DIR/baseline/config.plist.sha256" ]]; then
    local cur_sha base_sha
    cur_sha="$(sha256_file "$plist")"
    base_sha="$(cat "$STATE_DIR/baseline/config.plist.sha256" 2>/dev/null || true)"
    if [[ -n "$base_sha" && "$cur_sha" == "$base_sha" ]]; then
      print -r -- "baseline"
    else
      print -r -- "custom"
    fi
  else
    print -r -- "baseline-or-custom"
  fi
}

ensure_baseline_backup() {
  local mnt="$1"
  local cfg="$mnt/EFI/OC/config.plist"
  local esp_bak="$mnt/EFI/OC/config.plist.t2s4-baseline.bak"
  local esp_sha="$mnt/EFI/OC/config.plist.t2s4-baseline.sha256"
  local local_base_dir="$STATE_DIR/baseline"
  local local_base_cfg="$local_base_dir/EFI/OC/config.plist"
  local local_base_sha="$local_base_dir/config.plist.sha256"

  [[ -f "$cfg" ]] || die "Missing $cfg on $ESP_DEV."
  [[ -f "$mnt/EFI/OC/OpenCore.efi" ]] || die "Missing EFI/OC/OpenCore.efi on $ESP_DEV."
  if [[ -x "$PLUTIL_BIN" ]]; then
    "$PLUTIL_BIN" -lint "$cfg" >/dev/null || die "Current $cfg failed plutil -lint; refusing to proceed."
  fi

  mkdir -p "$STATE_DIR/backups"
  local ts snap_dir
  ts="$(date -u '+%Y%m%dT%H%M%SZ')"
  snap_dir="$STATE_DIR/backups/efi-${ts}"
  if [[ -e "$snap_dir" ]]; then
    snap_dir="${snap_dir}-$$"
  fi
  mkdir -p "$snap_dir"
  cp -R "$mnt/EFI" "$snap_dir/EFI"
  if [[ -d "$mnt/System" ]]; then
    cp -R "$mnt/System" "$snap_dir/System"
  fi
  [[ -f "$mnt/boot.efi" ]] && cp -p "$mnt/boot.efi" "$snap_dir/boot.efi"
  [[ -f "$mnt/BridgeVersion.bin" ]] && cp -p "$mnt/BridgeVersion.bin" "$snap_dir/BridgeVersion.bin"
  info "Saved timestamped EFI snapshot -> $snap_dir"

  if (( REFRESH_BASELINE == 1 )) || [[ ! -f "$local_base_cfg" && ! -f "$esp_bak" ]]; then
    rm -rf "$local_base_dir"
    mkdir -p "$local_base_dir"
    cp -R "$snap_dir/EFI" "$local_base_dir/EFI"
    if [[ -d "$snap_dir/System" ]]; then
      cp -R "$snap_dir/System" "$local_base_dir/System"
    fi
    [[ -f "$snap_dir/boot.efi" ]] && cp -p "$snap_dir/boot.efi" "$local_base_dir/boot.efi"
    [[ -f "$snap_dir/BridgeVersion.bin" ]] && cp -p "$snap_dir/BridgeVersion.bin" "$local_base_dir/BridgeVersion.bin"

    local bsha
    bsha="$(sha256_file "$local_base_cfg")"
    print -r -- "$bsha" > "$local_base_sha"
    cp -p "$local_base_cfg" "$esp_bak"
    print -r -- "$bsha" > "$esp_sha"
    sync
    info "Recorded immutable baseline config.plist (SHA-256: $bsha)"
    info "  Local copy: $local_base_cfg"
    info "  ESP copy:   $esp_bak"
  else
    # Sync missing mirror if one side exists and the other doesn't.
    if [[ -f "$local_base_cfg" && ! -f "$esp_bak" ]]; then
      cp -p "$local_base_cfg" "$esp_bak"
      sha256_file "$local_base_cfg" > "$esp_sha"
      sync
      info "Restored missing ESP baseline mirror -> $esp_bak"
    elif [[ ! -f "$local_base_cfg" && -f "$esp_bak" ]]; then
      mkdir -p "$local_base_dir/EFI/OC"
      cp -p "$esp_bak" "$local_base_cfg"
      sha256_file "$esp_bak" > "$local_base_sha"
      info "Restored missing local baseline mirror -> $local_base_cfg"
    else
      info "Existing immutable baseline preserved (use --refresh-baseline only after upgrading BridgePatcher)."
    fi
  fi
}

write_usb_recovery_copy() {
  local usb_arg="$1"
  local base_dir="$STATE_DIR/baseline"
  local src_efi_dir=""
  local base_cfg="$base_dir/EFI/OC/config.plist"
  [[ -f "$base_cfg" ]] || base_cfg="$ESP_MNT/EFI/OC/config.plist.t2s4-baseline.bak"
  [[ -f "$base_cfg" ]] || die "Baseline config.plist missing; run backup first."

  if [[ -f "$base_dir/EFI/OC/OpenCore.efi" ]]; then
    src_efi_dir="$base_dir"
  elif [[ -f "$ESP_MNT/EFI/OC/OpenCore.efi" ]]; then
    src_efi_dir="$ESP_MNT"
  else
    die "Could not locate OpenCore.efi in baseline backup or internal ESP."
  fi

  local info_text dev mnt loc virt fs_type
  info_text="$(diskutil info "$usb_arg" 2>/dev/null || true)"
  [[ -n "$info_text" ]] || die "Could not inspect USB target '$usb_arg' with diskutil."

  dev="$(diskutil_field "$info_text" "Device Identifier")"
  loc="$(diskutil_field "$info_text" "Device Location")"
  virt="$(diskutil_field "$info_text" "Virtual")"
  fs_type="$(diskutil_field "$info_text" "Type (Bundle)")"

  [[ "$virt" != "Yes" ]] || die "Refusing to write USB backup to virtual disk '$usb_arg'."
  [[ "$loc" == "External" ]] || die "Refusing to write USB backup to non-external disk '$usb_arg' (Device Location: ${loc:-unknown})."
  if [[ "$fs_type" != *msdos* && "$fs_type" != *fat* ]]; then
    die "USB target '$usb_arg' must be formatted MS-DOS (FAT32) (found: ${fs_type:-unknown})."
  fi

  mount_partition_if_needed "$dev" || die "Could not mount USB target $dev."
  mnt="$REPLY"
  [[ -w "$mnt" ]] || die "USB mount point $mnt is not writable."

  if (( AUTO_YES == 0 )); then
    local confirm=""
    printf "Copy known-good baseline EFI onto external FAT32 USB %s (%s)? [y/N]: " "$dev" "$mnt"
    read -r confirm
    [[ "$confirm" == "y" || "$confirm" == "Y" ]] || { info "Skipped USB backup."; return 0; }
  fi

  rm -rf "$mnt/EFI/OC" "$mnt/System"
  rm -f "$mnt/boot.efi" "$mnt/BridgeVersion.bin"
  mkdir -p "$mnt/EFI"
  cp -R "$src_efi_dir/EFI/OC" "$mnt/EFI/OC"
  cp -p "$base_cfg" "$mnt/EFI/OC/config.plist"
  # Also copy EFI/BOOT if present so standard UEFI Option -> EFI Boot sees BOOTx64.efi.
  if [[ -d "$src_efi_dir/EFI/BOOT" ]]; then
    rm -rf "$mnt/EFI/BOOT"
    cp -R "$src_efi_dir/EFI/BOOT" "$mnt/EFI/BOOT"
  fi
  if [[ -d "$src_efi_dir/System" ]]; then
    cp -R "$src_efi_dir/System" "$mnt/System"
  fi
  [[ -f "$src_efi_dir/boot.efi" ]] && cp -p "$src_efi_dir/boot.efi" "$mnt/boot.efi"
  [[ -f "$src_efi_dir/BridgeVersion.bin" ]] && cp -p "$src_efi_dir/BridgeVersion.bin" "$mnt/BridgeVersion.bin"

  # On the USB rescue copy only, disable LauncherOption so booting the USB escape hatch
  # never overwrites internal Boot0080 in firmware NVRAM.
  local usb_cfg="$mnt/EFI/OC/config.plist"
  if [[ -x "$PLISTBUDDY_BIN" && -x "$PLUTIL_BIN" ]]; then
    pb_set_string "$usb_cfg" "Misc:Boot:LauncherOption" "Disabled"
    "$PLUTIL_BIN" -lint "$usb_cfg" >/dev/null || die "USB config.plist failed plutil -lint."
  fi

  [[ -f "$mnt/EFI/OC/OpenCore.efi" && -f "$usb_cfg" ]] || die "USB backup verification failed on $dev."

  # Also copy this helper script onto the USB root for Recovery/Sequoia convenience.
  if [[ -f "$SCRIPT_PATH" ]]; then
    cp -p "$SCRIPT_PATH" "$mnt/T2-S4-Sleep-Test.command" 2>/dev/null || true
  fi
  sync

  info "Created bootable USB escape hatch on $dev ($mnt) with LauncherOption=Disabled."
  info "If internal boot ever fails: hold Option at startup -> select 'EFI Boot' for this USB."
}

validate_with_optional_ocvalidate() {
  local base_cfg="$1"
  local cand_cfg="$2"
  [[ -n "$OCVALIDATE_BIN" ]] || return 0
  [[ -x "$OCVALIDATE_BIN" ]] || die "Specified --ocvalidate binary is not executable: $OCVALIDATE_BIN"

  local base_out cand_out base_norm cand_norm
  base_out="$("$OCVALIDATE_BIN" "$base_cfg" 2>&1 || true)"
  cand_out="$("$OCVALIDATE_BIN" "$cand_cfg" 2>&1 || true)"
  base_norm="$(print -r -- "$base_out" | grep -v '^Completed validating ' || true)"
  cand_norm="$(print -r -- "$cand_out" | grep -v '^Completed validating ' || true)"

  if [[ "$cand_norm" != "$base_norm" ]]; then
    print -u2 "$cand_out"
    die "ocvalidate reported new issues compared to baseline; aborting without modifying ESP."
  fi
  info "Optional ocvalidate check passed (zero new issues vs baseline)."
}

cmd_backup() {
  require_root "backup"
  resolve_internal_esp
  info "Internal OpenCore ESP: $ESP_DEV ($ESP_MNT)"
  ensure_baseline_backup "$ESP_MNT"
  if [[ -n "$USB_TARGET" ]]; then
    write_usb_recovery_copy "$USB_TARGET"
  fi
}

cmd_apply() {
  local profile="${1:-}"
  case "$profile" in
    b1|b2|baseline) ;;
    *) die "Usage: apply <b1|b2|baseline>" ;;
  esac

  require_root "apply $profile"
  require_plist_tools
  resolve_internal_esp
  info "Internal OpenCore ESP: $ESP_DEV ($ESP_MNT)"

  ensure_baseline_backup "$ESP_MNT"

  local base_cfg="$STATE_DIR/baseline/EFI/OC/config.plist"
  [[ -f "$base_cfg" ]] || base_cfg="$ESP_MNT/EFI/OC/config.plist.t2s4-baseline.bak"
  [[ -f "$base_cfg" ]] || die "Baseline config.plist not found."

  TMP_WORK_DIR="$(mktemp -d /tmp/t2-s4-test.XXXXXX)"
  local cand="$TMP_WORK_DIR/config.plist"
  local base_xml="$TMP_WORK_DIR/baseline.xml"
  local cand_xml="$TMP_WORK_DIR/candidate.xml"
  cp -p "$base_cfg" "$cand"

  if [[ "$profile" == "b1" ]]; then
    pb_set_bool "$cand" "UEFI:ConnectDrivers" "false"
    pb_set_bool "$cand" "Misc:Debug:DisableWatchDog" "true"
  elif [[ "$profile" == "b2" ]]; then
    pb_set_bool "$cand" "UEFI:ConnectDrivers" "false"
    pb_set_bool "$cand" "Misc:Debug:DisableWatchDog" "true"
    pb_set_string "$cand" "Misc:Boot:HibernateMode" "None"
    pb_set_bool "$cand" "Booter:Quirks:ForceBooterSignature" "true"
    pb_set_bool "$cand" "Misc:Boot:HibernateSkipsPicker" "true"
    pb_array_remove_values "$cand" "NVRAM:Delete:${APPLE_NVRAM_GUID}" "${HIBERNATE_NVRAM_KEYS[@]}"
  fi

  # Strict plist lint + read-back verification before writing to ESP.
  "$PLUTIL_BIN" -lint "$cand" >/dev/null || die "Generated config.plist for '$profile' failed plutil -lint."

  if [[ "$profile" == "b1" ]]; then
    [[ "$(pb_print "$cand" "UEFI:ConnectDrivers")" == "false" ]] || die "Read-back failed: UEFI:ConnectDrivers"
    [[ "$(pb_print "$cand" "Misc:Debug:DisableWatchDog")" == "true" ]] || die "Read-back failed: Misc:Debug:DisableWatchDog"
  elif [[ "$profile" == "b2" ]]; then
    [[ "$(pb_print "$cand" "UEFI:ConnectDrivers")" == "false" ]] || die "Read-back failed: UEFI:ConnectDrivers"
    [[ "$(pb_print "$cand" "Misc:Debug:DisableWatchDog")" == "true" ]] || die "Read-back failed: Misc:Debug:DisableWatchDog"
    [[ "$(pb_print "$cand" "Misc:Boot:HibernateMode")" == "None" ]] || die "Read-back failed: Misc:Boot:HibernateMode"
    [[ "$(pb_print "$cand" "Booter:Quirks:ForceBooterSignature")" == "true" ]] || die "Read-back failed: Booter:Quirks:ForceBooterSignature"
    [[ "$(pb_print "$cand" "Misc:Boot:HibernateSkipsPicker")" == "true" ]] || die "Read-back failed: Misc:Boot:HibernateSkipsPicker"
    local k
    for k in "${HIBERNATE_NVRAM_KEYS[@]}"; do
      if pb_array_contains "$cand" "NVRAM:Delete:${APPLE_NVRAM_GUID}" "$k"; then
        die "Read-back failed: NVRAM:Delete still contains $k"
      fi
    done
    # Verify non-hibernate NVRAM delete entries from baseline were preserved.
    local keep
    for keep in "boot-args" "csr-active-config" "amfi-allow-arguments"; do
      if pb_array_contains "$base_cfg" "NVRAM:Delete:${APPLE_NVRAM_GUID}" "$keep"; then
        if ! pb_array_contains "$cand" "NVRAM:Delete:${APPLE_NVRAM_GUID}" "$keep"; then
          die "Read-back failed: baseline NVRAM:Delete entry '$keep' was unexpectedly dropped"
        fi
      fi
    done
  fi

  validate_with_optional_ocvalidate "$base_cfg" "$cand"

  "$PLUTIL_BIN" -convert xml1 -o "$base_xml" "$base_cfg"
  "$PLUTIL_BIN" -convert xml1 -o "$cand_xml" "$cand"

  info ""
  info "Exact diff vs baseline for profile '${profile}':"
  diff -U 6 "$base_xml" "$cand_xml" || true
  info ""

  if (( AUTO_YES == 0 )); then
    local confirm=""
    printf "Write profile '%s' to %s/EFI/OC/config.plist? [y/N]: " "$profile" "$ESP_MNT"
    read -r confirm
    [[ "$confirm" == "y" || "$confirm" == "Y" ]] || { info "Cancelled. ESP was not modified."; exit 0; }
  fi

  local dst="$ESP_MNT/EFI/OC/config.plist"
  local tmp_esp="$ESP_MNT/EFI/OC/config.plist.t2s4-tmp.$$"
  cp "$cand" "$tmp_esp"
  if ! "$PLUTIL_BIN" -lint "$tmp_esp" >/dev/null; then
    rm -f "$tmp_esp"
    die "Staged config.plist on ESP failed plutil -lint; original config.plist left untouched."
  fi
  mv -f "$tmp_esp" "$dst"
  sync

  info "Applied profile '${profile}' to $ESP_DEV ($dst)."
  info "New config.plist SHA-256: $(sha256_file "$dst")"
  if [[ "$profile" == "b1" ]]; then
    info ""
    info "Next steps for Test B1:"
    info "  1. Reboot normally (do not Option-boot) and verify Tahoe boots cleanly."
    info "  2. Run: sudo zsh ${SCRIPT_NAME} pmset-test"
    info "  3. Unplug charger, close lid for 3-5 minutes, then open lid to wake."
    info "  4. Run: sudo zsh ${SCRIPT_NAME} collect"
  elif [[ "$profile" == "b2" ]]; then
    info ""
    info "Next steps for Test B2:"
    info "  1. Reboot normally via default Boot0080 (not Option -> EFI Boot)."
    info "  2. In the OpenCore picker, ensure Tahoe is the default entry (Control+Enter on Tahoe once)."
    info "  3. Once booted into Tahoe, run: sudo zsh ${SCRIPT_NAME} pmset-test"
    info "  4. Unplug charger, close lid for 3-5 minutes, then open lid to wake."
    info "  5. Run: sudo zsh ${SCRIPT_NAME} collect"
  fi
}

cmd_rollback() {
  require_root "rollback"
  resolve_internal_esp
  info "Internal OpenCore ESP: $ESP_DEV ($ESP_MNT)"

  local dst="$ESP_MNT/EFI/OC/config.plist"
  local esp_bak="$ESP_MNT/EFI/OC/config.plist.t2s4-baseline.bak"
  local esp_sha="$ESP_MNT/EFI/OC/config.plist.t2s4-baseline.sha256"
  local local_bak="$STATE_DIR/baseline/EFI/OC/config.plist"
  local local_sha="$STATE_DIR/baseline/config.plist.sha256"

  local src="" sha_file=""
  if [[ -f "$esp_bak" ]]; then
    src="$esp_bak"
    [[ -f "$esp_sha" ]] && sha_file="$esp_sha"
  elif [[ -f "$local_bak" ]]; then
    src="$local_bak"
    [[ -f "$local_sha" ]] && sha_file="$local_sha"
  else
    die "No baseline backup found on ESP ($esp_bak) or locally ($local_bak)."
  fi

  local src_sha expected_sha=""
  src_sha="$(sha256_file "$src")"
  if [[ -n "$sha_file" && -f "$sha_file" ]]; then
    expected_sha="$(awk '{ print tolower($1); exit }' "$sha_file")"
    if [[ -n "$expected_sha" && "$src_sha" != "$expected_sha" ]]; then
      die "Baseline backup SHA-256 mismatch (expected $expected_sha, got $src_sha) for $src."
    fi
  fi

  if [[ -x "$PLUTIL_BIN" ]]; then
    "$PLUTIL_BIN" -lint "$src" >/dev/null || die "Baseline backup $src failed plutil -lint."
  fi

  local tmp_esp="$ESP_MNT/EFI/OC/config.plist.t2s4-rollback.$$"
  cp -p "$src" "$tmp_esp"
  mv -f "$tmp_esp" "$dst"
  sync

  local restored_sha
  restored_sha="$(sha256_file "$dst")"
  [[ "$restored_sha" == "$src_sha" ]] || die "Post-rollback SHA-256 verification failed."

  info "Restored baseline config.plist from $src (SHA-256: $restored_sha)."

  if (( SKIP_PMSET == 0 )) && command -v pmset >/dev/null 2>&1; then
    if pmset -a hibernatemode 0 standby 0 >/dev/null 2>&1; then
      info "Set safe daily sleep settings: pmset -a hibernatemode 0 standby 0"
    else
      warn "Could not update pmset (expected if running inside macOS Recovery)."
    fi
  fi
}

cmd_pmset_test() {
  require_root "pmset-test"
  if [[ "$STANDBY_DELAY" != <-> ]] || (( STANDBY_DELAY < 10 )); then
    die "Invalid --delay '$STANDBY_DELAY' (must be integer seconds >= 10)."
  fi
  mkdir -p "$STATE_DIR/baseline"
  if [[ ! -f "$STATE_DIR/baseline/pmset-custom.txt" ]]; then
    pmset -g custom > "$STATE_DIR/baseline/pmset-custom.txt" 2>&1 || true
  fi
  pmset -b hibernatemode 3 standby 1 standbydelaylow "$STANDBY_DELAY" standbydelayhigh "$STANDBY_DELAY"
  info "Configured fast battery standby test (hibernatemode=3, standby=1, delay=${STANDBY_DELAY}s):"
  pmset -g | grep -E "hibernatemode|standby|powernap|tcpkeepalive" || true
}

cmd_pmset_safe() {
  require_root "pmset-safe"
  pmset -a hibernatemode 0 standby 0
  info "Configured safe S3-only daily sleep (hibernatemode=0, standby=0):"
  pmset -g | grep -E "hibernatemode|standby|powernap|tcpkeepalive" || true
}

cmd_pmset_restore() {
  require_root "pmset-restore"
  pmset restoredefaults
  info "Restored macOS default power management settings:"
  pmset -g | grep -E "hibernatemode|standby|powernap|tcpkeepalive" || true
}

cmd_status() {
  info "T2 S4 Sleep Test Helper v${SCRIPT_VERSION}"
  info "Model (hw.model):   $(sysctl -n hw.model 2>/dev/null || echo unknown)"
  info "macOS:              $(sw_vers -productVersion 2>/dev/null || echo unknown) ($(sw_vers -buildVersion 2>/dev/null || echo unknown))"
  info "Uptime:             $(uptime 2>/dev/null || echo unknown)"
  local oc_ver
  oc_ver="$(nvram "${OC_NVRAM_GUID}:opencore-version" 2>/dev/null | awk '{print $2}' || true)"
  info "OpenCore NVRAM:     ${oc_ver:-not detected (native boot)}"
  info ""
  info "Current pmset:"
  pmset -g 2>/dev/null | grep -E "hibernatemode|standby|powernap|tcpkeepalive" || true
  info ""
  info "Local baseline dir: $STATE_DIR/baseline"
  if [[ -f "$STATE_DIR/baseline/config.plist.sha256" ]]; then
    info "Saved baseline SHA: $(cat "$STATE_DIR/baseline/config.plist.sha256")"
  else
    info "Saved baseline SHA: (none yet; run 'backup' first)"
  fi

  if (( EUID == 0 )) || [[ "${T2_S4_ALLOW_NONROOT:-0}" == "1" ]]; then
    if resolve_internal_esp 2>/dev/null; then
      local cfg="$ESP_MNT/EFI/OC/config.plist"
      info ""
      info "Internal ESP:       $ESP_DEV ($ESP_MNT)"
      info "Active EFI profile: $(detect_profile_name "$cfg")"
      info "Active config SHA:  $(sha256_file "$cfg")"
      if [[ -f "$ESP_MNT/EFI/OC/config.plist.t2s4-baseline.bak" ]]; then
        info "ESP baseline bak:   present"
      else
        info "ESP baseline bak:   missing"
      fi
    fi
  else
    info ""
    info "(Run with sudo to also inspect the internal EFI partition.)"
  fi
}

redact_stream() {
  local cur_user="${SUDO_USER:-${USER:-}}"
  local cur_host="" cur_host2=""
  cur_host="$(scutil --get LocalHostName 2>/dev/null || true)"
  cur_host2="$(hostname -s 2>/dev/null || true)"

  # Avoid scrubbing generic system tokens like root, admin, or short substrings.
  case "$cur_user" in
    ""|root|admin|user|mac|macOS) cur_user="" ;;
    *) (( ${#cur_user} < 3 )) && cur_user="" ;;
  esac
  case "$cur_host" in
    ""|Mac|MacBook|iMac|localhost) cur_host="" ;;
    *) (( ${#cur_host} < 4 )) && cur_host="" ;;
  esac
  case "$cur_host2" in
    ""|Mac|MacBook|iMac|localhost|"$cur_host") cur_host2="" ;;
    *) (( ${#cur_host2} < 4 )) && cur_host2="" ;;
  esac

  awk -v u="$cur_user" -v h="$cur_host" -v h2="$cur_host2" '
    function replace_literal(str, pat, rep,    out, pos, plen) {
      if (pat == "") return str
      plen = length(pat)
      out = ""
      while ((pos = index(str, pat)) > 0) {
        out = out substr(str, 1, pos - 1) rep
        str = substr(str, pos + plen)
      }
      return out str
    }
    {
      line = $0
      if (redact_next_xml) {
        gsub(/<string>[^<]*<\/string>/, "<string><REDACTED></string>", line)
        gsub(/<data>[^<]*<\/data>/, "<data><REDACTED></data>", line)
        redact_next_xml = 0
      }
      if (line ~ /<key>(SystemSerialNumber|MLB|SystemUUID|ROM|ApECID)<\/key>/) {
        if (line ~ /<(string|data)>[^<]*<\/(string|data)>/) {
          gsub(/<string>[^<]*<\/string>/, "<string><REDACTED></string>", line)
          gsub(/<data>[^<]*<\/data>/, "<data><REDACTED></data>", line)
        } else {
          redact_next_xml = 1
        }
      }
      line = replace_literal(line, u, "<REDACTED_USER>")
      line = replace_literal(line, h, "<REDACTED_HOST>")
      line = replace_literal(line, h2, "<REDACTED_HOST>")
      print line
    }
  ' | sed -E \
    -e 's/([Ss]erial[[:space:]_-]*[Nn]umber[[:space:]]*[:=][[:space:]]*)[^[:space:],;]+/\1<REDACTED_SERIAL>/g' \
    -e 's/(([Hh]ardware|[Ss]ystem|[Vv]olume|[Dd]isk|[Pp]artition)[[:space:]]+UUID[[:space:]]*[:=][[:space:]]*)[0-9A-Fa-f-]+/\1<REDACTED_UUID>/g' \
    -e 's/([Pp]rovisioning[[:space:]]+UDID[[:space:]]*[:=][[:space:]]*)[0-9A-Fa-f-]+/\1<REDACTED_UDID>/g' \
    -e 's/(([Aa]p)?ECID[[:space:]]*[:=][[:space:]]*)[^[:space:],;]+/\1<REDACTED_ECID>/g' \
    -e 's/(([0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2})/<REDACTED_MAC>/g' \
    -e 's/(\/Users\/)[^\/[:space:]:"]+/\1<REDACTED_USER>/g'
}

nvram_presence_line() {
  local var="$1"
  local raw=""
  if raw="$(nvram "${APPLE_NVRAM_GUID}:${var}" 2>/dev/null)"; then
    local val="${raw#*$'\t'}"
    print -r -- "  ${var}: PRESENT (${#val} chars; value omitted for privacy)"
  else
    print -r -- "  ${var}: absent"
  fi
}

cmd_collect() {
  local ts report_path
  ts="$(date -u '+%Y%m%dT%H%M%SZ')"
  if [[ -n "$OUT_PATH" ]]; then
    report_path="$OUT_PATH"
  else
    local target_home="$HOME"
    if [[ -n "${SUDO_USER:-}" ]]; then
      local su_home
      su_home="$(eval print -r -- "~${SUDO_USER}" 2>/dev/null || true)"
      [[ -d "$su_home" ]] && target_home="$su_home"
    fi
    if [[ -d "$target_home/Desktop" ]]; then
      report_path="$target_home/Desktop/T2-S4-Report-${ts}.txt"
    else
      report_path="$STATE_DIR/T2-S4-Report-${ts}.txt"
      mkdir -p "$STATE_DIR"
    fi
  fi

  TMP_WORK_DIR="$(mktemp -d /tmp/t2-s4-collect.XXXXXX)"
  local raw_report="$TMP_WORK_DIR/raw.txt"

  {
    print -r -- "=== T2 S4 Sleep/Wake Diagnostic Report (Helper v${SCRIPT_VERSION}) ==="
    print -r -- "Generated UTC: $(date -u '+%Y-%m-%dT%H:%M:%SZ')"
    print -r -- ""

    print -r -- "=== 1. System & Firmware Summary ==="
    print -r -- "hw.model: $(sysctl -n hw.model 2>/dev/null || echo unknown)"
    sw_vers 2>/dev/null || true
    uname -a 2>/dev/null || true
    uptime 2>/dev/null || true
    if command -v system_profiler >/dev/null 2>&1; then
      system_profiler SPHardwareDataType SPiBridgeDataType 2>/dev/null \
        | grep -E "Model Name|Model Identifier|Processor|Memory|System Firmware Version|OS Loader Version|BridgeOS|Model Name:" \
        | grep -v -iE "Serial|UUID|UDID|ECID|Chip ID" || true
    fi
    print -r -- ""

    print -r -- "=== 2. OpenCore & Hibernation NVRAM State ==="
    print -r -- "opencore-version: $(nvram "${OC_NVRAM_GUID}:opencore-version" 2>/dev/null | awk '{print $2}' || echo absent)"
    print -r -- "boot-args:        $(nvram "${APPLE_NVRAM_GUID}:boot-args" 2>/dev/null | sed 's/^[^	]*	//' || echo absent)"
    local hk
    for hk in "${HIBERNATE_NVRAM_KEYS[@]}"; do
      nvram_presence_line "$hk"
    done
    print -r -- ""

    print -r -- "=== 3. Active EFI Profile & Config Diff vs Baseline ==="
    if (( EUID == 0 )) || [[ "${T2_S4_ALLOW_NONROOT:-0}" == "1" ]]; then
      if resolve_internal_esp 2>/dev/null; then
        local cfg="$ESP_MNT/EFI/OC/config.plist"
        print -r -- "Internal ESP: $ESP_DEV"
        print -r -- "Active profile: $(detect_profile_name "$cfg")"
        print -r -- "Active config.plist SHA-256: $(sha256_file "$cfg")"
        local base_cfg="$STATE_DIR/baseline/EFI/OC/config.plist"
        [[ -f "$base_cfg" ]] || base_cfg="$ESP_MNT/EFI/OC/config.plist.t2s4-baseline.bak"
        if [[ -f "$base_cfg" && -x "$PLUTIL_BIN" ]]; then
          local bx="$TMP_WORK_DIR/b.xml" cx="$TMP_WORK_DIR/c.xml"
          "$PLUTIL_BIN" -convert xml1 -o "$bx" "$base_cfg" 2>/dev/null || true
          "$PLUTIL_BIN" -convert xml1 -o "$cx" "$cfg" 2>/dev/null || true
          if [[ -f "$bx" && -f "$cx" ]]; then
            diff -U 6 "$bx" "$cx" || true
          fi
        else
          print -r -- "(baseline config.plist unavailable for diff)"
        fi

        local -a oc_logs
        oc_logs=("$ESP_MNT"/opencore-*.txt(N.om))
        if (( ${#oc_logs[@]} > 0 )); then
          print -r -- ""
          print -r -- "=== 3b. OpenCore ESP Logs (tail of newest 2) ==="
          local lf idx=0
          for lf in "${oc_logs[@]}"; do
            (( idx >= 2 )) && break
            print -r -- "--- ${lf:t} ---"
            tail -n 120 "$lf" 2>/dev/null || true
            (( idx += 1 ))
          done
        else
          print -r -- "OpenCore ESP logs: none found (normal for Release OpenCore)"
        fi
      else
        print -r -- "(could not mount internal ESP)"
      fi
    else
      print -r -- "(re-run with sudo to include EFI profile diff and OpenCore ESP logs)"
    fi
    print -r -- ""

    print -r -- "=== 4. Power Management & Battery ==="
    pmset -g 2>/dev/null || true
    print -r -- "--- pmset -g custom ---"
    pmset -g custom 2>/dev/null || true
    print -r -- "--- pmset -g batt ---"
    pmset -g batt 2>/dev/null || true
    print -r -- "--- pmset -g stats ---"
    pmset -g stats 2>/dev/null || true
    print -r -- "--- Battery Health (AppleSmartBattery) ---"
    ioreg -rn AppleSmartBattery 2>/dev/null \
      | grep -E '"(CycleCount|DesignCapacity|AppleRawMaxCapacity|MaxCapacity|CurrentCapacity|IsCharging|ExternalConnected|Temperature|Voltage)"' || true
    print -r -- "--- pmset -g log (last 120 lines) ---"
    pmset -g log 2>/dev/null | tail -n 120 || true
    print -r -- ""

    print -r -- "=== 5. Kernel Sleep/Wake/Hibernate Log (last ${LOG_WINDOW}) ==="
    if whence -p log >/dev/null 2>&1; then
      command log show --last "$LOG_WINDOW" \
        --predicate 'process == "kernel" AND (eventMessage CONTAINS "PMRD:" OR eventMessage CONTAINS "hibernate" OR eventMessage CONTAINS "Hibernate" OR eventMessage CONTAINS "Wake" OR eventMessage CONTAINS "AppleSSM" OR eventMessage CONTAINS "SMC shutdown" OR eventMessage CONTAINS "Sleep Wake failure")' \
        --style compact 2>/dev/null | tail -n 250 || true
    fi
    print -r -- ""

    print -r -- "=== 6. Recent Sleep/Wake & ResetCounter Diagnostic Reports (last 7 days) ==="
    if [[ -d "$DIAG_DIR" ]]; then
      local -a diag_files
      diag_files=(${(f)"$(find "$DIAG_DIR" -maxdepth 1 -mtime -7 \( -iname '*Sleep*Wake*' -o -iname '*ResetCounter*' -o -iname '*panic*' -o -iname '*BridgeOS*' \) 2>/dev/null | sort)"})
      if (( ${#diag_files[@]} == 0 )); then
        print -r -- "(none found in last 7 days)"
      else
        local df
        for df in "${diag_files[@]}"; do
          print -r -- "--- ${df:t} ---"
          # Strip huge single-line base64 stackshot blobs and cap excerpt size per file.
          sed -E 's/"macOSProcessedStackshotData":"[^"]*"/"macOSProcessedStackshotData":"<OMITTED>"/g' "$df" 2>/dev/null \
            | head -c 8192 | head -n 60 || true
          print -r -- ""
        done
      fi
    fi
  } > "$raw_report"

  mkdir -p "${report_path:h}"
  redact_stream < "$raw_report" > "$report_path"
  if [[ -n "${SUDO_USER:-}" ]]; then
    chown "$SUDO_USER" "$report_path" 2>/dev/null || true
  fi
  info "Wrote redacted diagnostic report -> $report_path"
  info "SHA-256: $(sha256_file "$report_path")"
}

# Parse command and flags (flags may appear before or after command).
COMMAND=""
SUBARG=""
while (( $# > 0 )); do
  case "$1" in
    status|backup|rollback|pmset-test|pmset-safe|pmset-restore|collect)
      [[ -z "$COMMAND" ]] || die "Multiple commands specified ($COMMAND and $1)."
      COMMAND="$1"
      shift
      ;;
    apply)
      [[ -z "$COMMAND" ]] || die "Multiple commands specified ($COMMAND and apply)."
      (( $# >= 2 )) || die "apply requires a profile: b1, b2, or baseline"
      COMMAND="apply"
      SUBARG="$2"
      shift 2
      ;;
    --efi)
      (( $# >= 2 )) || die "--efi requires a device (e.g. disk0s1)"
      EFI_OVERRIDE="$2"
      shift 2
      ;;
    --usb)
      (( $# >= 2 )) || die "--usb requires a device or mount path"
      USB_TARGET="$2"
      shift 2
      ;;
    --state-dir)
      (( $# >= 2 )) || die "--state-dir requires a directory path"
      STATE_DIR="$2"
      shift 2
      ;;
    --ocvalidate)
      (( $# >= 2 )) || die "--ocvalidate requires a binary path"
      OCVALIDATE_BIN="$2"
      shift 2
      ;;
    --delay)
      (( $# >= 2 )) || die "--delay requires seconds (integer >= 10)"
      STANDBY_DELAY="$2"
      shift 2
      ;;
    --last)
      (( $# >= 2 )) || die "--last requires a log window (e.g. 4h, 30m)"
      LOG_WINDOW="$2"
      shift 2
      ;;
    --out)
      (( $# >= 2 )) || die "--out requires an output file path"
      OUT_PATH="$2"
      shift 2
      ;;
    --refresh-baseline)
      REFRESH_BASELINE=1
      shift
      ;;
    --no-pmset)
      SKIP_PMSET=1
      shift
      ;;
    --yes)
      AUTO_YES=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      die "Unknown argument: $1 (use --help for usage)"
      ;;
  esac
done

[[ -n "$COMMAND" ]] || { usage; exit 2; }

case "$COMMAND" in
  status)        cmd_status ;;
  backup)        cmd_backup ;;
  apply)         cmd_apply "$SUBARG" ;;
  rollback)      cmd_rollback ;;
  pmset-test)    cmd_pmset_test ;;
  pmset-safe)    cmd_pmset_safe ;;
  pmset-restore) cmd_pmset_restore ;;
  collect)       cmd_collect ;;
esac
