import AppKit
import Darwin
import Foundation

// GitHub Crawler menu bar app.
//
// A tiny, non-activating AppKit agent that shows whether the background
// crawler daemon is running. It is deliberately dumb: it reads exactly one
// file (`<data_dir>/state.json`) that the daemon writes, and it never opens
// the SQLite index.
//
// Design rules that matter here:
//   * It is a status-bar agent, not a document app. LSUIElement is true and
//     the activation policy is .accessory, so it has no Dock tile and never
//     steals focus.
//   * It must never crash. Every external input (file, JSON, process) is
//     treated as untrusted: a missing or corrupt state file degrades to
//     "not running", it does not raise.
//   * Paths are always passed to Process as separate arguments. The data
//     directory contains a space ("Application Support"), so a shell string
//     would break.

// MARK: - Configuration

/// Values baked into the bundle by `build.sh` as `Contents/Resources/config.json`.
struct AppConfig {
    var toolDir: String
    var dataDir: String
    var logDir: String
    var label: String
    var uid: String

    /// Used when the bundle is missing or damaged, so the app still starts
    /// and still points at the standard crawler locations.
    static var fallback: AppConfig {
        let home = NSHomeDirectory()
        return AppConfig(
            toolDir: "",
            dataDir: (home as NSString).appendingPathComponent("Library/Application Support/building-crawler"),
            logDir: (home as NSString).appendingPathComponent("Library/Logs/building-crawler"),
            label: "com.building.crawler",
            uid: String(getuid())
        )
    }

    static func load() -> AppConfig {
        guard let url = BundleResources.url(named: "config", ext: "json"),
              let data = try? Data(contentsOf: url),
              let object = try? JSONSerialization.jsonObject(with: data),
              let dict = object as? [String: Any]
        else { return .fallback }

        func text(_ key: String, _ fallback: String) -> String {
            if let value = dict[key] as? String, !value.isEmpty { return value }
            return fallback
        }

        let base = AppConfig.fallback
        return AppConfig(
            toolDir: text("tool_dir", base.toolDir),
            dataDir: text("data_dir", base.dataDir),
            logDir: text("log_dir", base.logDir),
            label: text("label", base.label),
            uid: text("uid", base.uid)
        )
    }

    /// The launchd domain the crawler job lives in, e.g. `gui/501/com.building.crawler`.
    var launchdTarget: String { "gui/\(uid)/\(label)" }
}

/// Locates files inside the app bundle, with a fallback for the case where
/// the executable is started directly from `Contents/MacOS` and Foundation
/// therefore does not resolve `Bundle.main` to the enclosing `.app`.
enum BundleResources {
    static func url(named name: String, ext: String) -> URL? {
        let fileName = "\(name).\(ext)"

        if let url = Bundle.main.url(forResource: name, withExtension: ext) {
            return url
        }

        let bundleCandidate = Bundle.main.bundleURL
            .appendingPathComponent("Contents/Resources/\(fileName)")
        if FileManager.default.fileExists(atPath: bundleCandidate.path) {
            return bundleCandidate
        }

        // Contents/MacOS/<exe> -> ../Resources/<file>
        if let exe = Bundle.main.executableURL {
            let candidate = exe.deletingLastPathComponent()
                .deletingLastPathComponent()
                .appendingPathComponent("Resources/\(fileName)")
            if FileManager.default.fileExists(atPath: candidate.path) {
                return candidate
            }
        }
        return nil
    }
}

// MARK: - The state file

/// The daemon's heartbeat, as written to `<data_dir>/state.json`.
///
/// Every field is optional and defaulted: the daemon evolves its heartbeat
/// independently, and a missing key must never break the menu.
struct CrawlerState {
    var status: String = ""
    var pid: Int = 0
    var startedAt: String = ""
    var updatedAt: String = ""
    /// Seconds on the sleep-exclusive monotonic clock. Optional: it is only
    /// present when the daemon has been writing it, and the app must cope
    /// with its absence.
    var updatedMonotonic: Double?
    var lastCycleStartedAt: String = ""
    var lastCycleFinishedAt: String = ""
    var cycles: Int = 0
    var consecutiveErrors: Int = 0
    var lastError: String?
    var apiCalls: Int = 0
    var repos: Int = 0
    var developers: Int = 0
    var edges: Int = 0

