#!/bin/sh
# SPDX-License-Identifier: GPL-3.0-or-later
# Install (or reinstall) the GitHub crawler as a macOS launchd agent.
#
# The agent runs the daemon in the background, restarts it if it dies, and
# keeps it at low priority so it never competes with real work on the
# machine. The daemon itself paces every API call, so this is safe to leave
# running.
#
#   ./install/install.sh          install and start
#   ./install/install.sh --stop   stop and remove
set -eu

LABEL="com.building.crawler"
WATCHDOG_LABEL="com.building.crawler.watchdog"
MENU_LABEL="com.building.crawler.menu"
HERE=$(cd "$(dirname "$0")" && pwd)
TOOL_DIR=$(dirname "$HERE")
REPO_DIR=$(dirname "$(dirname "$TOOL_DIR")")

DATA_DIR="${CRAWLER_DATA_DIR:-$HOME/Library/Application Support/building-crawler}"
LOG_DIR="${CRAWLER_LOG_DIR:-$HOME/Library/Logs/building-crawler}"
PLIST="$HOME/Library/LaunchAgents/${LABEL}.plist"
WATCHDOG_PLIST="$HOME/Library/LaunchAgents/${WATCHDOG_LABEL}.plist"
MENU_PLIST="$HOME/Library/LaunchAgents/${MENU_LABEL}.plist"
MENU_APP="$HOME/Applications/GitHubCrawler.app"
MARKER_STOPPED="${DATA_DIR}/stopped-intentionally"
MARKER_DISABLED="${DATA_DIR}/alerts-disabled"
TOKEN_FILE="${DATA_DIR}/token"

# gh is commonly installed outside the default PATH.
PATH="${HOME}/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin:${PATH:-}"
export PATH

# Materialise the token at install time so the daemon does not depend on
# the gh CLI being present (or on an interactive session) later on.
materialise_token() {
    if [ -s "${TOKEN_FILE}" ]; then
        echo "token: keeping existing ${TOKEN_FILE}"
        return 0
    fi
    if command -v gh >/dev/null 2>&1; then
        if gh auth token > "${TOKEN_FILE}.tmp" 2>/dev/null && [ -s "${TOKEN_FILE}.tmp" ]; then
            chmod 600 "${TOKEN_FILE}.tmp"
            mv "${TOKEN_FILE}.tmp" "${TOKEN_FILE}"
            echo "token: written from gh auth token -> ${TOKEN_FILE} (mode 600)"
            return 0
        fi
        rm -f "${TOKEN_FILE}.tmp"
    fi
    echo "token: could not read from gh - write one to ${TOKEN_FILE} (mode 600)" >&2
    return 1
}


build_menu_app() {
    # The menu bar status app is a small native AppKit app built straight
    # with swiftc - no Xcode project, no package manager.
    if ! command -v swiftc >/dev/null 2>&1; then
        echo "swiftc not found - skipping the menu bar app" >&2
        return 1
    fi
    if bash "${TOOL_DIR}/menu/build.sh" >/dev/null 2>&1; then
        echo "built the menu bar app"
    else
        echo "the menu bar app failed to build - see tools/github-crawler/menu/README.md" >&2
        return 1
    fi
    mkdir -p "$HOME/Applications"
    rm -rf "$MENU_APP"
    cp -R "${TOOL_DIR}/menu/build/GitHubCrawler.app" "$MENU_APP"
    # Only one copy of the app may exist on disk. A second bundle is a second
    # LaunchServices identity, and a launch from it is how a second icon gets
    # into the menu bar.
    rm -rf "${TOOL_DIR}/menu/build/GitHubCrawler.app"
    echo "installed ${MENU_APP} (build copy removed)"
}

menu_pids() {
    pgrep -x GitHubCrawler 2>/dev/null || true
}

count_menu_procs() {
    menu_pids | wc -l | tr -d ' '
}

# Fails loudly unless exactly one process owns the menu bar.
verify_single_instance() {
    local count
    count=$(count_menu_procs)
    if [ "${count}" -eq 1 ]; then
        echo "menu app: exactly one instance (pid $(menu_pids | head -1))"
        return 0
    fi
    if [ "${count}" -eq 0 ]; then
        echo "menu app: not running" >&2
        return 1
    fi
    echo "menu app: ${count} instances running - expected exactly one" >&2
    menu_pids | while read -r pid; do echo "  pid ${pid}" >&2; done
    return 1
}

