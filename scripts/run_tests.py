#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""Runs the unit tests in several processes at once, one test folder per process, and sums up what they found.

Usage, from the checkout's root: .venv/bin/python scripts/run_tests.py [--jobs N] [--logs FOLDER] [--junit-xml FILE]
[FOLDER ...]

The folders are python/tests/cli, python/tests/manual and each folder of python/tests/srv, the ones that took longest
first. Each runs with a temporary folder of its own under the system's, so no test writes beside the files of another.
The log of each folder stays in the log folder, and the run ends with every failure and error and the totals.
It exits 1 when a test failed or a folder did not finish. --junit-xml writes the result of every test to FILE as JUnit
XML too. A FOLDER that holds test folders, such as srv, runs as those folders, at once as the others do.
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
import unittest
import xml.etree.ElementTree as ET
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
_HOLDER = re.compile(r"^(\w+) \((.+)\)$")
_NOT_XML = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")


def test_folders() -> list[str]:
    """Every folder under python/tests that holds test files, as a path relative to it."""
    found = []
    for folder in sorted([TESTS / "cli", TESTS / "manual", *(TESTS / "srv").iterdir()]):
        if folder.is_dir() and (folder / "__init__.py").is_file() and any(folder.rglob("test_*.py")):
            found.append(folder.relative_to(TESTS).as_posix())
    return sorted(found, key=lambda name: (SLOW_FIRST.index(name) if name in SLOW_FIRST else len(SLOW_FIRST), name))


def chosen_folders(names: list[str]) -> list[str]:
    every = test_folders()
    wanted = [name.strip("/") for name in names]
    chosen = [folder for folder in every if any(folder == name or folder.startswith(f"{name}/") for name in wanted)]
    return chosen + [name for name in wanted if not any(folder == name or folder.startswith(f"{name}/") for folder in every)]


class RecordingResult(unittest.TextTestResult):
    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.records: list[dict] = []
        self._mark = time.monotonic()

    def startTest(self, test: unittest.TestCase) -> None:
        self._mark = time.monotonic()
        super().startTest(test)

    def _record(self, test: unittest.TestCase, outcome: str, err=None, message: str = "") -> None:
        case = getattr(test, "test_case", test)
        classname, _, name = case.id().rpartition(".")
        holder = _HOLDER.match(case.id())
        if holder:
            name, classname = holder.groups()
        elif type(case).__name__ == "_FailedTest":
            classname, _, name = case._testMethodName.rpartition(".")
        if case is not test:
            name = test.id()[len(case.id()) - len(name) :]
        now = time.monotonic()
        record = {"classname": classname, "name": name, "seconds": now - self._mark, "outcome": outcome}
        self._mark = now
        if err is not None:
            record["type"] = err[0].__name__
            record["message"] = (str(err[1]).splitlines() or [""])[0]
            record["text"] = self._exc_info_to_string(err, test)
        elif message:
            record["message"] = record["text"] = message
        self.records.append(record)

    def addSuccess(self, test: unittest.TestCase) -> None:
        super().addSuccess(test)
        self._record(test, "passed")

    def addFailure(self, test: unittest.TestCase, err) -> None:
        super().addFailure(test, err)
        self._record(test, "failure", err)

    def addError(self, test: unittest.TestCase, err) -> None:
        super().addError(test, err)
        self._record(test, "error", err)

    def addSubTest(self, test: unittest.TestCase, subtest: unittest.TestCase, err) -> None:
        super().addSubTest(test, subtest, err)
        if err is not None:
            self._record(subtest, "failure" if issubclass(err[0], test.failureException) else "error", err)

    def addSkip(self, test: unittest.TestCase, reason: str) -> None:
        super().addSkip(test, reason)
        self._record(test, "skipped", message=reason)

    def addExpectedFailure(self, test: unittest.TestCase, err) -> None:
        super().addExpectedFailure(test, err)
        self._record(test, "passed")

    def addUnexpectedSuccess(self, test: unittest.TestCase) -> None:
        super().addUnexpectedSuccess(test)
        self._record(test, "failure", message="the test passed although it is marked as an expected failure")


def _clean(text: str) -> str:
    return _NOT_XML.sub("?", text)


def junit_suite(name: str, records: list[dict]) -> ET.Element:
    counts = {kind: sum(record["outcome"] == kind for record in records) for kind in ("failure", "error", "skipped")}
    suite = ET.Element(
        "testsuite",
        name=name,
        tests=str(len(records)),
        failures=str(counts["failure"]),
        errors=str(counts["error"]),
        skipped=str(counts["skipped"]),
        time=f"{sum(record['seconds'] for record in records):.3f}",
    )
    for record in records:
        case = ET.SubElement(suite, "testcase", classname=record["classname"], name=_clean(record["name"]))
        case.set("time", f"{record['seconds']:.3f}")
        if record["outcome"] != "passed":
            detail = ET.SubElement(case, record["outcome"], message=_clean(record.get("message", "")))
            if record["outcome"] != "skipped":
                detail.set("type", record.get("type", record["outcome"]))
                detail.text = _clean(record.get("text", ""))
    return suite


