#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""Runs the unit tests in several processes at once, one test folder per process, and sums up what they found.

Usage, from the checkout's root: .venv/bin/python scripts/run_tests.py [--jobs N] [--logs FOLDER] [FOLDER ...]

The folders are python/tests/cli, python/tests/manual and each folder of python/tests/srv, the ones that took longest
first. Each runs with a temporary folder of its own under the system's, so no test writes beside the files of another.
The log of each folder stays in the log folder, and the run ends with every failure and error and the totals.
It exits 1 when a test failed or a folder did not finish.
"""

from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TESTS = ROOT / "python" / "tests"
# The folders that took longest, slowest first, so that none of them starts last. The others follow by name.
SLOW_FIRST = ["cli", "srv/api", "srv/engine", "srv/system", "srv/pve", "srv/restore", "srv/vcenter", "srv/core"]
FOLDER_TIMEOUT_SECONDS = 1800
PROBLEMS_SHOWN = 20
_RAN = re.compile(r"^Ran (\d+) tests? in ([\d.]+)s", re.MULTILINE)
_OUTCOME = re.compile(r"^(OK|FAILED)\b(.*)$", re.MULTILINE)
_PROBLEM = re.compile(r"^(?:FAIL|ERROR): .*$", re.MULTILINE)


def test_folders() -> list[str]:
    """Every folder under python/tests that holds test files, as a path relative to it."""
    found = []
    for folder in sorted([TESTS / "cli", TESTS / "manual", *(TESTS / "srv").iterdir()]):
        if folder.is_dir() and (folder / "__init__.py").is_file() and any(folder.rglob("test_*.py")):
            found.append(folder.relative_to(TESTS).as_posix())
    return sorted(found, key=lambda name: (SLOW_FIRST.index(name) if name in SLOW_FIRST else len(SLOW_FIRST), name))


def run_folder(folder: str, logs: Path) -> dict:
    log = logs / (folder.replace("/", "-") + ".log")
    temporary = tempfile.mkdtemp(prefix=f"abr-tests-{folder.replace('/', '-')}.")
    started = time.monotonic()
    try:
        with log.open("w", encoding="utf-8") as output:
            completed = subprocess.run(
                [sys.executable, "-m", "unittest", "discover", "-s", f"python/tests/{folder}", "-t", "."],
                cwd=ROOT,
                env={**os.environ, "TMPDIR": temporary},
                stdout=output,
                stderr=subprocess.STDOUT,
                timeout=FOLDER_TIMEOUT_SECONDS,
                check=False,
            )
        code: int | str = completed.returncode
    except subprocess.TimeoutExpired:
        code = f"stopped after {FOLDER_TIMEOUT_SECONDS} s"
    finally:
        shutil.rmtree(temporary, ignore_errors=True)
    text = log.read_text(encoding="utf-8", errors="replace")
    ran = _RAN.findall(text)
    outcome = _OUTCOME.findall(text)
    return {
        "folder": folder,
        "code": code,
        "seconds": time.monotonic() - started,
        "tests": int(ran[-1][0]) if ran else 0,
        "outcome": "".join(outcome[-1]).strip() if outcome else "no result",
        "problems": _PROBLEM.findall(text),
        "log": log,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--jobs", type=int, default=min(4, os.cpu_count() or 1), help="folders run at once")
    parser.add_argument("--logs", type=Path, help="where the log of each folder goes (default: a new temporary one)")
    parser.add_argument("folders", nargs="*", help="folders under python/tests to run (default: all)")
    options = parser.parse_args()

    folders = options.folders or test_folders()
    logs = options.logs or Path(tempfile.mkdtemp(prefix="abr-test-logs."))
    logs.mkdir(parents=True, exist_ok=True)
    print(f"{len(folders)} folder(s), {options.jobs} at a time, logs in {logs}", flush=True)

    started = time.monotonic()
    results = []
    with ThreadPoolExecutor(max_workers=max(1, options.jobs)) as pool:
        for future in as_completed([pool.submit(run_folder, folder, logs) for folder in folders]):
            result = future.result()
            results.append(result)
            print(f"{result['seconds']:7.1f} s  {result['tests']:5d} tests  {result['outcome']:<28} {result['folder']}", flush=True)

    problems = [problem for result in results for problem in result["problems"]]
    unfinished = [result for result in results if result["outcome"] == "no result" or isinstance(result["code"], str)]
    for result in sorted(results, key=lambda result: result["folder"]):
        if result["problems"]:
            shown = result["problems"][:PROBLEMS_SHOWN]
            more = len(result["problems"]) - len(shown)
            print("\n" + "\n".join(shown) + (f"\n... and {more} more in {result['log']}" if more else ""))
    for result in unfinished:
        print(f"\n{result['folder']} did not finish ({result['code']}): see {result['log']}")
    total = sum(result["tests"] for result in results)
    print(f"\n{total} tests in {time.monotonic() - started:.0f} s, {len(problems)} failed or broke")
    return 1 if problems or unfinished or any(result["code"] != 0 for result in results) else 0


if __name__ == "__main__":
    sys.exit(main())
