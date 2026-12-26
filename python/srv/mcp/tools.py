# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""The primary tools of the MCP interface and what every tool shares: its context, its result and its limits.

A primary tool is shaped after a task.
It calls one or more API routes as the caller and trims their answers to what an agent needs.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from .caller import Answer, Caller, call_api

# Claude Code keeps a text result of more than 50,000 characters out of the conversation.
RESULT_LIMIT = 40_000
READ, WRITE, DESTRUCTIVE = "read", "write", "destructive"

VIEW_PROPERTIES: dict[str, Any] = {
    "view": {
        "type": "string",
        "enum": ["compact", "full"],
        "description": "compact (default) keeps what an agent usually needs; full returns the API's whole answer.",
    },
    "fields": {
        "type": "array",
        "items": {"type": "string"},
        "description": "Dot paths to keep in each item, such as name or last_run.state. Leave out for all fields.",
    },
}


class ToolFailure(Exception):
    """An error the agent can act on: the API's code and message, and what to correct."""

    def __init__(self, code: str, message: str, hint: str | None = None, issues: Any = None) -> None:
        super().__init__(message)
        self.code, self.message, self.hint, self.issues = code, message, hint, issues

    def payload(self) -> dict[str, Any]:
        body = {"code": self.code, "message": self.message}
        if self.hint:
            body["hint"] = self.hint
        if self.issues:
            body["issues"] = self.issues
        return {"error": body}


@dataclass
class Context:
    """What a tool works with: the application, the caller and the functions the caller holds."""

    app: Any
    caller: Caller
    functions: frozenset[str]
    tool: str
    operation: str | None = None

    def holds(self, function_id: str) -> bool:
        return function_id in self.functions

    async def ask(self, method: str, path: str, *, query: dict[str, Any] | None = None, body: Any = None) -> Answer:
        return await call_api(
            self.app,
            self.caller,
            method,
            path,
            query=query,
            body=body,
            tool=self.tool,
            operation=self.operation,
            functions=self.functions,
        )

    async def get(self, path: str, **query: Any) -> Any:
        answer = await self.ask("GET", path, query=query)
        if not answer.ok:
            raise ToolFailure(**answer.error)
        return answer.body


@dataclass(frozen=True)
class Tool:
    name: str
    title: str
    description: str
    function: str
    properties: dict[str, Any]
    run: Callable[[Context, dict[str, Any]], Awaitable[tuple[Any, str]]]
    required: tuple[str, ...] = ()
    tier: str = READ
    shaped: bool = True

    def definition(self) -> dict[str, Any]:
        """The tool as tools/list names it."""
        properties = {**self.properties, **(VIEW_PROPERTIES if self.shaped else {})}
        return {
            "name": self.name,
            "title": self.title,
            "description": f"{self.description} Permission: {self.function}.",
            "inputSchema": {
                "type": "object",
                "properties": properties,
                "required": list(self.required),
                "additionalProperties": False,
            },
            "annotations": {
                "title": self.title,
                "readOnlyHint": self.tier == READ,
                "destructiveHint": self.tier == DESTRUCTIVE,
                "openWorldHint": False,
            },
        }


def keep(item: Any, names: tuple[str, ...]) -> Any:
    return (
        {name: item.get(name) for name in names if item.get(name) not in (None, [], {})}
        if isinstance(item, dict)
        else item
    )


def _at(item: Any, path: list[str]) -> Any:
    if not path:
        return item
    if isinstance(item, list):
        return [_at(entry, path) for entry in item]
    if not isinstance(item, dict) or path[0] not in item:
        return None
    return _at(item[path[0]], path[1:])


def only_fields(result: Any, fields: list[str]) -> Any:
    """The result with nothing but the dot paths asked for, in each item of its list when it has one."""

    def trim(item: Any) -> Any:
        if not isinstance(item, dict):
            return item
        return {path: value for path in fields if (value := _at(item, path.split("."))) is not None}

    if isinstance(result, dict) and isinstance(result.get("items"), list):
        return {**result, "items": [trim(item) for item in result["items"]]}
    if isinstance(result, list):
        return [trim(item) for item in result]
    return trim(result)


