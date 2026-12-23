# /// script
# requires-python = ">=3.12"
# dependencies = ["psutil==7.2.2"]
# ///
"""Contain the memory use of disposable Playwright browsers on macOS.

Sample the physical footprint of your own Playwright browser processes, group them by
ancestry, and (only with --enforce) terminate groups that exceed the configured budgets.
"""

from __future__ import annotations

import argparse
import ctypes
import errno
import fcntl
import json
import logging
import logging.handlers
import math
import os
import plistlib
import re
import shutil
import signal
import subprocess
import sys
import time
from dataclasses import asdict, dataclass, fields
from pathlib import Path
from typing import Any

import psutil

LABEL = "io.github.alex-foster-personal.browser-guard-af"
PSUTIL = "psutil==7.2.2"


@dataclass(frozen=True)
class CFG:
    CACHE: str = str(Path.home() / "Library/Caches/ms-playwright")
    STATE: str = str(Path.home() / "Library/Application Support/browser-guard-af")
    FAMILY_MIB: int = 2048
    TOTAL_MIB: int = 4096
    INTERVAL_SECONDS: float = 2
    TERM_GRACE_SECONDS: float = 1
    LOG_BYTES: int = 1024 * 1024
    LOG_BACKUPS: int = 3
    HEALTH_MAX_AGE_SECONDS: float = 30

    def validate(self) -> None:
        for item in fields(self):
            value = getattr(self, item.name)
            if isinstance(value, (int, float)) and (not math.isfinite(value) or value <= 0):
                raise ValueError(f"{item.name} must be finite and positive")
        if not 512 <= self.FAMILY_MIB <= self.TOTAL_MIB:
            raise ValueError("Require 512 <= FAMILY_MIB <= TOTAL_MIB")
        if self.TOTAL_MIB * 1024 * 1024 > psutil.virtual_memory().total // 2:
            raise ValueError("TOTAL_MIB cannot exceed half of physical host memory")
        if self.INTERVAL_SECONDS > 5 or self.TERM_GRACE_SECONDS > 5:
            raise ValueError("Sampling interval and TERM grace must be at most 5 seconds")
        if not Path(self.CACHE).is_absolute() or not Path(self.CACHE).is_dir():
            raise ValueError("CACHE must be an existing absolute Playwright cache directory")
        if not Path(self.STATE).is_absolute():
            raise ValueError("STATE must be absolute")


# ----- Native physical footprint: Darwin SDK sys/resource.h rusage_info_v2
class Usage(ctypes.Structure):
    _fields_ = [("uuid", ctypes.c_uint8 * 16)] + [
        (name, ctypes.c_uint64)
        for name in (
            "user",
            "system",
            "idle",
            "interrupt",
            "pageins",
            "wired",
            "resident",
            "footprint",
            "started",
            "exited",
            "child_user",
            "child_system",
            "child_idle",
            "child_interrupt",
            "child_pageins",
            "child_elapsed",
            "read",
            "written",
        )
    ]


class Native:
    def __init__(self) -> None:
        if sys.platform != "darwin":
            raise RuntimeError("browser-guard-af requires macOS proc_pid_rusage")
        self.library = ctypes.CDLL("/usr/lib/libproc.dylib", use_errno=True)
        self.library.proc_pid_rusage.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_void_p]
        self.library.proc_pid_rusage.restype = ctypes.c_int

    def usage(self, pid: int) -> tuple[int, int]:
        data = Usage()
        if self.library.proc_pid_rusage(pid, 2, ctypes.byref(data)) != 0:
            code = ctypes.get_errno()
            raise OSError(code, f"proc_pid_rusage({pid}): {os.strerror(code)}")
        return int(data.footprint), int(data.started)


@dataclass(frozen=True)
class Worker:
    pid: int
    ppid: int
    exe: str
    started: int
    footprint: int


