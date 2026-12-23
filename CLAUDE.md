# Notes for coding agents

- One module, `browser_guard.py`; tests in `tests/test_guard.py`.
- Checks: `uv run python -m pytest -q`, `uv run ruff check .`, `uv run ruff format --check .`, `uv run mypy browser_guard.py tests`.
- This code kills processes. Keep `is_browser` and `same_worker` narrow, and add tests for any change to them.
- Do not run `install`, `uninstall`, `watch --enforce` or tests with `BROWSER_GUARD_LIVE=1` on a person's machine without their say-so.
- Fail loudly. No silent fallbacks.
- The script's inline dependency block, `PSUTIL` and `pyproject.toml` must pin the same psutil version.
