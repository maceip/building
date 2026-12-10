#!/usr/bin/env bash
#
# Builds the GitHub Crawler menu bar app.
#
# The result is a plain AppKit agent bundle:
#
#   menu/build/GitHubCrawler.app/Contents/MacOS/GitHubCrawler
#   menu/build/GitHubCrawler.app/Contents/Info.plist
#   menu/build/GitHubCrawler.app/Contents/Resources/config.json
#
# There is no Xcode project and no Swift Package Manager here on purpose:
# the app is one file of AppKit, and a direct `swiftc` invocation keeps the
# build reproducible and free of third-party dependencies.
#
# Overrides (all optional):
#
#   TOOL_DIR=<path>   directory holding the crawler daemon   (default: this tool dir)
#   DATA_DIR=<path>   directory holding state.json + index.db (default: $HOME/Library/Application Support/building-crawler)
#   LOG_DIR=<path>    directory holding the crawler logs      (default: $HOME/Library/Logs/building-crawler)
#   LABEL=<label>     launchd label of the crawler job        (default: com.building.crawler)
#   UID=<number>      uid used in the launchd domain          (default: the current user's uid)
#
# Usage:
#
#   bash tools/github-crawler/menu/build.sh
#
set -euo pipefail

# Resolve this script's own directory so the build works from any cwd.
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
TOOL_DIR="${TOOL_DIR:-$(cd "${SCRIPT_DIR}/.." && pwd)}"
DATA_DIR="${DATA_DIR:-${HOME}/Library/Application Support/building-crawler}"
LOG_DIR="${LOG_DIR:-${HOME}/Library/Logs/building-crawler}"
LABEL="${LABEL:-com.building.crawler}"

# UID is a readonly shell variable in bash, so the override has to be read
# from the raw environment. `printenv UID` is empty when the variable was
# not exported, which is exactly the "not overridden" case.
ENV_UID="$(printenv UID 2>/dev/null || true)"
if [ -n "${ENV_UID}" ]; then
    CRAWLER_UID="${ENV_UID}"
else
    CRAWLER_UID="$(id -u)"
fi

APP_DIR="${SCRIPT_DIR}/build"
APP_BUNDLE="${APP_DIR}/GitHubCrawler.app"
MACOS_DIR="${APP_BUNDLE}/Contents/MacOS"
RESOURCES_DIR="${APP_BUNDLE}/Contents/Resources"
SOURCE="${SCRIPT_DIR}/Sources/StatusItemApp.swift"
INFO_PLIST_SRC="${SCRIPT_DIR}/Resources/Info.plist"
CONFIG_OUT="${RESOURCES_DIR}/config.json"

echo "==> tool dir : ${TOOL_DIR}"
echo "==> data dir : ${DATA_DIR}"
echo "==> log dir  : ${LOG_DIR}"
echo "==> label    : ${LABEL}"
echo "==> uid      : ${CRAWLER_UID}"

# --- locate the compiler ------------------------------------------------
# Prefer the Xcode toolchain through `xcrun`, because invoking the raw
# toolchain binary does not pick up the SDK and the compiler then fails with
# "unable to load standard library". Fall back to whatever `swiftc` is on
# PATH, passing the SDK explicitly so that fallback works too.
if xcrun --find swiftc >/dev/null 2>&1; then
    SWIFTC=(xcrun swiftc)
    echo "==> swiftc   : $(xcrun --find swiftc)"
elif command -v swiftc >/dev/null 2>&1; then
    SWIFTC=(swiftc)
    echo "==> swiftc   : $(command -v swiftc)"
else
    echo "error: no swiftc found (install Xcode or the Swift toolchain)" >&2
    exit 1
fi

# Deploy against the oldest macOS the app claims to support, so the binary
# does not require the newest OS to be present.
SDK_PATH="$(xcrun --show-sdk-path 2>/dev/null || true)"
if [ -n "${SDK_PATH}" ]; then
    SDK_ARGS=(-sdk "${SDK_PATH}")
else
    SDK_ARGS=()
fi

case "$(uname -m)" in
    arm64) ARCH_TARGET="arm64-apple-macosx11.0" ;;
    *)     ARCH_TARGET="x86_64-apple-macosx11.0" ;;
esac

# --- assemble the bundle ------------------------------------------------
mkdir -p "${MACOS_DIR}" "${RESOURCES_DIR}"

# `-parse-as-library` pairs with the explicit `@main` entry point in the
# source; without it the compiler expects a top-level `main.swift`.
"${SWIFTC[@]}" \
    -O \
    -parse-as-library \
    -target "${ARCH_TARGET}" \
    "${SDK_ARGS[@]}" \
    -framework AppKit \
    -framework Foundation \
    -o "${MACOS_DIR}/GitHubCrawler" \
    "${SOURCE}"

cp "${INFO_PLIST_SRC}" "${APP_BUNDLE}/Contents/Info.plist"

# Escape a value for use inside a JSON string literal.
json_escape() {
    printf '%s' "$1" | sed -e 's/\\/\\\\/g' -e 's/"/\\"/g'
}

cat > "${CONFIG_OUT}" <<EOF
{
  "tool_dir": "$(json_escape "${TOOL_DIR}")",
  "data_dir": "$(json_escape "${DATA_DIR}")",
  "log_dir": "$(json_escape "${LOG_DIR}")",
  "label": "$(json_escape "${LABEL}")",
  "uid": "$(json_escape "${CRAWLER_UID}")"
}
EOF

# --- best-effort ad-hoc signature ---------------------------------------
# Not required to run, but it keeps the bundle from tripping Gatekeeper
# when it is launched from a build directory.
if command -v codesign >/dev/null 2>&1; then
    codesign --force --sign - --timestamp=none "${APP_BUNDLE}" >/dev/null 2>&1 \
        && echo "==> signed   : ad-hoc" \
        || echo "==> signed   : skipped (codesign failed, continuing)"
fi

# --- report -------------------------------------------------------------
echo
echo "built ${APP_BUNDLE}"
ls -la "${APP_BUNDLE}/Contents/MacOS" "${APP_BUNDLE}/Contents/Resources"
echo
echo "config.json:"
cat "${CONFIG_OUT}"
