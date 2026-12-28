#!/bin/zsh
# Restore-T2-EFI.command: Download, SHA-256-verify, and restore a known-good
# T2 Recovery EFI onto a user-selected internal ESP, OPENCORE partition, or
# FAT32 USB flash drive from macOS Recovery Terminal (or normal macOS).
#
# Uses only macOS Recovery BaseSystem tools (no Python, plutil, or jq required).

set -euo pipefail

REPO_SLUG="cook0001/T2-Recovery-EFIs"
RELEASE_TAG=""
BASE_URL_OVERRIDE=""
MODEL_OVERRIDE=""
DEVICE_OVERRIDE=""
DRY_RUN=0
NO_BACKUP=0
AUTO_YES=0

typeset -a DROPPED_T2_MODELS
DROPPED_T2_MODELS=(
  "MacBookAir8,1"
  "MacBookAir8,2"
  "MacBookAir9,1"
  "MacBookPro15,1"
  "MacBookPro15,2"
  "MacBookPro15,3"
  "MacBookPro15,4"
  "MacBookPro16,3"
  "Macmini8,1"
  "iMacPro1,1"
)

typeset -a LINUX_EFI_DIRS
LINUX_EFI_DIRS=(
  "ubuntu" "fedora" "debian" "arch" "grub" "systemd"
  "nixos" "opensuse" "manjaro" "kali" "centos" "rhel" "endeavouros"
)

typeset -a MOUNTED_BY_SCRIPT
MOUNTED_BY_SCRIPT=()
TMP_WORK_DIR=""

