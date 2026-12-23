"""Footprint accounting, narrow identity, bounded policy and real termination.

Tests marked "live" start a headless browser or load a temporary launchd job. They
run only when BROWSER_GUARD_LIVE=1.
"""

import json
import os
import plistlib
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import uuid
from dataclasses import replace
from pathlib import Path

import psutil
import pytest

from browser_guard import (
    CFG,
    LABEL,
    Native,
    Worker,
    cycle,
    family_groups,
    is_browser,
    load_config,
    require_enforcement,
    same_worker,
    sample,
    service_spec,
    terminate_family,
    victims,
)

MIB = 1024 * 1024
ROOT = Path(__file__).resolve().parents[1]
needs_live = pytest.mark.skipif(
    os.environ.get("BROWSER_GUARD_LIVE") != "1", reason="set BROWSER_GUARD_LIVE=1"
)


def test_actual_footprint() -> None:
    native = Native()
    before = native.usage(os.getpid())
    allocation = bytearray(16 * MIB)
    for offset in range(0, len(allocation), 4096):
        allocation[offset] = 1
    after = native.usage(os.getpid())
    assert after[0] > before[0] + 8 * MIB
    assert after[1] == before[1] > 0


@pytest.mark.parametrize(
    "relative",
    [
        "webkit-1000/com.apple.WebKit.GPU.xpc/Contents/MacOS/com.apple.WebKit.GPU.Development",
        "webkit-1000/Playwright.app/Contents/MacOS/Playwright",
        "webkit_mac14_special-1000/Playwright.app/Contents/MacOS/Playwright",
        "webkit_mac14_arm64_special-1000/Playwright.app/Contents/MacOS/Playwright",
        "chromium-1000/mac/Chromium.app/Contents/MacOS/Chromium",
        "chromium-1000/mac/Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing",
        "chromium-1000/mac/Helpers/Google Chrome for Testing Helper (Renderer)",
        "chromium_headless_shell-1000/mac/chrome-headless-shell",
        "firefox-1000/firefox/Nightly.app/Contents/MacOS/firefox",
        "firefox-1000/firefox/Nightly.app/Contents/MacOS/Nightly GPU Helper",
    ],
)
def test_browser_executables_match(tmp_path: Path, relative: str) -> None:
    assert is_browser(str(tmp_path / relative), tmp_path)


@pytest.mark.parametrize(
    "relative",
    [
        "webkit-1000/node",
        "webkit_custom-1000/Playwright",
        "webkit_mac14_special-1000/node",
        "chromium-1000/mac/Google Chrome",
        "ffmpeg-1000/ffmpeg-mac",
        "unknown-1000/firefox",
        "firefox",
    ],
)
def test_other_executables_do_not_match(tmp_path: Path, relative: str) -> None:
    assert not is_browser(str(tmp_path / relative), tmp_path)


def test_outside_cache_does_not_match(tmp_path: Path) -> None:
    cache = tmp_path / "ms-playwright"
    lookalike = tmp_path / "ms-playwright-other/firefox-1000/firefox"
    assert not is_browser(str(lookalike), cache)
    assert not is_browser("/Applications/Safari.app/Contents/MacOS/Safari", cache)