def is_browser(exe: str, cache: Path) -> bool:
    try:
        relative = Path(exe).resolve().relative_to(cache.resolve())
    except ValueError:
        return False
    if len(relative.parts) < 2:
        return False
    package, *_, name = relative.parts
    # Playwright pins WebKit for some macOS releases, e.g. webkit_mac14_arm64_special-2251.
    if re.fullmatch(r"webkit(_mac\d+(_arm64)?_special)?-\d+", package):
        return name == "Playwright" or bool(
            re.fullmatch(
                r"com\.apple\.WebKit\.(GPU|Networking|WebContent|Model)(\.[A-Za-z]+)*\.Development",
                name,
            )
        )
    elif re.fullmatch(r"chromium(_headless_shell)?-\d+", package):
        return bool(
            re.fullmatch(
                r"(Chromium|Google Chrome for Testing|chrome-headless-shell)"
                r"( Helper( \([A-Za-z]+\))?)?",
                name,
            )
        )
    elif re.fullmatch(r"firefox-\d+", package):
        return name in {
            "firefox",
            "plugin-container",
            "Nightly GPU Helper",
            "Nightly Media Plugin Helper",
        }
    return False


def sample(cfg: CFG, native: Native) -> list[Worker]:
    rows: list[Worker] = []
    for proc in psutil.process_iter():
        try:
            if proc.uids().real != os.getuid():
                continue
            exe = proc.exe()
            if not is_browser(exe, Path(cfg.CACHE)):
                continue
            footprint, started = native.usage(proc.pid)
            rows.append(Worker(proc.pid, proc.ppid(), exe, started, footprint))
        except (psutil.NoSuchProcess, ProcessLookupError):
            continue  # Normal process-exit race during enumeration.
        except psutil.AccessDenied as error:
            raise RuntimeError(
                f"Cannot inspect process {proc.pid}; protection incomplete"
            ) from error
        except OSError as error:
            if error.errno == errno.ESRCH:
                continue
            raise
    return rows


def family_groups(rows: list[Worker]) -> list[list[Worker]]:
    by_pid = {row.pid: row for row in rows}
    groups: dict[int, list[Worker]] = {}
    for row in rows:
        ancestor = row
        seen = {row.pid}
        while ancestor.ppid in by_pid and ancestor.ppid not in seen:
            ancestor = by_pid[ancestor.ppid]
            seen.add(ancestor.pid)
        groups.setdefault(ancestor.pid, []).append(row)
    return list(groups.values())


def victims(groups: list[list[Worker]], cfg: CFG) -> list[list[Worker]]:
    ordered = sorted(groups, key=lambda group: sum(row.footprint for row in group), reverse=True)
    total = sum(row.footprint for group in groups for row in group)
    selected = []
    for group in ordered:
        size = sum(row.footprint for row in group)
        if size > cfg.FAMILY_MIB * 1024 * 1024 or total > cfg.TOTAL_MIB * 1024 * 1024:
            selected.append(group)
            total -= size
    return selected


def same_worker(row: Worker, cfg: CFG, native: Native) -> psutil.Process | None:
    try:
        proc = psutil.Process(row.pid)
        if proc.status() == psutil.STATUS_ZOMBIE:
            return None
        if (
            proc.uids().real != os.getuid()
            or proc.exe() != row.exe
            or not is_browser(proc.exe(), Path(cfg.CACHE))
            or native.usage(row.pid)[1] != row.started
        ):
            return None
        return proc
    except (psutil.NoSuchProcess, ProcessLookupError):
        return None
    except OSError as error:
        if error.errno == errno.ESRCH:
            return None
        raise


def terminate_family(group: list[Worker], cfg: CFG, native: Native) -> None:
    # Individual send_signal checks PID reuse too. Never signal a process group.
    for row in group:
        proc = same_worker(row, cfg, native)
        if proc is not None:
            try:
                proc.send_signal(signal.SIGTERM)
            except psutil.NoSuchProcess:
                continue
    deadline = time.monotonic() + cfg.TERM_GRACE_SECONDS
    while time.monotonic() < deadline:
        if not any(same_worker(row, cfg, native) for row in group):
            return
        time.sleep(0.05)
    for row in group:
        proc = same_worker(row, cfg, native)
        if proc is not None:
            try:
                proc.send_signal(signal.SIGKILL)
            except psutil.NoSuchProcess:
                continue
    deadline = time.monotonic() + cfg.TERM_GRACE_SECONDS
    while time.monotonic() < deadline:
        if not any(same_worker(row, cfg, native) for row in group):
            return
        time.sleep(0.05)
    remaining = [row.pid for row in group if same_worker(row, cfg, native)]
    if remaining:
        raise RuntimeError(f"Containment failed for PIDs {remaining}")