usage() {
  cat <<'EOF'
Usage: zsh Restore-T2-EFI.command [options]

Downloads, SHA-256-verifies, and restores a known-good OpenCore Recovery EFI
for one of the 10 Intel T2 Macs dropped from macOS 26 Tahoe.

Options:
  --tag <tag>         Use a specific release tag (e.g. v1.0.0-rc.1) instead of latest
  --model <Model>     Override target Mac model (e.g. MacBookPro15,1)
  --device <diskXsY>  Target a specific partition instead of showing the menu
  --dry-run           Download, verify SHA-256, and inspect target without writing
  --no-backup         Do not move existing EFI/OC into EFI/OC-Backup-<timestamp>
  --yes               Skip interactive confirmation prompts (requires --device)
  --base-url <url>    Override release asset download base URL (for testing/mirrors)
  -h, --help          Show this help message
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

is_dropped_t2_model() {
  local candidate="$1"
  local m
  for m in "${DROPPED_T2_MODELS[@]}"; do
    if [[ "$m" == "$candidate" ]]; then
      return 0
    fi
  done
  return 1
}

is_opencore_booted() {
  local oc_ver=""
  oc_ver="$(nvram 4D1FDA02-38C7-4A6A-9CC6-4BCCA8B30102:opencore-version 2>/dev/null || true)"
  [[ -n "$oc_ver" ]]
}

prompt_select_model() {
  local i choice
  info ""
  info "Select your exact dropped Intel T2 Mac model:"
  for (( i = 1; i <= ${#DROPPED_T2_MODELS[@]}; i++ )); do
    printf "  %2d) %s\n" "$i" "${DROPPED_T2_MODELS[$i]}"
  done
  info "   q) Quit"
  while true; do
    printf "Enter model number (1-%d or q): " "${#DROPPED_T2_MODELS[@]}"
    read -r choice
    if [[ "$choice" == "q" || "$choice" == "Q" ]]; then
      info "Cancelled."
      exit 0
    fi
    if [[ "$choice" == <-> ]] && (( choice >= 1 && choice <= ${#DROPPED_T2_MODELS[@]} )); then
      SELECTED_MODEL="${DROPPED_T2_MODELS[$choice]}"
      return 0
    fi
    warn "Invalid selection: $choice"
  done
}

resolve_target_model() {
  if [[ -n "$MODEL_OVERRIDE" ]]; then
    if ! is_dropped_t2_model "$MODEL_OVERRIDE"; then
      die "Unsupported model '$MODEL_OVERRIDE'. Only the 10 Tahoe-dropped Intel T2 Macs are supported."
    fi
    SELECTED_MODEL="$MODEL_OVERRIDE"
    info "Target model (explicit): $SELECTED_MODEL"
    return 0
  fi

  local detected=""
  detected="$(sysctl -n hw.model 2>/dev/null || true)"

  if is_opencore_booted; then
    warn "OpenCore NVRAM variables are present — hw.model ('$detected') may be spoofed by T2TahoeFixup."
    warn "For automatic model detection, boot native macOS Recovery (Command+R without OpenCore)."
    if (( AUTO_YES == 1 )); then
      die "Refusing to trust hw.model under OpenCore in --yes mode; pass --model <Model> explicitly."
    fi
    prompt_select_model
    return 0
  fi

  if [[ -z "$detected" ]]; then
    die "Could not detect Mac model via sysctl hw.model. Pass --model <Model> explicitly."
  fi

  if ! is_dropped_t2_model "$detected"; then
    die "Detected model '$detected' is not one of the 10 Tahoe-dropped Intel T2 Macs. Refusing to continue."
  fi

  SELECTED_MODEL="$detected"
  info "Detected authentic T2 model: $SELECTED_MODEL"
}

diskutil_field() {
  local info_text="$1"
  local label="$2"
  print -r -- "$info_text" | awk -F':' -v key="$label" '
    $1 ~ "^[[:space:]]*" key "[[:space:]]*$" {
      sub(/^[^:]*:[[:space:]]*/, "", $0)
      gsub(/[[:space:]]+$/, "", $0)
      print $0
      exit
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

inspect_mount_flags() {
  local mnt="$1"
  HAS_OC=0
  HAS_WIN=0
  HAS_APPLE=0
  HAS_LINUX=0
  OC_DETAIL=""

  if [[ -d "$mnt/EFI/OC" ]]; then
    HAS_OC=1
    if [[ -f "$mnt/EFI/OC/config.plist" ]]; then
      local ver_hint=""
      ver_hint="$(awk '
        /<key>(BridgePatcher|OCLP)-Version<\/key>/ {
          if ($0 ~ /<string>/) {
            sub(/.*<string>/, "", $0)
            sub(/<\/string>.*/, "", $0)
            print $0
            exit
          }
          found=1
          next
        }
        found && /<string>/ {
          sub(/.*<string>/, "", $0)
          sub(/<\/string>.*/, "", $0)
          print $0
          exit
        }
      ' "$mnt/EFI/OC/config.plist" 2>/dev/null || true)"
      if [[ -n "$ver_hint" ]]; then
        OC_DETAIL=" ($ver_hint)"
      fi
    fi
  fi
  if [[ -d "$mnt/EFI/Microsoft" || -f "$mnt/EFI/Microsoft/Boot/bootmgfw.efi" ]]; then
    HAS_WIN=1
  fi
  if [[ -d "$mnt/EFI/APPLE" ]]; then
    HAS_APPLE=1
  fi
  local ldir
  for ldir in "${LINUX_EFI_DIRS[@]}"; do
    if [[ -d "$mnt/EFI/$ldir" ]]; then
      HAS_LINUX=1
      break
    fi
  done
}

discover_candidate_partitions() {
  typeset -g -a CAND_DEVS CAND_LABELS CAND_LOCS CAND_SIZES CAND_FLAGS CAND_HAS_OC CAND_HAS_LINUX
  CAND_DEVS=()
  CAND_LABELS=()
  CAND_LOCS=()
  CAND_SIZES=()
  CAND_FLAGS=()
  CAND_HAS_OC=()
  CAND_HAS_LINUX=()

  local raw_list
  raw_list="$(diskutil list 2>/dev/null || true)"
  [[ -n "$raw_list" ]] || die "diskutil list returned no output."

  typeset -a oc_idx other_idx
  oc_idx=()
  other_idx=()

  local -a raw_devs
  raw_devs=(${(f)"$(print -r -- "$raw_list" | awk '
    /^[[:space:]]+[0-9]+:/ {
      line = $0
      if (line ~ /EFI|Microsoft Basic Data|DOS_FAT_32|DOS_FAT_16|C12A7328-F81F-11D2-BA4B-00A0C93EC93B/) {
        dev = $NF
        if (dev ~ /^disk[0-9]+s[0-9]+$/) print dev
      }
    }
  ')"})

  local dev info_text vol_name part_size loc fs_type mnt flags
  local -a tmp_devs tmp_labels tmp_locs tmp_sizes tmp_flags tmp_oc tmp_linux
  tmp_devs=()
  tmp_labels=()
  tmp_locs=()
  tmp_sizes=()
  tmp_flags=()
  tmp_oc=()
  tmp_linux=()

  for dev in "${raw_devs[@]}"; do
    info_text="$(diskutil info "$dev" 2>/dev/null || true)"
    [[ -n "$info_text" ]] || continue

    # Skip virtual/synthesized disk images such as Recovery BaseSystem.
    local virtual_flag=""
    virtual_flag="$(diskutil_field "$info_text" "Virtual")"
    if [[ "$virtual_flag" == "Yes" ]]; then
      continue
    fi

    fs_type="$(diskutil_field "$info_text" "Type (Bundle)")"
    if [[ -n "$fs_type" && "$fs_type" != *msdos* && "$fs_type" != *fat* && "$fs_type" != *efi* ]]; then
      # Allow unformatted-bundle-string ESPs where Partition Type is EFI.
      local ptype=""
      ptype="$(diskutil_field "$info_text" "Partition Type")"
      if [[ "$ptype" != "EFI" && "$ptype" != "C12A7328-F81F-11D2-BA4B-00A0C93EC93B" ]]; then
        continue
      fi
    fi

    vol_name="$(diskutil_field "$info_text" "Volume Name")"
    [[ -n "$vol_name" ]] || vol_name="(unnamed)"
    part_size="$(diskutil_field "$info_text" "Disk Size")"
    part_size="${part_size%% \(*}"
    [[ -n "$part_size" ]] || part_size="unknown"
    loc="$(diskutil_field "$info_text" "Device Location")"
    [[ -n "$loc" ]] || loc="Unknown"

    HAS_OC=0; HAS_WIN=0; HAS_APPLE=0; HAS_LINUX=0; OC_DETAIL=""
    flags=""
    if mount_partition_if_needed "$dev"; then
      mnt="$REPLY"
      inspect_mount_flags "$mnt"
      (( HAS_OC == 1 )) && flags+="[EXISTING OPENCORE${OC_DETAIL}] "
      (( HAS_WIN == 1 )) && flags+="[Windows - preserved] "
      (( HAS_APPLE == 1 )) && flags+="[APPLE - preserved] "
      (( HAS_LINUX == 1 )) && flags+="[WARNING: Linux bootloader] "
    else
      flags="[unmounted - could not inspect without root] "
    fi
    [[ -n "$flags" ]] || flags="[empty / no OpenCore]"

    tmp_devs+=("$dev")
    tmp_labels+=("$vol_name")
    tmp_locs+=("$loc")
    tmp_sizes+=("$part_size")
    tmp_flags+=("${flags% }")
    tmp_oc+=("$HAS_OC")
    tmp_linux+=("$HAS_LINUX")
    local idx="${#tmp_devs[@]}"
    if (( HAS_OC == 1 )); then
      oc_idx+=("$idx")
    else
      other_idx+=("$idx")
    fi
  done

  # Order partitions with existing OpenCore first for clarity.
  local k
  for k in "${oc_idx[@]}" "${other_idx[@]}"; do
    CAND_DEVS+=("${tmp_devs[$k]}")
    CAND_LABELS+=("${tmp_labels[$k]}")
    CAND_LOCS+=("${tmp_locs[$k]}")
    CAND_SIZES+=("${tmp_sizes[$k]}")
    CAND_FLAGS+=("${tmp_flags[$k]}")
    CAND_HAS_OC+=("${tmp_oc[$k]}")
    CAND_HAS_LINUX+=("${tmp_linux[$k]}")
  done
}

select_target_partition() {
  if [[ -n "$DEVICE_OVERRIDE" ]]; then
    if [[ "$DEVICE_OVERRIDE" != disk<->s<-> ]]; then
      die "Invalid --device '$DEVICE_OVERRIDE' (expected diskXsY, e.g. disk0s1)."
    fi
    TARGET_DEV="$DEVICE_OVERRIDE"
    TARGET_HAS_LINUX=0
    if mount_partition_if_needed "$TARGET_DEV"; then
      TARGET_MNT="$REPLY"
      inspect_mount_flags "$TARGET_MNT"
      TARGET_HAS_LINUX="$HAS_LINUX"
    else
      die "Could not mount target partition $TARGET_DEV (run in macOS Recovery Terminal or with sudo)."
    fi
    info "Selected target partition (--device): $TARGET_DEV ($TARGET_MNT)"
    return 0
  fi

  info ""
  info "Scanning disks for EFI and FAT32 partitions..."
  discover_candidate_partitions

  if (( ${#CAND_DEVS[@]} == 0 )); then
    die "No eligible EFI or FAT32 partitions found. Check 'diskutil list' or plug in a FAT32 USB flash drive."
  fi

  info ""
  info "Available target partitions:"
  local i
  for (( i = 1; i <= ${#CAND_DEVS[@]}; i++ )); do
    printf "  %2d) %-9s | %-8s | %-10s | %-16s | %s\n" \
      "$i" "${CAND_DEVS[$i]}" "${CAND_LOCS[$i]}" "${CAND_SIZES[$i]}" "${CAND_LABELS[$i]}" "${CAND_FLAGS[$i]}"
  done
  info "   q) Quit without making changes"
  info ""

  local choice
  while true; do
    printf "Select target partition number (1-%d or q): " "${#CAND_DEVS[@]}"
    read -r choice
    if [[ "$choice" == "q" || "$choice" == "Q" ]]; then
      info "Cancelled. No changes were made."
      exit 0
    fi
    if [[ "$choice" == <-> ]] && (( choice >= 1 && choice <= ${#CAND_DEVS[@]} )); then
      TARGET_DEV="${CAND_DEVS[$choice]}"
      TARGET_HAS_LINUX="${CAND_HAS_LINUX[$choice]}"
      if ! mount_partition_if_needed "$TARGET_DEV"; then
        die "Could not mount $TARGET_DEV (run in macOS Recovery Terminal or with sudo)."
      fi
      TARGET_MNT="$REPLY"
      return 0
    fi
    warn "Invalid selection: $choice"
  done
}

download_and_verify_efi() {
  local model="$1"
  local slug="${model//,/.}"
  local zip_name="T2-Recovery-EFI-${slug}.zip"
  local base_url

  if [[ -n "$BASE_URL_OVERRIDE" ]]; then
    base_url="${BASE_URL_OVERRIDE%/}"
  elif [[ -n "$RELEASE_TAG" ]]; then
    base_url="https://github.com/${REPO_SLUG}/releases/download/${RELEASE_TAG}"
  else
    base_url="https://github.com/${REPO_SLUG}/releases/latest/download"
  fi

  TMP_WORK_DIR="$(mktemp -d /tmp/t2-recovery-efi.XXXXXX)"
  local sums_file="$TMP_WORK_DIR/SHA256SUMS.txt"
  local zip_file="$TMP_WORK_DIR/$zip_name"
  local extract_dir="$TMP_WORK_DIR/extracted"

  info ""
  info "Downloading checksums from: ${base_url}/SHA256SUMS.txt"
  if ! curl -fsSL --retry 2 --connect-timeout 20 -o "$sums_file" "${base_url}/SHA256SUMS.txt"; then
    die "Failed to download SHA256SUMS.txt from ${base_url}. Check network connectivity (Wi-Fi/Ethernet) or --tag."
  fi

  local expected_sha=""
  expected_sha="$(awk -v target="$zip_name" '$2 == target && $1 ~ /^[0-9a-fA-F]{64}$/ { print tolower($1); exit }' "$sums_file")"
  if [[ -z "$expected_sha" ]]; then
    die "Could not find a valid SHA-256 entry for $zip_name in SHA256SUMS.txt."
  fi

  info "Downloading recovery EFI:   ${base_url}/${zip_name}"
  if ! curl -fsSL --retry 2 --connect-timeout 20 -o "$zip_file" "${base_url}/${zip_name}"; then
    die "Failed to download ${zip_name} from ${base_url}."
  fi

  local actual_sha=""
  actual_sha="$(shasum -a 256 "$zip_file" | awk '{ print tolower($1) }')"
  if [[ "$actual_sha" != "$expected_sha" ]]; then
    die "SHA-256 mismatch for ${zip_name} (expected ${expected_sha}, got ${actual_sha}). Aborting without touching any disk."
  fi
  info "Verified SHA-256:           ${actual_sha}"

  mkdir -p "$extract_dir"
  if command -v ditto >/dev/null 2>&1; then
    ditto -xk "$zip_file" "$extract_dir"
  elif command -v unzip >/dev/null 2>&1; then
    unzip -q "$zip_file" -d "$extract_dir"
  else
    die "Neither ditto nor unzip is available to extract ${zip_name}."
  fi

  EXTRACTED_EFI_ROOT="$extract_dir/T2-Recovery-EFI-${slug}"
  [[ -d "$EXTRACTED_EFI_ROOT" ]] || die "Archive layout error: missing top-level directory T2-Recovery-EFI-${slug}"
  [[ -f "$EXTRACTED_EFI_ROOT/EFI/OC/OpenCore.efi" ]] || die "Archive validation failed: missing EFI/OC/OpenCore.efi"
  [[ -f "$EXTRACTED_EFI_ROOT/EFI/OC/config.plist" ]] || die "Archive validation failed: missing EFI/OC/config.plist"
  [[ -f "$EXTRACTED_EFI_ROOT/EFI/OC/BridgeVersion.bin" ]] || die "Archive validation failed: missing EFI/OC/BridgeVersion.bin"
  [[ -f "$EXTRACTED_EFI_ROOT/System/Library/CoreServices/BridgeVersion.bin" ]] || die "Archive validation failed: missing System/Library/CoreServices/BridgeVersion.bin"

  if [[ "$model" == "iMacPro1,1" ]]; then
    [[ -f "$EXTRACTED_EFI_ROOT/boot.efi" ]] || die "Archive validation failed: missing root boot.efi for iMacPro1,1"
    [[ -f "$EXTRACTED_EFI_ROOT/BridgeVersion.bin" ]] || die "Archive validation failed: missing root BridgeVersion.bin for iMacPro1,1"
  else
    [[ -f "$EXTRACTED_EFI_ROOT/System/Library/CoreServices/boot.efi" ]] || die "Archive validation failed: missing System/Library/CoreServices/boot.efi"
  fi
}

free_kb_on_mount() {
  local mnt="$1"
  df -k "$mnt" | awk 'NR==2 { print $4 }'
}

dir_kb() {
  local dir="$1"
  du -sk "$dir" | awk '{ print $1 }'
}

prune_oldest_on_esp_backups_if_needed() {
  local mnt="$1"
  local needed_kb="$2"
  local free_kb
  free_kb="$(free_kb_on_mount "$mnt")"
  if (( free_kb >= needed_kb )); then
    return 0
  fi

  local -a old_backups
  old_backups=("$mnt"/EFI/OC-Backup-*(N/on))
  local old
  for old in "${old_backups[@]}"; do
    free_kb="$(free_kb_on_mount "$mnt")"
    (( free_kb >= needed_kb )) && return 0
    info "Pruning older on-ESP backup to free space: ${old:t}"
    rm -rf "$old"
  done
  return 0
}

perform_restore() {
  local mnt="$TARGET_MNT"
  local model="$SELECTED_MODEL"
  local new_kb free_kb

  new_kb="$(dir_kb "$EXTRACTED_EFI_ROOT")"
  # Require payload size + 8 MB safety margin.
  local min_needed_kb=$(( new_kb + 8192 ))

  info ""
  info "Restore plan:"
  info "  Model:            $model"
  info "  Target partition: $TARGET_DEV ($mnt)"
  info "  Preserved paths:  EFI/APPLE, EFI/Microsoft, EFI/BOOT, and any other non-OpenCore files"
  if [[ -d "$mnt/EFI/OC" ]]; then
    if (( NO_BACKUP == 1 )); then
      info "  Existing EFI/OC:  will be replaced (--no-backup)"
    else
      info "  Existing EFI/OC:  will be moved to EFI/OC-Backup-<timestamp>/ on $TARGET_DEV (if space allows)"
    fi
  else
    info "  Existing EFI/OC:  none found (fresh recovery write)"
  fi

  if (( TARGET_HAS_LINUX == 1 )); then
    warn "A Linux bootloader was detected on $TARGET_DEV. On T2 Macs, sharing an EFI partition"
    warn "between Linux and OpenCore can cause boot conflicts; a separate FAT32 OPENCORE or USB"
    warn "partition is recommended."
  fi

  if (( DRY_RUN == 1 )); then
    info ""
    info "[DRY RUN] Verification passed. No files were written to $TARGET_DEV."
    return 0
  fi

  [[ -w "$mnt" ]] || die "Target mount point $mnt is not writable (run from macOS Recovery Terminal or with sudo)."

  if (( AUTO_YES == 0 )); then
    local confirm=""
    if (( TARGET_HAS_LINUX == 1 )); then
      printf "Type YES to restore onto Linux-shared partition %s (anything else cancels): " "$TARGET_DEV"
      read -r confirm
      [[ "$confirm" == "YES" ]] || { info "Cancelled. No changes were made."; exit 0; }
    else
      printf "Proceed with restoring %s Recovery EFI onto %s? [y/N]: " "$model" "$TARGET_DEV"
      read -r confirm
      [[ "$confirm" == "y" || "$confirm" == "Y" ]] || { info "Cancelled. No changes were made."; exit 0; }
    fi
  fi

  local backup_created=""
  if [[ -d "$mnt/EFI/OC" && $NO_BACKUP -eq 0 ]]; then
    prune_oldest_on_esp_backups_if_needed "$mnt" "$min_needed_kb"
    free_kb="$(free_kb_on_mount "$mnt")"
    if (( free_kb >= min_needed_kb )); then
      local ts backup_dir
      ts="$(date +%Y%m%d-%H%M%S)"
      backup_dir="$mnt/EFI/OC-Backup-$ts"
      if [[ -e "$backup_dir" ]]; then
        backup_dir="${backup_dir}-$$"
      fi
      mv "$mnt/EFI/OC" "$backup_dir"
      backup_created="${backup_dir:t}"
      info "Moved previous EFI/OC to EFI/${backup_created}"
    else
      warn "Not enough free space on $TARGET_DEV (${free_kb} KB free, need ~${min_needed_kb} KB) to keep EFI/OC backup alongside the new EFI."
      if (( AUTO_YES == 0 )); then
        local nobak=""
        printf "Proceed WITHOUT backing up existing EFI/OC on %s? [y/N]: " "$TARGET_DEV"
        read -r nobak
        [[ "$nobak" == "y" || "$nobak" == "Y" ]] || { info "Cancelled. No changes were made."; exit 0; }
      fi
      rm -rf "$mnt/EFI/OC"
    fi
  elif [[ -d "$mnt/EFI/OC" ]]; then
    rm -rf "$mnt/EFI/OC"
  fi

  # Remove only OpenCore's own System and root boot loader files; never touch EFI/APPLE or EFI/Microsoft.
  rm -rf "$mnt/System"
  rm -f "$mnt/boot.efi" "$mnt/BridgeVersion.bin"

  mkdir -p "$mnt/EFI"
  cp -R "$EXTRACTED_EFI_ROOT/EFI/OC" "$mnt/EFI/OC"
  cp -R "$EXTRACTED_EFI_ROOT/System" "$mnt/System"
  if [[ -f "$EXTRACTED_EFI_ROOT/boot.efi" ]]; then
    cp "$EXTRACTED_EFI_ROOT/boot.efi" "$mnt/boot.efi"
  fi
  if [[ -f "$EXTRACTED_EFI_ROOT/BridgeVersion.bin" ]]; then
    cp "$EXTRACTED_EFI_ROOT/BridgeVersion.bin" "$mnt/BridgeVersion.bin"
  fi

  sync

  [[ -f "$mnt/EFI/OC/OpenCore.efi" && -f "$mnt/EFI/OC/config.plist" ]] \
    || die "Post-copy verification failed on $TARGET_DEV."

  info ""
  info "Success! Restored known-good ${model} Recovery EFI to ${TARGET_DEV}."
  if [[ -n "$backup_created" ]]; then
    info "Previous OpenCore folder saved at: EFI/${backup_created} on ${TARGET_DEV}"
  fi
  info ""
  info "Next steps:"
  info "  1. Choose Apple menu -> Restart (do NOT run 'nvram -c')."
  info "  2. Hold Option (Alt) at startup and choose 'EFI Boot' for ${TARGET_DEV}."
  info "  3. Select your existing macOS Tahoe volume to boot back to the desktop."
  info "  4. Once in macOS, open BridgePatcher to rebuild and reinstall OpenCore normally."
}

while (( $# > 0 )); do
  case "$1" in
    --tag)
      (( $# >= 2 )) || die "--tag requires a value"
      RELEASE_TAG="$2"
      shift 2
      ;;
    --model)
      (( $# >= 2 )) || die "--model requires a value"
      MODEL_OVERRIDE="$2"
      shift 2
      ;;
    --device)
      (( $# >= 2 )) || die "--device requires a value"
      DEVICE_OVERRIDE="$2"
      shift 2
      ;;
    --base-url)
      (( $# >= 2 )) || die "--base-url requires a value"
      BASE_URL_OVERRIDE="$2"
      shift 2
      ;;
    --dry-run)
      DRY_RUN=1
      shift
      ;;
    --no-backup)
      NO_BACKUP=1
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

if (( AUTO_YES == 1 && DRY_RUN == 0 )) && [[ -z "$DEVICE_OVERRIDE" ]]; then
  die "--yes requires --device <diskXsY> so the target partition is always explicit."
fi

info "T2 Recovery EFI Restore Tool"
info "============================"
info "Note: This restores a known-good OpenCore EFI for an EXISTING macOS 26 Tahoe"
info "installation on a dropped Intel T2 Mac. Do not use it for first-time installs."
info ""

resolve_target_model
select_target_partition
download_and_verify_efi "$SELECTED_MODEL"
perform_restore
