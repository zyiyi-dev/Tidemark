# Shared fail-closed release scan. Source from build_app.zsh / verify_app_bundle.zsh.
# Set REJECT_SCAN_FAIL before sourcing to name a broken find or grep (not a hit).
reject_if_found() {
  local message="$1"
  shift
  local hits
  if ! hits="$(find "$@")"; then
    print -u2 "${REJECT_SCAN_FAIL:-内容扫描失败}"
    exit 1
  fi
  if [[ -n "$hits" ]]; then
    print -u2 "$message"
    exit 1
  fi
}

# grep -I reads text files only: the Mach-O executable and the images are not
# scanned for these strings. grep exits 1 for no match and 2+ when the scan
# itself fails.
reject_private_paths() {
  local root="$1"
  local message="$2"
  local scan_status=0
  # `status` is read-only in zsh.
  grep -RIEq --exclude='*.png' --exclude='*.jpg' --exclude='*.icns' \
    '(/Users/|AGENTS\.md|\.local-dev)' "$root" || scan_status=$?
  if (( scan_status == 0 )); then
    print -u2 "$message"
    exit 1
  elif (( scan_status != 1 )); then
    print -u2 "${REJECT_SCAN_FAIL:-内容扫描失败}"
    exit 1
  fi
}

reject_release_content() {
  local root="$1"
  local logs_message="$2"
  local bytecode_message="$3"
  local secrets_message="$4"
  local private_message="$5"
  reject_if_found "$logs_message" \
    "$root" -type f \( -name '*.log' -o -name '*.log.*' -o -name '.DS_Store' \
      -o -name '*.wav' -o -name '*.mp3' -o -name '*.mp4' -o -name '*.mov' -o -name '*.m4a' -o -name '*.webm' \
      -o -name 'AGENTS*' -o -name 'CLAUDE*' -o -path '*/.claude/*' -o -path '*/.local-dev/*' \)
  reject_if_found "$bytecode_message" \
    "$root" \( -type d -name '__pycache__' -o -type f -name '*.pyc' \)
  reject_if_found "$secrets_message" \
    "$root" \( -name 'credentials.json' -o -name '.env' -o -name '.env.*' \
      -o -name '*.sqlite' -o -name '*.sqlite3' -o -name '*.sqlite-*' -o -name '*.sqlite3-*' -o -name '*.db' -o -name '*.db-*' \
      -o -name '*.key' -o -name '*.pem' -o -name '*.p12' -o -name '*.mobileprovision' \)
  reject_private_paths "$root" "$private_message"
}