def run_one_folder(folder: str, xml_file: Path) -> int:
    sys.path[0] = str(ROOT)
    os.chdir(ROOT)
    suite = unittest.defaultTestLoader.discover(f"python/tests/{folder}", top_level_dir=".")
    runner = unittest.TextTestRunner(resultclass=RecordingResult, warnings=None if sys.warnoptions else "default")
    result = runner.run(suite)
    tree = ET.ElementTree(junit_suite(folder, result.records))
    ET.indent(tree)
    tree.write(xml_file, encoding="utf-8", xml_declaration=True)
    if result.testsRun == 0 and not result.skipped:
        return 5
    return 0 if result.wasSuccessful() else 1


def write_junit(results: list[dict], path: Path) -> None:
    root = ET.Element("testsuites")
    for result in sorted(results, key=lambda result: result["folder"]):
        xml_file = result["xml"]
        message = f"{result['folder']} did not finish ({result['code']}): see {result['log']}"
        if result["code"] in (0, 1) and result["outcome"] != "no result" and xml_file and xml_file.is_file():
            try:
                root.append(ET.parse(xml_file).getroot())
                continue
            except ET.ParseError as exc:
                message = f"the JUnit XML of {result['folder']} cannot be read ({exc}): see {result['log']}"
        unfinished = {"classname": result["folder"], "name": "run", "seconds": result["seconds"], "outcome": "error"}
        root.append(junit_suite(result["folder"], [{**unfinished, "message": message}]))
    for key in ("tests", "failures", "errors", "skipped"):
        root.set(key, str(sum(int(suite.get(key, "0")) for suite in root)))
    root.set("time", f"{sum(float(suite.get('time', '0')) for suite in root):.3f}")
    tree = ET.ElementTree(root)
    ET.indent(tree)
    path.parent.mkdir(parents=True, exist_ok=True)
    tree.write(path, encoding="utf-8", xml_declaration=True)


def run_folder(folder: str, logs: Path, junit: bool = False) -> dict:
    log = logs / (folder.replace("/", "-") + ".log")
    xml_file = logs / (folder.replace("/", "-") + ".xml") if junit else None
    command = [sys.executable, "-m", "unittest", "discover", "-s", f"python/tests/{folder}", "-t", "."]
    if xml_file:
        command = [sys.executable, str(Path(__file__).resolve()), "--one-folder", folder, "--folder-xml", str(xml_file)]
    if xml_file:
        xml_file.unlink(missing_ok=True)
    temporary = tempfile.mkdtemp(prefix=f"abr-tests-{folder.replace('/', '-')}.")
    started = time.monotonic()
    try:
        with log.open("w", encoding="utf-8") as output:
            completed = subprocess.run(
                command,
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
        "xml": xml_file,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--jobs", type=int, default=min(4, os.cpu_count() or 1), help="folders run at once")
    parser.add_argument("--logs", type=Path, help="where the log of each folder goes (default: a new temporary one)")
    parser.add_argument("--junit-xml", type=Path, help="also write the result of every test to this file as JUnit XML")
    parser.add_argument("--one-folder", help=argparse.SUPPRESS)
    parser.add_argument("--folder-xml", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("folders", nargs="*", help="folders under python/tests to run, srv for each folder under it (default: all)")
    options = parser.parse_args()
    if options.one_folder:
        return run_one_folder(options.one_folder, options.folder_xml)

    folders = chosen_folders(options.folders) if options.folders else test_folders()
    logs = options.logs or Path(tempfile.mkdtemp(prefix="abr-test-logs."))
    logs.mkdir(parents=True, exist_ok=True)
    print(f"{len(folders)} folder(s), {options.jobs} at a time, logs in {logs}", flush=True)

    started = time.monotonic()
    results = []
    with ThreadPoolExecutor(max_workers=max(1, options.jobs)) as pool:
        junit = bool(options.junit_xml)
        for future in as_completed([pool.submit(run_folder, folder, logs, junit) for folder in folders]):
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
    if options.junit_xml:
        write_junit(results, options.junit_xml)
        print(f"\nJUnit XML in {options.junit_xml}")
    total = sum(result["tests"] for result in results)
    print(f"\n{total} tests in {time.monotonic() - started:.0f} s, {len(problems)} failed or broke")
    return 1 if problems or unfinished or any(result["code"] != 0 for result in results) else 0


if __name__ == "__main__":
    sys.exit(main())