# Stops every instance and clears any icon a killed process left behind.
purge_menu_app() {
    local pids waited
    pids=$(menu_pids)
    if [ -n "${pids}" ]; then
        echo "${pids}" | while read -r pid; do kill -TERM "${pid}" 2>/dev/null || true; done
        waited=0
        while [ "$(count_menu_procs)" -gt 0 ] && [ "${waited}" -lt 50 ]; do
            sleep 0.2
            waited=$((waited + 1))
        done
        pids=$(menu_pids)
        if [ -n "${pids}" ]; then
            echo "${pids}" | while read -r pid; do kill -9 "${pid}" 2>/dev/null || true; done
            sleep 1
        fi
    fi
    # A process killed with SIGKILL cannot remove its own status item, and the
    # menu bar host keeps drawing it - an icon with no process behind it.
    # Restarting the host drops every orphan at once.
    killall MenuBarAgent 2>/dev/null || true
    killall SystemUIServer 2>/dev/null || true
    sleep 1
    echo "purged every menu app instance and any orphaned menu bar icon"
}

write_menu_plist() {
    mkdir -p "$HOME/Library/LaunchAgents"
    cat > "$MENU_PLIST" <<PLIST_EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>${MENU_LABEL}</string>

    <key>ProgramArguments</key>
    <array>
        <string>/usr/bin/open</string>
        <string>-g</string>
        <string>${MENU_APP}</string>
    </array>

    <key>EnvironmentVariables</key>
    <dict>
        <key>PATH</key>
        <string>${HOME}/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
    </dict>

    <key>RunAtLoad</key>
    <true/>
    <key>ProcessType</key>
    <string>Background</string>
</dict>
</plist>
PLIST_EOF
    chmod 600 "$MENU_PLIST"
    echo "wrote ${MENU_PLIST}"
}

start_menu_app() {
    bootstrap_with_retry "${MENU_LABEL}" "$MENU_PLIST" "${MENU_LABEL}"
}

stop_agent() {
    if launchctl bootout "gui/$(id -u)/${LABEL}" 2>/dev/null; then
        echo "stopped ${LABEL}"
    else
        echo "${LABEL} was not running"
    fi
    if launchctl bootout "gui/$(id -u)/${WATCHDOG_LABEL}" 2>/dev/null; then
        echo "stopped ${WATCHDOG_LABEL}"
    else
        echo "${WATCHDOG_LABEL} was not running"
    fi
    if launchctl bootout "gui/$(id -u)/${MENU_LABEL}" 2>/dev/null; then
        echo "stopped ${MENU_LABEL}"
    else
        echo "${MENU_LABEL} was not running"
    fi
}

write_plist() {
    mkdir -p "$HOME/Library/LaunchAgents" "$LOG_DIR" "$DATA_DIR"
    cat > "$PLIST" <<PLIST_EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>${LABEL}</string>

    <key>ProgramArguments</key>
    <array>
        <string>/bin/sh</string>
        <string>${TOOL_DIR}/install/run.sh</string>
        <string>run</string>
    </array>

    <key>EnvironmentVariables</key>
    <dict>
        <key>PATH</key>
        <string>${HOME}/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
        <key>CRAWLER_DATA_DIR</key>
        <string>${DATA_DIR}</string>
        <key>PYTHONUNBUFFERED</key>
        <string>1</string>
    </dict>

    <key>RunAtLoad</key>
    <true/>

    <!-- Restart only after an unclean exit; a clean SIGTERM stop stays stopped. -->
    <key>KeepAlive</key>
    <dict>
        <key>SuccessfulExit</key>
        <false/>
    </dict>
    <key>ThrottleInterval</key>
    <integer>30</integer>

    <!-- Run at low priority: this is a background indexer, not real work. -->
    <key>ProcessType</key>
    <string>Background</string>
    <key>Nice</key>
    <integer>5</integer>
    <key>LowPriorityIO</key>
    <true/>

    <key>StandardOutPath</key>
    <string>${LOG_DIR}/crawler.out.log</string>
    <key>StandardErrorPath</key>
    <string>${LOG_DIR}/crawler.err.log</string>
</dict>
</plist>
PLIST_EOF
    chmod 600 "$PLIST"
    echo "wrote ${PLIST}"
}