    init(_ dict: [String: Any]) {
        func text(_ key: String) -> String {
            if let value = dict[key] as? String { return value }
            return ""
        }
        func number(_ key: String) -> Int {
            if let value = dict[key] as? NSNumber { return value.intValue }
            if let value = dict[key] as? String, let parsed = Int(value) { return parsed }
            return 0
        }
        func double(_ key: String) -> Double? {
            if let value = dict[key] as? NSNumber { return value.doubleValue }
            if let value = dict[key] as? String, let parsed = Double(value) { return parsed }
            return nil
        }

        status = text("status")
        pid = number("pid")
        startedAt = text("started_at")
        updatedAt = text("updated_at")
        updatedMonotonic = double("updated_monotonic")
        lastCycleStartedAt = text("last_cycle_started_at")
        lastCycleFinishedAt = text("last_cycle_finished_at")
        cycles = number("cycles")
        consecutiveErrors = number("consecutive_errors")
        lastError = dict["last_error"] as? String
        apiCalls = number("api_calls")
        repos = number("repos")
        developers = number("developers")
        edges = number("edges")
    }
}

/// How the daemon looks to the user, collapsed to the states the icon
/// distinguishes.
enum Health {
    /// Running, no errors.
    case healthy
    /// Running, but cycles are failing.
    case degraded
    /// The daemon itself reported an error.
    case failing
    /// The daemon is stopped on purpose.
    case stopped
    /// No usable heartbeat: missing file, corrupt file, or a stale heartbeat.
    case notRunning

    var color: NSColor {
        switch self {
        case .healthy: return NSColor(srgbRed: 0.16, green: 0.72, blue: 0.34, alpha: 1.0)
        case .degraded: return NSColor(srgbRed: 0.95, green: 0.55, blue: 0.13, alpha: 1.0)
        case .failing: return NSColor(srgbRed: 0.88, green: 0.24, blue: 0.22, alpha: 1.0)
        case .stopped, .notRunning: return NSColor(srgbRed: 0.52, green: 0.52, blue: 0.55, alpha: 1.0)
        }
    }

    /// True when the daemon is alive, whether or not its cycles are failing.
    var isRunning: Bool {
        switch self {
        case .healthy, .degraded, .failing: return true
        case .stopped, .notRunning: return false
        }
    }

    /// The word shown on the "Status:" line.
    var statusText: String {
        switch self {
        case .healthy, .degraded: return "running"
        case .failing: return "error"
        case .stopped: return "stopped"
        case .notRunning: return "not running"
        }
    }
}

// MARK: - Formatting helpers

enum Format {
    /// Grouping separators, e.g. 146929 -> "146,929".
    static let number: NumberFormatter = {
        let formatter = NumberFormatter()
        formatter.numberStyle = .decimal
        formatter.locale = Locale(identifier: "en_US")
        formatter.usesGroupingSeparator = true
        return formatter
    }()

    static let iso: ISO8601DateFormatter = {
        let formatter = ISO8601DateFormatter()
        formatter.formatOptions = [.withInternetDateTime]
        return formatter
    }()

    /// Fallback for the daemon's `%Y-%m-%dT%H:%M:%SZ` stamps.
    static let plainISO: DateFormatter = {
        let formatter = DateFormatter()
        formatter.locale = Locale(identifier: "en_US_POSIX")
        formatter.timeZone = TimeZone(secondsFromGMT: 0)
        formatter.dateFormat = "yyyy-MM-dd'T'HH:mm:ss'Z'"
        return formatter
    }()

    static let clock: DateFormatter = {
        let formatter = DateFormatter()
        formatter.locale = Locale(identifier: "en_US_POSIX")
        formatter.timeZone = TimeZone.current
        formatter.dateFormat = "HH:mm:ss"
        return formatter
    }()

    static func grouped(_ value: Int) -> String {
        number.string(from: NSNumber(value: value)) ?? String(value)
    }

    /// "2026-12-08T19:12:33Z" -> "19:12:33" in the local time zone.
    static func localTime(_ isoStamp: String) -> String? {
        guard !isoStamp.isEmpty else { return nil }
        guard let date = iso.date(from: isoStamp) ?? plainISO.date(from: isoStamp) else { return nil }
        return clock.string(from: date)
    }