# ----- Health and CLI


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    temporary = path.with_suffix(".tmp")
    temporary.write_text(json.dumps(payload, sort_keys=True) + "\n")
    temporary.replace(path)


def _logger(cfg: CFG) -> logging.Logger:
    state = Path(cfg.STATE)
    state.mkdir(parents=True, exist_ok=True, mode=0o700)
    logger = logging.getLogger("browser-guard-af")
    logger.setLevel(logging.INFO)
    if not logger.handlers:
        logger.addHandler(
            logging.handlers.RotatingFileHandler(
                state / "events.jsonl",
                maxBytes=cfg.LOG_BYTES,
                backupCount=cfg.LOG_BACKUPS,
            )
        )
    return logger


def cycle(cfg: CFG, native: Native, enforce: bool) -> dict[str, Any]:
    groups = family_groups(sample(cfg, native))
    selected = victims(groups, cfg)
    result: dict[str, Any] = {
        "time": time.time(),
        "ok": True,
        "mode": "enforce" if enforce else "dry-run",
        "pid": os.getpid(),
        "started": native.usage(os.getpid())[1],
        "families": [[asdict(row) for row in group] for group in groups],
        "selected_pids": [[row.pid for row in group] for group in selected],
        "family_mib": cfg.FAMILY_MIB,
        "total_mib": cfg.TOTAL_MIB,
    }
    if enforce and selected:
        _logger(cfg).warning(json.dumps({"event": "containment_started", **result}))
        # One shared grace period keeps total containment latency bounded across families.
        terminate_family([row for group in selected for row in group], cfg, native)
    return result


