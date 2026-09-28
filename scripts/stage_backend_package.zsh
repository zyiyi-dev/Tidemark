# Stage backend/app into an app bundle and check the copy.
# Source from build_app.zsh and verify_app_bundle.zsh.
# Copies every .py (directory structure kept) and the Markdown rules under
# resources/, skipping __pycache__ and hidden paths. Nothing else in resources/
# ships. A failed find exits instead of looking complete.

stage_backend_package() {
  local source="$1"
  local dest="$2"
  [[ -d "$source" ]] || { print -u2 "后端包不存在：$source"; exit 1; }
  mkdir -p "$dest"
  local files file relative
  if ! files="$(find "$source" \( -name '__pycache__' -o -name '.*' \) -prune -o -type f \( -name '*.py' -o -path "$source/resources/*" -name '*.md' \) -print)"; then
    print -u2 "后端打包失败：无法枚举 $source"
    exit 1
  fi
  while IFS= read -r file; do
    [[ -n "$file" ]] || continue
    relative="${file#$source/}"
    mkdir -p "$dest/${relative:h}"
    cp "$file" "$dest/$relative"
  done <<< "$files"
}

assert_backend_modules_copied() {
  local source="$1"
  local staged="$2"
  local files
  if ! files="$(find "$source" -name '__pycache__' -prune -o -type f -name '*.py' -print)"; then
    print -u2 "App 后端模块清单读取失败"
    exit 1
  fi
  local file relative
  while IFS= read -r file; do
    [[ -n "$file" ]] || continue
    relative="${file#$source/}"
    if [[ ! -f "$staged/$relative" ]]; then
      print -u2 "App 缺少后端模块：$relative"
      exit 1
    fi
  done <<< "$files"
}