write_watchdog_plist() {
    mkdir -p "$HOME/Library/LaunchAgents" "$LOG_DIR" "$DATA_DIR"
    cat > "$WATCHDOG_PLIST" <<PLIST_EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
    <key>Label</key>
    <string>${WATCHDOG_LABEL}</string>

    <key>ProgramArguments</key>
    <array>
        <string>/bin/sh</string>
        <string>${TOOL_DIR}/install/watchdog.sh</string>
    </array>

    <key>EnvironmentVariables</key>
    <dict>
        <key>PATH</key>
        <string>${HOME}/.local/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string>
        <key>CRAWLER_DATA_DIR</key>
        <string>${DATA_DIR}</string>
        <key>PYTHONUNBUFFERED</key>
        <string>1</string>
    </dict>

    <!-- Check every five minutes. -->
    <key>StartInterval</key>
    <integer>300</integer>
    <key>RunAtLoad</key>
    <true/>

    <key>ProcessType</key>
    <string>Background</string>
    <key>LowPriorityIO</key>
    <true/>

    <key>StandardOutPath</key>
    <string>${LOG_DIR}/watchdog.log</string>
    <key>StandardErrorPath</key>
    <string>${LOG_DIR}/watchdog.err.log</string>
</dict>
</plist>
PLIST_EOF
    chmod 600 "$WATCHDOG_PLIST"
    echo "wrote ${WATCHDOG_PLIST}"
}

start_watchdog() {
    bootstrap_with_retry "${WATCHDOG_LABEL}" "$WATCHDOG_PLIST" "${WATCHDOG_LABEL}"
}

# bootout leaves the job tearing down for a moment, and bootstrapping in
# that window fails with an I/O error. Retry until the old job is really
# gone.
bootstrap_with_retry() {
    local target="$1" plist="$2" label="$3"
    launchctl bootout "gui/$(id -u)/${target}" 2>/dev/null || true
    local attempt=0
    while [ "${attempt}" -lt 10 ]; do
        if launchctl bootstrap "gui/$(id -u)" "${plist}" 2>/dev/null; then
            echo "started ${label}"
            return 0
        fi
        attempt=$((attempt + 1))
        sleep 2
    done
    echo "failed to start ${label}; try: launchctl bootstrap gui/$(id -u) ${plist}" >&2
    return 1
}

start_agent() {
    bootstrap_with_retry "${LABEL}" "$PLIST" "${LABEL}"
}

case "${1:-install}" in
    --stop|stop)
        stop_agent
        purge_menu_app
        rm -f "$PLIST" "$WATCHDOG_PLIST" "$MENU_PLIST"
        # Tell the watchdog this was deliberate, so it does not raise an
        # incident for a service the operator asked to stop.
        mkdir -p "$DATA_DIR"
        touch "$MARKER_STOPPED"
        echo "removed ${PLIST} and ${WATCHDOG_PLIST}"
        ;;
    install|restart)
        write_plist
        write_watchdog_plist
        materialise_token || true
        rm -f "$MARKER_STOPPED"
        start_agent
        start_watchdog
        if build_menu_app; then
            write_menu_plist
            purge_menu_app
            start_menu_app
            sleep 3
            if ! verify_single_instance; then
                echo "retrying from a clean slate" >&2
                purge_menu_app
                start_menu_app
                sleep 3
                verify_single_instance
            fi
        fi
        echo
        echo "data:  ${DATA_DIR}"
        echo "logs:  ${LOG_DIR}"
        echo "alerts: ${LOG_DIR}/alerts.log (+ a macOS notification)"
        echo "mute:  touch '${MARKER_DISABLED}'"
        echo "check: launchctl print gui/$(id -u)/${LABEL} | head -20"
        ;;
    --mute)
        mkdir -p "$DATA_DIR"
        touch "$MARKER_DISABLED"
        echo "alerts muted (remove ${MARKER_DISABLED} to unmute)"
        ;;
    --unmute)
        rm -f "$MARKER_DISABLED"
        echo "alerts enabled"
        ;;
    --verify)
        verify_single_instance
        echo "app bundles on disk:"
        find "$HOME/Applications" "${TOOL_DIR}/menu" -maxdepth 3 -name "GitHubCrawler.app" 2>/dev/null | sed 's/^/  /'
        ;;
    --purge)
        purge_menu_app
        ;;
    *)
        echo "usage: $0 [install|--stop|--verify|--purge|--mute|--unmute]" >&2
        exit 2
        ;;
esac