def watch(cfg: CFG, enforce: bool) -> None:
    logger = _logger(cfg)
    native = Native()
    with (Path(cfg.STATE) / "watch.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        while True:
            try:
                result = cycle(cfg, native, enforce)
            except Exception as error:
                failure = {"time": time.time(), "ok": False, "error": str(error)}
                _write_json(Path(cfg.STATE) / "health.json", failure)
                logger.error(json.dumps(failure))
                raise
            _write_json(Path(cfg.STATE) / "health.json", result)
            if result["selected_pids"]:
                logger.info(json.dumps({"event": "cycle_completed", **result}))
            time.sleep(cfg.INTERVAL_SECONDS)


def _target() -> str:
    return f"gui/{os.getuid()}/{LABEL}"


def service_spec(cfg: CFG) -> dict[str, Any]:
    state = Path(cfg.STATE)
    return {
        "Label": LABEL,
        "ProgramArguments": [
            str(state / ".venv/bin/python"),
            str(state / "browser_guard.py"),
            "--config",
            str(state / "config.json"),
            "watch",
            "--enforce",
        ],
        "RunAtLoad": True,
        "KeepAlive": True,
        "ThrottleInterval": 10,
        # The watchdog must keep running when the machine is under heavy load, so it is
        # not scheduled as a background job.
        "ProcessType": "Interactive",
        "ExitTimeOut": 5,
    }


def install(cfg: CFG, enforce: bool) -> None:
    if os.getuid() == 0:
        raise RuntimeError("Install as the desktop user, not root")
    if not enforce:
        raise ValueError("Install requires --enforce acknowledgement of disposable browser policy")
    uv = shutil.which("uv")
    if uv is None:
        raise RuntimeError("uv is required for stable installation")
    state = Path(cfg.STATE)
    state.mkdir(parents=True, exist_ok=True, mode=0o700)
    destination = state / "browser_guard.py"
    if Path(__file__).resolve() != destination.resolve():
        shutil.copy2(__file__, destination)
    version = f"{sys.version_info.major}.{sys.version_info.minor}"
    subprocess.run(
        [uv, "venv", "--allow-existing", "--python", version, str(state / ".venv")], check=True
    )
    python = state / ".venv/bin/python"
    subprocess.run([uv, "pip", "install", "--python", str(python), PSUTIL], check=True)
    config_path = state / "config.json"
    _write_json(config_path, asdict(cfg))
    subprocess.run(
        [str(python), str(destination), "--config", str(config_path), "sample"], check=True
    )
    plist_path = Path.home() / "Library/LaunchAgents" / f"{LABEL}.plist"
    plist_path.parent.mkdir(parents=True, exist_ok=True)
    plist_path.write_bytes(plistlib.dumps(service_spec(cfg)))
    loaded = subprocess.run(["launchctl", "print", _target()], capture_output=True)
    if loaded.returncode == 0:
        subprocess.run(["launchctl", "bootout", _target()], check=True)
    subprocess.run(["launchctl", "enable", _target()], check=True)
    installed_at = time.time()
    subprocess.run(["launchctl", "bootstrap", f"gui/{os.getuid()}", str(plist_path)], check=True)
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        health = state / "health.json"
        if health.exists():
            payload = json.loads(health.read_text())
            if payload["time"] >= installed_at and payload["ok"]:
                status(cfg)
                return
        time.sleep(0.25)
    raise RuntimeError(
        "Installed guard failed to publish fresh successful health within 20 seconds"
    )


def require_enforcement(payload: dict[str, Any], arguments: list[str]) -> None:
    if payload.get("mode") != "enforce" or "--enforce" not in arguments:
        raise RuntimeError("Guard is running in dry-run mode; memory containment is inactive")


def status(cfg: CFG) -> None:
    subprocess.run(["launchctl", "print", _target()], check=True, stdout=subprocess.DEVNULL)
    payload = json.loads((Path(cfg.STATE) / "health.json").read_text())
    age = time.time() - payload["time"]
    if not payload["ok"] or not 0 <= age <= cfg.HEALTH_MAX_AGE_SECONDS:
        raise RuntimeError(f"Guard health failed or stale: {payload}")
    proc = psutil.Process(payload["pid"])
    arguments = proc.cmdline()
    require_enforcement(payload, arguments)
    expected_script = str(Path(cfg.STATE) / "browser_guard.py")
    if (
        Native().usage(proc.pid)[1] != payload["started"]
        or expected_script not in arguments
        or "watch" not in arguments
    ):
        raise RuntimeError("Health belongs to a different process; guard is not running")
    print(json.dumps(payload, sort_keys=True))


def uninstall(cfg: CFG) -> None:
    subprocess.run(["launchctl", "bootout", _target()], check=True)
    (Path.home() / "Library/LaunchAgents" / f"{LABEL}.plist").unlink()
    result = subprocess.run(["launchctl", "print", _target()], capture_output=True)
    if result.returncode == 0:
        raise RuntimeError("Guard remained loaded after uninstall")
    print(json.dumps({"uninstalled": LABEL, "retained_state": cfg.STATE}))


def load_config(path: Path | None, command: str) -> CFG:
    cfg = CFG(**json.loads(path.read_text())) if path else CFG()
    # Removing the guard must work even when its limits or browser cache no longer do.
    if command != "uninstall":
        cfg.validate()
    return cfg


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, help="JSON object using explicit CFG field names")
    parser.add_argument("command", choices=["sample", "watch", "install", "uninstall", "status"])
    parser.add_argument(
        "--enforce", action="store_true", help="Terminate over-budget disposable browsers"
    )
    args = parser.parse_args()
    cfg = load_config(args.config, args.command)
    if args.command == "sample":
        print(json.dumps(cycle(cfg, Native(), False), sort_keys=True))
    elif args.command == "watch":
        watch(cfg, args.enforce)
    elif args.command == "install":
        install(cfg, args.enforce)
    elif args.command == "uninstall":
        uninstall(cfg)
    elif args.command == "status":
        status(cfg)


if __name__ == "__main__":
    main()
