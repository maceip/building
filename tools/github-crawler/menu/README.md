# GitHub Crawler - menu bar status app

A small native macOS app that puts a status indicator in the menu bar, so
you can see at a glance whether the background crawler is working - without
opening a terminal.

It is plain AppKit, built straight with `swiftc`: no Xcode project, no
Swift Package Manager, no third-party dependency. The whole thing is about
700 lines of Swift.

## What it shows

The badge colour is the state:

| colour | meaning |
| --- | --- |
| **green** | running and healthy |
| **orange** | running, but a cycle failed recently |
| **red** | running, but failing repeatedly |
| **grey** | not running |

Clicking it opens a menu with the live index size (repositories, developers,
graph edges), the cycle count, the last cycle time and the last error, plus:

* **Start crawling** / **Stop crawling**
* **Run one cycle now** - drops a `run-now` file in the data directory; the
  daemon picks it up and runs an immediate cycle. It never starts a second
  daemon.
* **Open log folder** / **Open index folder**

## Build

```sh
bash tools/github-crawler/menu/build.sh
```

The script produces `menu/build/GitHubCrawler.app`. It accepts overrides
through the environment:

| variable | default |
| --- | --- |
| `TOOL_DIR` | the repository's `tools/github-crawler` |
| `DATA_DIR` | `~/Library/Application Support/building-crawler` |
| `LOG_DIR` | `~/Library/Logs/building-crawler` |
| `LABEL` | `com.building.crawler` |
| `UID` | the current user id |

Those paths are baked into `Contents/Resources/config.json` inside the
bundle.

## Install

```sh
./install/install.sh install
```

That builds the app, copies it to `~/Applications/GitHubCrawler.app` and
registers a launchd agent (`com.building.crawler.menu`) that opens it at
login.

## Exactly one instance

A second instance would put a second icon in the menu bar with no way to
tell which one is real, so the app refuses to start twice:

* it takes an exclusive kernel lock (`flock`) on `<data_dir>/menu.lock`
  during startup, and holds the descriptor for the life of the process;
* `flock` is atomic, so two launches cannot both win, however close
  together they are and however they were started;
* the kernel drops the lock when the process dies, however it dies, so
  there is no stale lock to detect and no takeover path to get wrong;
* a launch that finds the lock held waits up to three seconds - a restart
  starts the new process while the old one is still tearing down - and then
  logs `another instance already owns the menu bar` and exits;
* on the way out the app removes its status item explicitly, so a quit
  cannot leave an icon behind.

A file lock is used rather than
`NSRunningApplication.runningApplications(withBundleIdentifier:)`, because
an app started straight from `Contents/MacOS` is not registered with
LaunchServices and would not be visible that way.

The lock file is never unlinked: unlinking a locked file lets a second
instance lock a different inode and run alongside the first. The PID
written inside it is diagnostic only; the kernel lock decides.

Two more rules keep the menu bar honest:

* `install.sh` deletes the build copy after installing, so only
  `~/Applications/GitHubCrawler.app` exists on disk. A second bundle is a
  second LaunchServices identity, and a launch from it is how a second icon
  gets in.
* `install.sh` ends by asserting that exactly one instance is running, and
  fails loudly otherwise. `--verify` re-runs that check and `--purge` kills
  every instance and restarts the menu bar host, which is the only way to
  drop an icon left behind by a process that was killed rather than quit.

## Where the state comes from

The app reads exactly one file: `<data_dir>/state.json`, the daemon's
heartbeat. It never opens the SQLite index, so it cannot interfere with a
crawl in progress and it works even if the index is locked.

```json
{
  "status": "running",
  "pid": 6081,
  "updated_at": "2026-12-08T19:12:33Z",
  "updated_monotonic": 87577.25,
  "cycles": 33,
  "consecutive_errors": 0,
  "last_error": null,
  "api_calls": 41207,
  "repos": 146929,
  "developers": 30305,
  "edges": 224284
}
```

`updated_monotonic` comes from a sleep-exclusive clock, so a laptop that
was closed overnight does not look like a broken daemon. The menu uses the
same 90-minute threshold as the daemon's own watchdog.

A missing or unreadable `state.json` means "not running" - the app never
crashes on it.