def test_invalid_config(tmp_path: Path) -> None:
    good = CFG(CACHE=str(tmp_path), STATE=str(tmp_path / "state"), FAMILY_MIB=512, TOTAL_MIB=1024)
    good.validate()
    with pytest.raises(ValueError, match="positive"):
        replace(good, FAMILY_MIB=0).validate()
    with pytest.raises(ValueError, match="FAMILY_MIB <= TOTAL_MIB"):
        replace(good, FAMILY_MIB=2048).validate()
    with pytest.raises(ValueError, match="positive"):
        replace(good, INTERVAL_SECONDS=float("nan")).validate()
    with pytest.raises(ValueError, match="half"):
        replace(good, TOTAL_MIB=psutil.virtual_memory().total // MIB).validate()
    with pytest.raises(ValueError, match="CACHE"):
        replace(good, CACHE=str(tmp_path / "missing")).validate()


def test_only_uninstall_skips_validation(tmp_path: Path) -> None:
    config = tmp_path / "config.json"
    # Small limits, so that the RAM check passes and the missing CACHE is what fails.
    limits = {"FAMILY_MIB": 512, "TOTAL_MIB": 1024}
    config.write_text(json.dumps({**limits, "CACHE": str(tmp_path / "removed")}))
    assert load_config(config, "uninstall").CACHE == str(tmp_path / "removed")
    for command in ("sample", "watch", "install", "status"):
        with pytest.raises(ValueError, match="CACHE"):
            load_config(config, command)


def test_dry_run_cycle_with_empty_cache(tmp_path: Path) -> None:
    cfg = CFG(CACHE=str(tmp_path), STATE=str(tmp_path / "state"))
    result = cycle(cfg, Native(), enforce=False)
    assert result["ok"] and result["mode"] == "dry-run"
    assert result["families"] == [] and result["selected_pids"] == []


def test_aggregate_budget() -> None:
    # Pure policy inputs, not substituted OS observations.
    root = Worker(11, 1, "unused", 1, 400 * MIB)
    child = replace(root, pid=12, ppid=11, footprint=200 * MIB)
    sibling = replace(root, pid=13, ppid=1)
    groups = family_groups([root, child, sibling])
    assert groups == [[root, child], [sibling]]
    assert victims(groups, CFG(FAMILY_MIB=512, TOTAL_MIB=1024)) == [[root, child]]
    assert victims(groups, CFG(FAMILY_MIB=1024, TOTAL_MIB=900)) == [[root, child]]
    assert victims(groups, CFG(FAMILY_MIB=1024, TOTAL_MIB=1000)) == []


def test_status_requires_actual_enforcement() -> None:
    require_enforcement({"mode": "enforce"}, ["python", "browser_guard.py", "watch", "--enforce"])
    for mode, arguments in [
        ("dry-run", ["watch"]),
        ("enforce", ["watch"]),
        ("dry-run", ["watch", "--enforce"]),
    ]:
        with pytest.raises(RuntimeError, match="inactive"):
            require_enforcement({"mode": mode}, arguments)


def test_service_spec() -> None:
    spec = service_spec(CFG(STATE="/tmp/example-state"))
    assert spec["Label"] == LABEL == "io.github.alex-foster-personal.browser-guard-af"
    assert spec["ProgramArguments"][1:] == [
        "/tmp/example-state/browser_guard.py",
        "--config",
        "/tmp/example-state/config.json",
        "watch",
        "--enforce",
    ]


@pytest.mark.live
@needs_live
def test_real_browser_family_containment() -> None:
    cfg = CFG()
    binaries = sorted(
        Path(cfg.CACHE).glob(
            "chromium_headless_shell-*/chrome-headless-shell-mac-*/chrome-headless-shell"
        )
    )
    assert binaries, "Live tests need Playwright's headless Chromium installed"
    control = subprocess.Popen(["/bin/sleep", "30"])
    browser = subprocess.Popen(
        [
            str(binaries[-1]),
            "--headless",
            "--no-sandbox",
            "--remote-debugging-port=0",
            "about:blank",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        own: list[Worker] = []
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            groups = family_groups(sample(cfg, Native()))
            own = next(
                (group for group in groups if any(row.pid == browser.pid for row in group)), []
            )
            if len(own) > 1:
                break
            time.sleep(0.2)
        assert len(own) > 1, "Headless browser did not expose a child family"
        assert all(row.footprint > 0 for row in own)
        assert same_worker(replace(own[0], started=own[0].started + 1), cfg, Native()) is None
        assert same_worker(replace(own[0], exe="/bin/sleep"), cfg, Native()) is None
        # Stopped processes ignore TERM, which exercises the KILL escalation.
        for row in own:
            proc = same_worker(row, cfg, Native())
            if proc is not None:
                proc.send_signal(signal.SIGSTOP)
        terminate_family(own, cfg, Native())
        browser.wait(timeout=5)
        assert control.poll() is None, "Unrelated process was terminated"
        assert all(same_worker(row, cfg, Native()) is None for row in own)
    finally:
        if browser.poll() is None:
            browser.kill()
        browser.wait()
        control.terminate()
        control.wait()


@pytest.mark.live
@needs_live
def test_launchd_job_keeps_publishing_health() -> None:
    """Load the production service definition as a uniquely named dry-run job."""
    scratch = ROOT / ".tmp"
    scratch.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="launchd_", dir=scratch) as directory:
        tmp_path = Path(directory)
        cfg = CFG(STATE=str(tmp_path), FAMILY_MIB=1024, TOTAL_MIB=2048)
        shutil.copy2(ROOT / "browser_guard.py", tmp_path / "browser_guard.py")
        (tmp_path / "config.json").write_text(
            json.dumps({"STATE": str(tmp_path), "FAMILY_MIB": 1024, "TOTAL_MIB": 2048})
        )
        spec = service_spec(cfg)
        label = f"{LABEL}.test-{uuid.uuid4()}"
        spec["Label"] = label
        spec["ProgramArguments"][0] = sys.executable
        spec["ProgramArguments"].remove("--enforce")  # Never terminates anything.
        spec["StandardErrorPath"] = str(tmp_path / "stderr.log")
        plist = tmp_path / "probe.plist"
        plist.write_bytes(plistlib.dumps(spec))
        domain = f"gui/{os.getuid()}"
        subprocess.run(["launchctl", "bootstrap", domain, str(plist)], check=True)
        observed: set[float] = set()
        try:
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline and len(observed) < 3:
                health = tmp_path / "health.json"
                if health.exists():
                    payload = json.loads(health.read_text())
                    assert payload["ok"] and payload["mode"] == "dry-run", payload
                    observed.add(payload["time"])
                time.sleep(0.2)
            errors = tmp_path / "stderr.log"
            assert len(observed) >= 3, errors.read_text() if errors.exists() else "no health"
        finally:
            subprocess.run(["launchctl", "bootout", f"{domain}/{label}"], check=True)