def bounded(result: Any) -> tuple[Any, bool]:
    """The result within the size limit: a list loses items from its end until it fits."""
    if len(json.dumps(result, default=str)) <= RESULT_LIMIT:
        return result, False
    if isinstance(result, dict) and isinstance(result.get("items"), list):
        items = list(result["items"])
        while items and len(json.dumps({**result, "items": items}, default=str)) > RESULT_LIMIT - 200:
            items = items[: max(len(items) * 3 // 4, len(items) - 50) if len(items) > 4 else len(items) - 1]
        hint = "Ask for fewer items with limit, or for fewer fields with fields."
        return {**result, "items": items, "returned": len(items), "truncated": True, "hint": hint}, True
    text = json.dumps(result, default=str)
    hint = "Ask for fewer fields with fields."
    return {"truncated": True, "hint": hint, "text": text[: RESULT_LIMIT - 200]}, True


def paging(body: dict[str, Any], count: int) -> dict[str, Any]:
    total = body.get("total")
    offset = int(body.get("offset") or 0)
    return {"total": total, "offset": offset, "returned": count, "has_more": bool(body.get("has_next"))}


def _since(hours: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()


def _run_line(session: dict[str, Any]) -> dict[str, Any]:
    job = session.get("job") or {}
    line = {
        "id": session.get("id"),
        "state": session.get("state"),
        "type": session.get("type"),
        "job": job.get("name") if isinstance(job, dict) else job,
        "vm": session.get("vm_name"),
        "started_at": session.get("started_at"),
        "finished_at": session.get("finished_at"),
        "backup_type": session.get("resolved_backup_type"),
        "progress": session.get("progress") if session.get("state") in ("running", "queued") else None,
        "message": session.get("message"),
        "errors": [entry.get("message") for entry in session.get("errors") or []],
        "warnings": [entry.get("message") for entry in session.get("warnings") or []],
    }
    return {name: value for name, value in line.items() if value not in (None, [], {})}


async def get_status(ctx: Context, args: dict[str, Any]) -> tuple[Any, str]:
    hours = float(args.get("since_hours") or 24)
    result: dict[str, Any] = {}
    if ctx.holds("system.view"):
        version = await ctx.get("/api/v1/system/version")
        health = await ctx.get("/api/v1/system/health")
        clock = await ctx.get("/api/v1/system/clock")
        result["server"] = {"product": version.get("product"), "version": version.get("version")}
        unwell = {name: state for name, state in (health.get("components") or {}).items() if state != "ok"}
        result["health"] = {"status": health.get("status"), "not_ok": unwell, "counts": health.get("counts")}
        result["clock"] = keep(clock, ("server_time", "timezone", "utc_offset", "blocked", "message"))
    if ctx.holds("session.view"):
        body = await ctx.get("/api/v1/sessions", since=_since(hours), limit=200)
        runs = body.get("items") or []
        counts: dict[str, int] = {}
        for run in runs:
            counts[run.get("state") or "unknown"] = counts.get(run.get("state") or "unknown", 0) + 1
        result["runs"] = {
            "since_hours": hours,
            "total": body.get("total"),
            "by_state": counts,
            "failed": [_run_line(run) for run in runs if run.get("state") == "failed"][:20],
            "with_warnings": [_run_line(run) for run in runs if run.get("state") != "failed" and run.get("warnings")][
                :20
            ],
            "active": [_run_line(run) for run in runs if run.get("state") in ("running", "queued")][:20],
        }
    if ctx.holds("repository.view"):
        body = await ctx.get("/api/v1/repositories")
        low = []
        for item in body.get("items") or []:
            capacity, free = item.get("capacity_bytes"), item.get("free_bytes")
            if capacity and free is not None and free / capacity < 0.1:
                low.append(
                    {"name": item.get("name"), "free_percent": round(100 * free / capacity, 1), "free_bytes": free}
                )
        unavailable = [item.get("name") for item in body.get("items") or [] if item.get("status") != "available"]
        result["repositories"] = {
            "count": len(body.get("items") or []),
            "low_on_space": low,
            "unavailable": unavailable,
        }
    runs = result.get("runs") or {}
    failed, warned = len(runs.get("failed") or []), len(runs.get("with_warnings") or [])
    health = (result.get("health") or {}).get("status", "unknown")
    summary = f"Health {health}; {failed} failed and {warned} warning runs in the last {hours:g} hours."
    return result, summary


async def list_jobs(ctx: Context, args: dict[str, Any]) -> tuple[Any, str]:
    body = await ctx.get("/api/v1/jobs")
    items = body.get("items") or []
    if args.get("view") == "full":
        return {"items": items}, f"{len(items)} jobs."
    lines = []
    for job in items:
        last = job.get("last_run") or {}
        line = {
            "id": job.get("id"),
            "name": job.get("name"),
            "type": job.get("job_type"),
            "enabled": job.get("enabled"),
            "schedule": job.get("schedule_summary"),
            "next_run_at": job.get("next_run_at"),
            "vms": job.get("vm_names"),
            "inventory": (job.get("inventory") or {}).get("name"),
            "repository": (job.get("repository") or {}).get("name"),
            "retention_days": job.get("retention_days"),
            "last_run": keep(last, ("state", "status", "result", "started_at", "finished_at", "message")),
            "active_sessions": job.get("active_session_count") or None,
            "scheduler_error": job.get("last_scheduler_error"),
        }
        lines.append({name: value for name, value in line.items() if value not in (None, [], {})})
    return {"items": lines}, f"{len(lines)} jobs."


async def list_sessions(ctx: Context, args: dict[str, Any]) -> tuple[Any, str]:
    limit = min(int(args.get("limit") or 50), 200)
    query = {"job": args.get("job"), "type": args.get("type"), "limit": limit, "offset": int(args.get("offset") or 0)}
    if args.get("since_hours"):
        query["since"] = _since(float(args["since_hours"]))
    body = await ctx.get("/api/v1/sessions", **query)
    items = body.get("items") or []
    wanted = args.get("state")
    if wanted == "warning":
        items = [item for item in items if item.get("state") != "failed" and item.get("warnings")]
    elif wanted:
        items = [item for item in items if item.get("state") == wanted]
    shown = items if args.get("view") == "full" else [_run_line(item) for item in items]
    return {"items": shown, **paging(body, len(shown))}, f"{len(shown)} runs of {body.get('total')}."


async def get_session_log(ctx: Context, args: dict[str, Any]) -> tuple[Any, str]:
    body = await ctx.get(f"/api/v1/sessions/{args['session_id']}/log")
    lines = body.get("logs") or []
    if args.get("problems_only"):
        lines = [line for line in lines if str(line.get("level")).lower() in ("warning", "error", "critical")]
    tail = min(int(args.get("tail") or 200), 1000)
    shown = lines[-tail:]
    result = {"session_id": body.get("id"), "lines": len(lines), "returned": len(shown), "items": shown}
    return result, f"{len(shown)} of {len(lines)} log lines."


async def list_repositories(ctx: Context, args: dict[str, Any]) -> tuple[Any, str]:
    body = await ctx.get("/api/v1/repositories")
    items = body.get("items") or []
    if args.get("view") == "full":
        return {"items": items}, f"{len(items)} repositories."
    lines = []
    for item in items:
        line = keep(item, ("id", "name", "type", "status", "location", "capacity_bytes", "used_bytes", "free_bytes"))
        line.update(keep(item, ("immutability", "jobs_count", "backup_chain_count", "restore_point_count", "warnings")))
        line["last_verify"] = keep(item.get("last_verify") or {}, ("checked_at", "status", "message"))
        lines.append(line)
    return {"items": lines}, f"{len(lines)} repositories."


PRIMARY_TOOLS: tuple[Tool, ...] = (
    Tool(
        "get_status",
        "Server status",
        "Is all well with the backup server: health, clock, failed and warning runs since a time, runs in progress and "
        "repositories low on space. Start here for questions such as how are the backups or what failed last night.",
        "dashboard.view",
        {"since_hours": {"type": "number", "description": "How far back to count runs, in hours. Default 24."}},
        get_status,
        shaped=False,
    ),
    Tool(
        "list_jobs",
        "Backup jobs",
        "The jobs of every type with their VMs, repository, schedule, next run and the result of the last run.",
        "job.view",
        {},
        list_jobs,
    ),
    Tool(
        "list_sessions",
        "Runs",
        "The runs (sessions) of jobs: backups, restores and verifications, newest first, by job, type, state and time.",
        "session.view",
        {
            "job": {"type": "string", "description": "A job's name or ID."},
            "type": {"type": "string", "description": "The kind of run, such as backup, restore or verify."},
            "state": {"type": "string", "enum": ["completed", "failed", "running", "queued", "warning"]},
            "since_hours": {"type": "number", "description": "Only runs that started within this many hours."},
            "limit": {"type": "integer", "description": "At most this many runs, 50 by default and 200 at most."},
            "offset": {"type": "integer", "description": "Skip this many runs, to page through a long list."},
        },
        list_sessions,
    ),
    Tool(
        "get_session_log",
        "Log of a run",
        "The log of one run: its last lines, or only its warnings and errors. Use it to find out why a run failed.",
        "session.view",
        {
            "session_id": {"type": "string", "description": "The run's ID, as list_sessions and get_status give it."},
            "tail": {"type": "integer", "description": "The last lines to return, 200 by default."},
            "problems_only": {"type": "boolean", "description": "Only warnings and errors."},
        },
        get_session_log,
        required=("session_id",),
        shaped=False,
    ),
    Tool(
        "list_repositories",
        "Repositories",
        "The backup repositories with their type, state, capacity, free space, immutability and what they hold.",
        "repository.view",
        {},
        list_repositories,
    ),
)
