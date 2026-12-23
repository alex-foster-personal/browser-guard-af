# browser-guard-af

Started Sun 6 Sep 2026 as a private tool. This public copy was cleaned up and published, with a fresh history, on Wed 23 Dec 2026.

A per-user macOS watchdog that stops runaway Playwright browsers from using up the machine's memory. It is for people who run many automated browsers on a Mac, for example test suites or coding agents, and who would rather lose a browser than the whole desktop session.

![The memory of two stand-in test browsers is measured, the one far over the limit is stopped, and the small one keeps running.](docs/demo.svg)

**It kills browsers.** In enforcing mode, any Playwright browser over budget is terminated and its work is lost, including a large test you meant to run. The program that launched it sees an ordinary browser crash.

## Requirements

- macOS (it reads memory with the `proc_pid_rusage` system call)
- [uv](https://docs.astral.sh/uv/)
- Python 3.12 or newer (uv can provide it)
- Playwright browsers already installed, by default in `~/Library/Caches/ms-playwright`
- The total budget (default 4096 MiB) must be at most half of physical RAM

## Install

```bash
git clone https://github.com/alex-foster-personal/browser-guard-af.git
cd browser-guard-af
uv run --no-project browser_guard.py sample              # dry run, changes nothing
uv run --no-project browser_guard.py install --enforce
```

`install` needs a logged-in desktop session and must not be run as root. It:

1. copies the script and its configuration to `~/Library/Application Support/browser-guard-af`,
2. creates a private `.venv` there with `psutil`,
3. writes `~/Library/LaunchAgents/io.github.alex-foster-personal.browser-guard-af.plist` and loads it,
4. waits up to 20 seconds for the running guard to report healthy.

The installed copy does not depend on your clone. Run `install` again after updating the code.

## Use

```bash
uv run --no-project browser_guard.py status     # is it loaded, fresh and enforcing?
uv run --no-project browser_guard.py sample     # one measurement as JSON, never terminates
uv run --no-project browser_guard.py watch      # keep measuring in the foreground, dry run
```

`status` exits nonzero if the guard is not loaded, is stale, has failed, or is running without enforcement.

`watch` prints nothing; read `health.json` in the state folder. It writes to the same state directory as the installed guard and only one watcher can hold it, so give a foreground watcher its own `STATE` while the guard is installed.

### Configuration

Put only the values you want to change in a JSON file. Unknown keys are an error.

```json
{"FAMILY_MIB": 1024, "TOTAL_MIB": 2048}
```

```bash
uv run --no-project browser_guard.py --config "$PWD/limits.json" sample
uv run --no-project browser_guard.py --config "$PWD/limits.json" install --enforce
```

Pass `--config` every time you run `install`, or the installed configuration goes back to the defaults. If you change `STATE`, pass the same file to `status`.

| Setting | Default | Meaning |
| --- | --- | --- |
| `FAMILY_MIB` | 2048 | Largest allowed browser family (a browser and its child processes), at least 512 |
| `TOTAL_MIB` | 4096 | Largest allowed total across all families, at least `FAMILY_MIB` and at most half of RAM |
| `INTERVAL_SECONDS` | 2 | Time between samples, at most 5 |
| `TERM_GRACE_SECONDS` | 1 | Wait after TERM before KILL, at most 5 |
| `CACHE` | `~/Library/Caches/ms-playwright` | Only executables under this folder are considered. Set it if you use `PLAYWRIGHT_BROWSERS_PATH` |
| `STATE` | `~/Library/Application Support/browser-guard-af` | Installed script, health file and logs |
| `LOG_BYTES`, `LOG_BACKUPS` | 1048576, 3 | Log rotation |
| `HEALTH_MAX_AGE_SECONDS` | 30 | Older health counts as stale |

Paths must be absolute; `~` is not expanded.

### Logs

`health.json` in the state folder holds the latest sample taken by `watch`. `events.jsonl` records each `watch` sample in which a family was selected for termination (in a dry run nothing is terminated; check the `mode` field) and errors that stop the watch loop. Both contain process IDs, executable paths and sizes, never page content or command line arguments.

## How it works

Every two seconds the guard lists your processes and keeps those whose executable is under the Playwright cache and has a known Chromium, Firefox or WebKit browser or helper name. Safari, desktop Chrome and the Node process driving Playwright are not matched.

It measures each one's physical footprint, which includes compressed memory, and groups processes by parent and child. Any family over `FAMILY_MIB` is selected, then the largest remaining families until the total fits `TOTAL_MIB`. Selected processes get TERM, then KILL after the grace period. Before each signal the guard checks the user, executable path and process start time again, to avoid hitting a reused process ID. It never signals a process group.

## Test

```bash
uv sync --locked
uv run python -m pytest -q
uv run ruff check .
uv run ruff format --check .
uv run mypy browser_guard.py tests
```

Two further tests are skipped unless `BROWSER_GUARD_LIVE=1` is set. One starts its own headless Chromium, stops it and checks that the guard terminates it. The other loads a temporary dry-run launchd job. Install the browser first (the launchd test only needs the cache folder this creates):

```bash
uvx --from playwright==1.66.1 playwright install chromium
BROWSER_GUARD_LIVE=1 uv run python -m pytest -q
```

## Uninstall

```bash
uv run --no-project browser_guard.py uninstall
rm -rf "$HOME/Library/Application Support/browser-guard-af"
```

`uninstall` unloads the agent and removes its plist. The state folder is kept so you can read the logs; the second command deletes it (change the path if you set your own `STATE`).

## Known gaps

- It polls, so memory can spike past a budget between samples. It is not a kernel limit.
- It only watches Playwright browsers. Other programs can still exhaust memory.
- WebKit helper processes are usually not children of the browser that uses them, so each is budgeted on its own (they still count toward the total).
- Browser names are matched from a fixed list. A new Playwright release that renames an executable would go unwatched until the list is updated. Branded Chrome or Edge channels, and Playwright's beta and tip-of-tree builds, are never watched.
- A process could exit and its ID be reused between the last check and the signal. macOS offers no way to close this gap entirely.
- It only runs while you are logged in.
- Errors at startup, such as an invalid configuration, are not logged. `status` then reports a failure; to see the cause, run `sample` with the same configuration.
- If macOS refuses to let the guard inspect one of your processes, it stops with an error and launchd restarts it. It is not protecting you during that time; check `status`.
- If the cache folder is removed, the guard finds no browsers, and will not start again until the folder exists.
- The installed `.venv` relies on the Python it was built with. Reinstall if you remove that Python.
- `uninstall` fails if the agent is not loaded. In that case delete the plist by hand.
- `install`, `uninstall` and `status` have no automated tests.

## Licence

Apache-2.0, see [LICENSE](LICENSE). Copyright 2026 Alex Foster.
