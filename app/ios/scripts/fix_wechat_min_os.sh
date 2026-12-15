#!/bin/sh
# WechatOpenSDK 自带的 plist 可能与链接后的 Mach-O 不一致，导致 App Store 校验 90208。
# 以嵌入包中的 LC_BUILD_VERSION 为准，对齐后重签。
set -e
FW_DIR="${TARGET_BUILD_DIR}/${FRAMEWORKS_FOLDER_PATH}/WechatOpenSDK.framework"
FW="${FW_DIR}/Info.plist"
if [ ! -f "$FW" ]; then
  echo "note: WechatOpenSDK.framework Info.plist not found, skip"
  exit 0
fi

MIN_OS=$(xcrun vtool -show-build "$FW_DIR/WechatOpenSDK" | awk '$1 == "minos" {print $2}' | sort -u)
if ! printf '%s\n' "$MIN_OS" | awk 'NR != 1 || !/^[0-9]+(\.[0-9]+)+$/ {exit 1}'; then
  echo "error: cannot determine a unique WechatOpenSDK minimum OS version"
  exit 1
fi
CURRENT=$(/usr/libexec/PlistBuddy -c 'Print :MinimumOSVersion' "$FW" 2>/dev/null || echo "")
if [ "$CURRENT" != "$MIN_OS" ]; then
  if [ -n "$CURRENT" ]; then
    /usr/libexec/PlistBuddy -c "Set :MinimumOSVersion $MIN_OS" "$FW"
  else
    /usr/libexec/PlistBuddy -c "Add :MinimumOSVersion string $MIN_OS" "$FW"
  fi
  echo "note: patched WechatOpenSDK MinimumOSVersion ${CURRENT:-missing} → $MIN_OS"
else
  echo "note: WechatOpenSDK MinimumOSVersion already $MIN_OS"
fi

# 只要改过 plist（含历史构建残留），都必须用当前签名身份重签
if [ -z "${EXPANDED_CODE_SIGN_IDENTITY:-}" ] || [ "${EXPANDED_CODE_SIGN_IDENTITY}" = "-" ]; then
  echo "warning: EXPANDED_CODE_SIGN_IDENTITY empty; skip re-sign"
  exit 0
fi
/usr/bin/codesign --force --sign "${EXPANDED_CODE_SIGN_IDENTITY}" \
  --preserve-metadata=identifier,entitlements,flags \
  --generate-entitlement-der \
  "${FW_DIR}"
echo "note: re-signed WechatOpenSDK.framework with ${EXPANDED_CODE_SIGN_IDENTITY}"
