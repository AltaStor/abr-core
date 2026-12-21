#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)
#
# Runs the end-to-end test cases against the Hyper-V hosts and the backup server, see README.md:
#
#   run.py --list                    the cases and their tags
#   run.py --prepare-image           makes the test image, once
#   run.py --prepare-windows-image   makes the Windows one, once
#   run.py --clean                   removes VMs, jobs and files that an interrupted run left
#   run.py backup-chain disks        the cases named, or all cases of the tags named
#   run.py all                       every case
#
# Each case makes its own VMs and job and removes them at the end; --keep leaves them for a look.

import argparse
import fcntl
import json
import os
import sys
import time
import traceback

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import cases  # noqa: E402  (registers the cases)
from image import prepare_image  # noqa: E402
from lab import CheckFailed, Lab, Log  # noqa: E402
from testvm import clean_up  # noqa: E402
from windows import prepare_windows_image  # noqa: E402


def main():
    here = os.path.dirname(os.path.abspath(__file__))
    parser = argparse.ArgumentParser(description="End-to-end tests of AltaStor for Hyper-V")
    parser.add_argument("names", nargs="*", help="cases or tags to run; all runs every case")
    parser.add_argument("--config", default=os.environ.get("ABR_HV_E2E_CONFIG", os.path.join(here, "lab.json")))
    parser.add_argument("--list", action="store_true", help="list the cases")
    parser.add_argument("--prepare-image", action="store_true", help="make the test image")
    parser.add_argument("--prepare-windows-image", action="store_true", help="make the Windows test image")
    parser.add_argument("--force", action="store_true", help="with --prepare-...: make it again")
    parser.add_argument("--clean", action="store_true", help="remove what an interrupted run left")
    parser.add_argument("--keep", action="store_true", help="leave the VMs and the job of each case in place")
    args = parser.parse_args()

    if args.list:
        for case in cases.REGISTRY.values():
            print(f"{case.name:24} {' '.join(case.tags):20} {case.title}")
        return 0
    selected = cases.select(args.names)
    if not selected and not (args.prepare_image or args.prepare_windows_image or args.clean):
        parser.error("no case selected; see --list")

    with open(args.config, encoding="utf-8") as handle:
        results_root = json.load(handle).get("results") or os.path.join(here, "results")
    run_dir = os.path.join(results_root, time.strftime("%Y%m%d-%H%M%S") + f"-{os.getpid()}")
    os.makedirs(run_dir, exist_ok=True)
    log = Log(os.path.join(run_dir, "run.log"))
    lab = Lab(args.config, log)
    lab.keep = args.keep

    # The hosts are small and shared, and the cases use fixed names: one run at a time.
    lock = open(os.path.join(results_root, "run.lock"), "w", encoding="utf-8")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise SystemExit("another run of the tests is going on") from None

    if lab.forwarder and (selected or args.clean):
        lab.forwarder.open()
    if args.clean:
        clean_up(lab)
    if args.prepare_image:
        prepare_image(lab, force=args.force)
    if args.prepare_windows_image:
        prepare_windows_image(lab, force=args.force)
    return run_cases(lab, selected, run_dir) if selected else 0


def run_cases(lab, selected, run_dir):
    log = lab.log
    log(f"{len(selected)} case(s), log in {run_dir}")
    results = []
    for case in selected:
        log(f"=== {case.name}: {case.title}")
        started = time.monotonic()
        try:
            notes = case.run(lab) or []
            outcome, reason = "PASS", ""
        except CheckFailed as exc:
            outcome, reason, notes = "FAIL", str(exc), []
        except Exception as exc:  # noqa: BLE001  (a broken case must not stop the others)
            outcome, reason, notes = "ERROR", f"{type(exc).__name__}: {exc}", []
            log.detail(traceback.format_exc())
        minutes = (time.monotonic() - started) / 60
        around = [] if outcome == "PASS" else lab.surroundings()
        for line in around:
            log(f"  around the case: {line}")
        log(f"=== {case.name}: {outcome} in {minutes:.1f} min" + (f": {reason}" if reason else ""))
        results.append(
            {
                "case": case.name,
                "outcome": outcome,
                "minutes": round(minutes, 1),
                "reason": reason,
                "around": around,
                "notes": notes,
            }
        )
        with open(os.path.join(run_dir, "results.json"), "w", encoding="utf-8") as handle:
            json.dump(results, handle, indent=2)

    log("")
    for result in results:
        log(f"{result['outcome']:5} {result['case']:24} {result['minutes']:5.1f} min  {result['reason'][:150]}")
    failed = [result for result in results if result["outcome"] != "PASS"]
    log(f"{len(results) - len(failed)} of {len(results)} passed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
