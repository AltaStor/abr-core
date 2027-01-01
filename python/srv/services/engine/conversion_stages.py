# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""The stages of a restore to another platform, as its session shows them."""

from __future__ import annotations

import contextlib
from typing import Any, Callable, Iterator, Mapping

from python.srv.core.utils import utc_now
from python.srv.services.engine import conversion_choices

RESTORE, ADAPTATION, FIRST_BOOT = "restore", "adapt", "first_boot"
PENDING, RUNNING, DONE, FAILED, STOPPED = "pending", "running", "done", "failed", "stopped"


def planned(choices: conversion_choices.Choices) -> list[dict[str, Any]]:
    return _pending(choices.mode, choices.wait_for_first_boot)


def _pending(mode: str, wait_for_first_boot: bool) -> list[dict[str, Any]]:
    names = [
        RESTORE,
        *([ADAPTATION] if mode == conversion_choices.ADAPT else []),
        *([FIRST_BOOT] if wait_for_first_boot else []),
    ]
    return [{"name": name, "state": PENDING, "started_at": None, "finished_at": None} for name in names]


def view(task: Mapping[str, Any], ended_as: str | None, ended_at: str | None) -> dict[str, Any]:
    """The choices of a session and its stages. ended_as is the state of a session that ended, None while it runs: the
    stage it ended in, also with the server, ends as the session did."""
    result = task.get("result")
    conversion = result.get("conversion") if isinstance(result, Mapping) else None
    stages = [dict(stage) for stage in (conversion or {}).get("stages") or []]
    for stage in stages:
        if ended_as is not None and stage["state"] == RUNNING:
            stage.update(state=FAILED if ended_as == "failed" else STOPPED, finished_at=ended_at)
    return {**task["parameters"]["conversion"], "stages": stages}


class Stages:
    """Reports the stages of a running session. A stage that raises is left running: the end of the session ends it."""

    def __init__(self, task: Mapping[str, Any], progress_callback: Callable[[dict[str, Any]], None] | None) -> None:
        conversion = task["parameters"]["conversion"]
        self._stages = _pending(conversion["mode"], conversion["wait_for_first_boot"])
        self._progress_callback = progress_callback

    @property
    def names(self) -> list[str]:
        return [stage["name"] for stage in self._stages]

    def _enter(self, stage: dict[str, Any], state: str, moment: str) -> None:
        stage.update({"state": state, moment: utc_now()})
        if self._progress_callback is not None:
            stages = [dict(item) for item in self._stages]
            self._progress_callback({"stage": stage["name"], "conversion": {"stages": stages}, "log_entry": False})

    @contextlib.contextmanager
    def run(self, name: str) -> Iterator[None]:
        stage = next(item for item in self._stages if item["name"] == name)
        self._enter(stage, RUNNING, "started_at")
        yield
        self._enter(stage, DONE, "finished_at")