    /// Keeps a long error message from blowing out the menu width.
    static func truncated(_ text: String, limit: Int) -> String {
        let collapsed = text.replacingOccurrences(of: "\n", with: " ")
        if collapsed.count <= limit { return collapsed }
        return String(collapsed.prefix(limit)) + "…"
    }
}

// MARK: - Single instance guard

/// Keeps exactly one instance of the status app alive.
///
/// A PID file is not enough. Two launches can both read "no live owner" and
/// both write, so both win; and a process killed with SIGKILL leaves a lock
/// that only a liveness check can clear. A kernel lock has neither problem:
///
/// * `flock` is atomic - exactly one process can hold it, however the two
///   were launched and however close together;
/// * the kernel drops it when the process dies, however it dies, so there
///   is no stale lock to detect and no takeover path to get wrong;
/// * it works for every launch path, including a straight `Contents/MacOS`
///   launch that LaunchServices never registers.
///
/// The descriptor is deliberately kept open for the life of the process:
/// closing it would release the lock. The file itself is never unlinked,
/// because unlinking a locked file lets a second instance lock a different
/// inode and run alongside this one.
enum SingleInstanceGuard {

    /// The descriptor holding the lock, or -1 when this process holds none.
    private static var lockFD: Int32 = -1

    /// How long a fresh launch waits for a previous instance to finish
    /// shutting down before giving up. A restart launches the new process
    /// while the old one is still tearing down; without this wait the menu
    /// bar would be left empty by a restart.
    private static let takeoverWait = 30  // x 100 ms

    static func lockPath(config: AppConfig) -> URL {
        URL(fileURLWithPath: config.dataDir, isDirectory: true)
            .appendingPathComponent("menu.lock")
    }

    /// Returns true when this process may take the menu bar.
    static func acquire(config: AppConfig) -> Bool {
        let path = lockPath(config: config)
        try? FileManager.default.createDirectory(
            at: URL(fileURLWithPath: config.dataDir, isDirectory: true),
            withIntermediateDirectories: true
        )

        let fd = open(path.path, O_CREAT | O_RDWR, 0o600)
        guard fd >= 0 else {
            // Refuse rather than run unlocked: a second icon is worse than
            // no icon, and the operator can see why in the log.
            NSLog("GitHubCrawler: cannot open the instance lock (errno \(errno)) - exiting")
            return false
        }

        for _ in 0..<takeoverWait {
            if flock(fd, LOCK_EX | LOCK_NB) == 0 {
                lockFD = fd
                writeOwner(fd: fd)
                return true
            }
            guard errno == EWOULDBLOCK else {
                NSLog("GitHubCrawler: cannot lock the instance lock (errno \(errno)) - exiting")
                close(fd)
                return false
            }
            usleep(100_000)
        }

        NSLog("GitHubCrawler: another instance already owns the menu bar - exiting")
        close(fd)
        return false
    }

    /// Releases the lock, if this process owns it.
    static func release(config: AppConfig) {
        guard lockFD >= 0 else { return }
        flock(lockFD, LOCK_UN)
        close(lockFD)
        lockFD = -1
    }

    /// Records the owning PID inside the locked file, for diagnostics only.
    /// The lock is the kernel's; this text decides nothing.
    private static func writeOwner(fd: Int32) {
        let text = "\(ProcessInfo.processInfo.processIdentifier)\n"
        ftruncate(fd, 0)
        lseek(fd, 0, SEEK_SET)
        text.withCString { pointer in
            _ = write(fd, pointer, strlen(pointer))
        }
    }
}

// MARK: - App delegate

final class AppDelegate: NSObject, NSApplicationDelegate {
    /// A heartbeat older than this many *awake* seconds means the daemon is
    /// wedged rather than working. Same threshold the daemon's own watchdog
    /// uses (90 minutes), so the menu and the watchdog agree.
    private static let staleAfterSeconds: Double = 5400

    private let config = AppConfig.load()
    private var statusItem: NSStatusItem?
    private var refreshTimer: Timer?
    private var signalSources: [DispatchSourceSignal] = []

    /// The last failure of a menu action, surfaced in the menu itself.
    private var lastActionError: String?

