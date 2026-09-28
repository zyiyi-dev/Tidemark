#!/bin/zsh
set -euo pipefail

app_path="${1:?用法: notarize_release.zsh <App路径> <公证profile>}"
profile="${2:?缺少 notarytool profile}"
archive="${app_path:r}.zip"

[[ -d "$app_path" && "$app_path" == *.app ]] || { print -u2 "无效 App 路径"; exit 1; }
/usr/bin/ditto -c -k --keepParent "$app_path" "$archive"
/usr/bin/xcrun notarytool submit "$archive" --keychain-profile "$profile" --wait
/usr/bin/xcrun stapler staple "$app_path"
/usr/bin/xcrun stapler validate "$app_path"
/usr/sbin/spctl --assess --type execute --verbose=4 "$app_path"