    // Menu items are updated in place rather than rebuilt, so the menu does
    // not flicker or lose its open state on every refresh.
    private var statusItemLine: NSMenuItem?
    private var reposLine: NSMenuItem?
    private var developersLine: NSMenuItem?
    private var edgesLine: NSMenuItem?
    private var cyclesLine: NSMenuItem?
    private var lastCycleLine: NSMenuItem?
    private var lastErrorLine: NSMenuItem?
    private var actionErrorLine: NSMenuItem?
    private var startItem: NSMenuItem?
    private var stopItem: NSMenuItem?

    // MARK: Lifecycle

    func applicationDidFinishLaunching(_ notification: Notification) {
        // Never take over the foreground: this is a status-bar agent.
        NSApp.setActivationPolicy(.accessory)

        // Exactly one instance may own the menu bar. A second one would add
        // a second icon, and the user would have no way to tell which is the
        // real one.
        if !SingleInstanceGuard.acquire(config: config) {
            NSLog("GitHubCrawler: another instance already owns the menu bar - exiting")
            NSApp.terminate(nil)
            return
        }

        installStatusItem()
        installSignalHandlers()
        startTimer()
        refresh()
    }

    func applicationWillTerminate(_ notification: Notification) {
        refreshTimer?.invalidate()
        refreshTimer = nil
        // Take the icon down explicitly. A status item that outlives its
        // process is drawn by the menu bar host with nothing behind it, and
        // the operator sees two icons and no way to tell which is real.
        if let item = statusItem {
            NSStatusBar.system.removeStatusItem(item)
            statusItem = nil
        }
        SingleInstanceGuard.release(config: config)
    }

    /// Launchd stops agents with SIGTERM; exit quietly instead of being killed.
    private func installSignalHandlers() {
        for number in [SIGTERM, SIGINT] {
            // Ignore the default disposition *before* creating the source:
            // the dispatch source only takes over a signal that is already
            // ignored, otherwise the default action kills the process first.
            signal(number, SIG_IGN)
            let source = DispatchSource.makeSignalSource(signal: number, queue: .main)
            source.setEventHandler { NSApp.terminate(nil) }
            source.resume()
            signalSources.append(source)
        }
    }

    private func startTimer() {
        let timer = Timer(timeInterval: 10.0, repeats: true) { [weak self] _ in
            self?.refresh()
        }
        // .common so the refresh keeps running while a menu is open.
        RunLoop.main.add(timer, forMode: .common)
        refreshTimer = timer
    }

    // MARK: Status item

    private func installStatusItem() {
        let item = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
        item.button?.image = makeBadge(color: Health.notRunning.color)
        item.button?.image?.isTemplate = false
        // The title stays empty: the badge alone carries the state, and an
        // empty title guarantees nothing stale is left behind when the
        // daemon stops.
        item.button?.title = ""
        item.menu = buildMenu()
        statusItem = item
    }

    /// Draws the status badge programmatically: a filled disc inside a thin
    /// ring, which reads as a deliberate badge rather than a stray dot.
    private func makeBadge(color: NSColor) -> NSImage {
        let side: CGFloat = 18
        let scale: CGFloat = 2  // draw at 2x so the badge is crisp on Retina

        guard let rep = NSBitmapImageRep(
            bitmapDataPlanes: nil,
            pixelsWide: Int(side * scale),
            pixelsHigh: Int(side * scale),
            bitsPerSample: 8,
            samplesPerPixel: 4,
            hasAlpha: true,
            isPlanar: false,
            colorSpaceName: .deviceRGB,
            bytesPerRow: 0,
            bitsPerPixel: 0
        ) else {
            return NSImage(size: NSSize(width: side, height: side))
        }
        rep.size = NSSize(width: side, height: side)

        NSGraphicsContext.saveGraphicsState()
        defer { NSGraphicsContext.restoreGraphicsState() }
        if let context = NSGraphicsContext(bitmapImageRep: rep) {
            NSGraphicsContext.current = context
            context.cgContext.scaleBy(x: scale, y: scale)

            // The subtle ring: a deeper shade of the state colour, drawn
            // well inside the canvas so the stroke never clips at the edge.
            let ring = NSBezierPath(ovalIn: NSRect(x: 1.4, y: 1.4, width: side - 2.8, height: side - 2.8))
            ring.lineWidth = 1.4
            ringColor(for: color).setStroke()
            ring.stroke()

            // The disc itself, with a clean gap between it and the ring.
            let disc = NSBezierPath(ovalIn: NSRect(x: 3.6, y: 3.6, width: side - 7.2, height: side - 7.2))
            color.setFill()
            disc.fill()
        }

        let image = NSImage(size: rep.size)
        image.addRepresentation(rep)
        // A template image would be re-tinted by the system and lose its colour.
        image.isTemplate = false
        return image
    }

    private func ringColor(for color: NSColor) -> NSColor {
        let rgb = color.usingColorSpace(.sRGB) ?? color
        // A deeper shade of the same hue reads as a deliberate ring; a plain
        // black outline would look like a default-drawn dot.
        return NSColor(
            srgbRed: rgb.redComponent * 0.62,
            green: rgb.greenComponent * 0.62,
            blue: rgb.blueComponent * 0.62,
            alpha: 1.0
        )
    }

    // MARK: Menu

    private func buildMenu() -> NSMenu {
        let menu = NSMenu()
        // The menu manages its own enablement, so Start/Stop can be greyed
        // out based on the daemon state instead of AppKit's auto-validation.
        menu.autoenablesItems = false

        let title = NSMenuItem(title: "GitHub Crawler", action: nil, keyEquivalent: "")
        title.isEnabled = false
        title.attributedTitle = NSAttributedString(
            string: "GitHub Crawler",
            attributes: [
                .font: NSFont.systemFont(ofSize: NSFont.systemFontSize, weight: .semibold),
                .foregroundColor: NSColor.labelColor,
            ]
        )
        menu.addItem(title)

        statusItemLine = disabledItem(in: menu, "Status: not running")
        reposLine = disabledItem(in: menu, "Repositories: —")
        developersLine = disabledItem(in: menu, "Developers: —")
        edgesLine = disabledItem(in: menu, "Graph edges: —")
        cyclesLine = disabledItem(in: menu, "Cycles: —")
        lastCycleLine = disabledItem(in: menu, "Last cycle: never")

        let lastError = disabledItem(in: menu, "")
        lastError.isHidden = true
        lastErrorLine = lastError

        // Shown only when a menu action fails; hidden otherwise so the menu
        // keeps the documented order.
        let actionError = disabledItem(in: menu, "")
        actionError.isHidden = true
        actionErrorLine = actionError

        menu.addItem(.separator())

        let start = NSMenuItem(title: "Start crawling", action: #selector(startCrawling), keyEquivalent: "")
        start.target = self
        menu.addItem(start)
        startItem = start

        let stop = NSMenuItem(title: "Stop crawling", action: #selector(stopCrawling), keyEquivalent: "")
        stop.target = self
        menu.addItem(stop)
        stopItem = stop

        let cycle = NSMenuItem(title: "Run one cycle now", action: #selector(runOneCycle), keyEquivalent: "")
        cycle.target = self
        menu.addItem(cycle)

        menu.addItem(.separator())

        let logs = NSMenuItem(title: "Open log folder", action: #selector(openLogFolder), keyEquivalent: "")
        logs.target = self
        menu.addItem(logs)

        let index = NSMenuItem(title: "Open index folder", action: #selector(openIndexFolder), keyEquivalent: "")
        index.target = self
        menu.addItem(index)

        menu.addItem(.separator())

        let quit = NSMenuItem(title: "Quit GitHub Crawler", action: #selector(quitApp), keyEquivalent: "q")
        quit.target = self
        menu.addItem(quit)

        return menu
    }

    private func disabledItem(in menu: NSMenu, _ title: String) -> NSMenuItem {
        let item = NSMenuItem(title: title, action: nil, keyEquivalent: "")
        item.isEnabled = false
        menu.addItem(item)
        return item
    }

    // MARK: Reading the state

    /// Reads and interprets the heartbeat. Any failure at all - missing
    /// file, unreadable file, corrupt JSON - yields "not running".
    private func readState() -> (health: Health, state: CrawlerState?) {
        let path = (config.dataDir as NSString).appendingPathComponent("state.json")
        guard let data = try? Data(contentsOf: URL(fileURLWithPath: path)),
              let object = try? JSONSerialization.jsonObject(with: data, options: [.fragmentsAllowed]),
              let dict = object as? [String: Any]
        else {
            return (.notRunning, nil)
        }

        let state = CrawlerState(dict)

        switch state.status {
        case "running":
            return (isStale(state) ? .notRunning : (state.consecutiveErrors > 0 ? .degraded : .healthy), state)
        case "error":
            return (.failing, state)
        case "stopped":
            return (.stopped, state)
        case "starting":
            // Alive but no cycle has completed yet: treat it as running.
            return (isStale(state) ? .notRunning : (state.consecutiveErrors > 0 ? .degraded : .healthy), state)
        default:
            return (.notRunning, state)
        }
    }

    /// A heartbeat that has not moved for a long time means the daemon is
    /// wedged rather than working. The age is measured on the
    /// sleep-exclusive monotonic clock when the daemon provides one, so a
    /// closed laptop does not look like a stall. Without that field no
    /// staleness check is possible, and we prefer showing the daemon's own
    /// status over guessing.
    private func isStale(_ state: CrawlerState) -> Bool {
        guard let stamp = state.updatedMonotonic, stamp > 0 else { return false }
        let awakeAge = uptimeRawNow() - stamp
        // Ignore implausible deltas (a different clock origin, or a value
        // from the future) rather than declaring a false stall.
        guard awakeAge >= 0, awakeAge < 60 * 60 * 24 * 365 else { return false }

        // Cross-check against the wall clock. The awake age can never exceed
        // the wall-clock age, because the wall clock keeps running while the
        // machine sleeps and the awake clock does not. If it does exceed it,
        // the two clocks have different origins and the comparison cannot be
        // trusted - so do not report a stall we cannot prove.
        if let wallAge = wallClockAge(state.updatedAt), awakeAge > wallAge + 60 {
            return false
        }

        return awakeAge > Self.staleAfterSeconds
    }

    /// Seconds on the host's sleep-exclusive monotonic clock.
    ///
    /// The daemon stamps the heartbeat with `time.monotonic()`, which on
    /// macOS reads `CLOCK_UPTIME_RAW` - the clock that stops while the
    /// machine sleeps. `CLOCK_MONOTONIC` is a *different* origin on macOS
    /// (it keeps counting across sleep), so mixing the two makes a fresh
    /// heartbeat look many hours stale.
    private func uptimeRawNow() -> Double {
        var ts = timespec()
        guard clock_gettime(CLOCK_UPTIME_RAW, &ts) == 0 else { return 0 }
        return Double(ts.tv_sec) + Double(ts.tv_nsec) / 1_000_000_000
    }

    /// Seconds since the daemon's last wall-clock stamp, if it has one.
    private func wallClockAge(_ isoStamp: String) -> Double? {
        guard !isoStamp.isEmpty else { return nil }
        guard let date = Format.iso.date(from: isoStamp) ?? Format.plainISO.date(from: isoStamp) else {
            return nil
        }
        return Date().timeIntervalSince(date)
    }

    // MARK: Refresh

    private func refresh() {
        let (health, state) = readState()

        if let button = statusItem?.button {
            button.image = makeBadge(color: health.color)
            // A template image would be re-tinted by the system and lose its
            // colour, so the badge must opt out explicitly.
            button.image?.isTemplate = false
            button.title = ""
        }

        statusItemLine?.title = "Status: \(health.statusText)"

        if let state {
            reposLine?.title = "Repositories: \(Format.grouped(state.repos))"
            developersLine?.title = "Developers: \(Format.grouped(state.developers))"
            edgesLine?.title = "Graph edges: \(Format.grouped(state.edges))"
            cyclesLine?.title = "Cycles: \(Format.grouped(state.cycles))"

            let last = Format.localTime(state.lastCycleFinishedAt)
            lastCycleLine?.title = last.map { "Last cycle: \($0)" } ?? "Last cycle: never"

            if let error = state.lastError, !error.isEmpty {
                lastErrorLine?.title = "Last error: \(Format.truncated(error, limit: 60))"
                lastErrorLine?.isHidden = false
            } else {
                lastErrorLine?.isHidden = true
            }
        } else {
            // No heartbeat: the counts are unknown, and saying "0" would be
            // a lie about an index that may well hold data.
            reposLine?.title = "Repositories: —"
            developersLine?.title = "Developers: —"
            edgesLine?.title = "Graph edges: —"
            cyclesLine?.title = "Cycles: —"
            lastCycleLine?.title = "Last cycle: never"
            lastErrorLine?.isHidden = true
        }

        startItem?.isEnabled = !health.isRunning
        stopItem?.isEnabled = health.isRunning

        if let error = lastActionError {
            actionErrorLine?.title = "⚠︎ \(Format.truncated(error, limit: 70))"
            actionErrorLine?.isHidden = false
        } else {
            actionErrorLine?.isHidden = true
        }
    }

    /// Refreshes twice: once now, and once shortly after, so a start/stop
    /// that the daemon has not finished applying yet is picked up.
    private func refreshAfterAction() {
        refresh()
        DispatchQueue.main.asyncAfter(deadline: .now() + 2.0) { [weak self] in
            self?.refresh()
        }
    }

    // MARK: Actions

    @objc private func startCrawling() {
        run(executable: "/bin/launchctl", arguments: ["kickstart", "-k", config.launchdTarget], failure: "could not start the crawler")
    }

    @objc private func stopCrawling() {
        run(executable: "/bin/launchctl", arguments: ["kill", "SIGTERM", config.launchdTarget], failure: "could not stop the crawler")
    }

    /// The daemon watches for an empty `run-now` file and runs a cycle
    /// immediately. Touching the file never starts a second daemon.
    @objc private func runOneCycle() {
        let dir = config.dataDir
        let file = (dir as NSString).appendingPathComponent("run-now")
        do {
            try FileManager.default.createDirectory(
                atPath: dir,
                withIntermediateDirectories: true
            )
            guard FileManager.default.createFile(atPath: file, contents: Data()) else {
                throw ActionError.failed("could not create the run-now file")
            }
            reportActionResult(nil)
        } catch {
            reportActionResult("run-now: \(error.localizedDescription)")
        }
    }

    @objc private func openLogFolder() {
        run(executable: "/usr/bin/open", arguments: [config.logDir], failure: "could not open the log folder")
    }

    @objc private func openIndexFolder() {
        run(executable: "/usr/bin/open", arguments: [config.dataDir], failure: "could not open the index folder")
    }

    @objc private func quitApp() {
        NSApp.terminate(nil)
    }

    /// Runs a helper process without a shell. Arguments are passed
    /// separately, so a path containing a space is never re-split.
    ///
    /// The process runs off the main thread: a helper that hangs must not
    /// freeze the menu bar.
    private func run(executable: String, arguments: [String], failure: String) {
        DispatchQueue.global(qos: .userInitiated).async { [weak self] in
            let process = Process()
            process.executableURL = URL(fileURLWithPath: executable)
            process.arguments = arguments

            let errorPipe = Pipe()
            process.standardError = errorPipe
            // Discard stdout: an unread pipe could block the child.
            process.standardOutput = FileHandle.nullDevice

            do {
                try process.run()
            } catch {
                DispatchQueue.main.async {
                    self?.reportActionResult("\(failure): \(error.localizedDescription)")
                }
                return
            }

            // Read stderr before waiting so a chatty child cannot fill the
            // pipe and deadlock.
            let errorData = errorPipe.fileHandleForReading.readDataToEndOfFile()
            process.waitUntilExit()

            var message: String?
            if process.terminationStatus != 0 {
                let detail = String(data: errorData, encoding: .utf8)?
                    .trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
                message = detail.isEmpty ? failure : "\(failure): \(detail)"
            }
            DispatchQueue.main.async {
                self?.reportActionResult(message)
            }
        }
    }

    /// Publishes the outcome of an action and refreshes the menu.
    private func reportActionResult(_ message: String?) {
        lastActionError = message
        refreshAfterAction()
    }

    private enum ActionError: Error {
        case failed(String)

        var localizedDescription: String {
            switch self {
            case .failed(let message): return message
            }
        }
    }
}

// MARK: - Entry point

/// `-parse-as-library` is used at build time, so the entry point is an
/// explicit `@main` instead of top-level code.
@main
enum Main {
    static func main() {
        let app = NSApplication.shared
        let delegate = AppDelegate()
        app.delegate = delegate
        app.setActivationPolicy(.accessory)
        app.run()
    }
}
