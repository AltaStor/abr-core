# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""The operation catalog: the API's routes that are not primary tools, each offered under a name.

The catalog is built from the OpenAPI document, which names the function of every route.
An agent finds an operation with discover and runs it with the execute tool of the operation's tier.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Any

from python.srv.services import rbac

from .caller import api_path
from .tools import READ, VIEW_PROPERTIES, Context, Tool, ToolFailure

LOGGER = logging.getLogger(__name__)
FUNCTION_ID_KEY = "x-function-id"
API_PREFIX = "/api/v1"

# Routes a primary tool passes on unchanged.
PRIMARY_ROUTES = frozenset({("GET", "/jobs"), ("GET", "/repositories"), ("GET", "/sessions/{session_id}/log")})
# File-level restore opens a restore point, so its routes wait for the release with the operate tools.
LATER_PREFIXES = ("/restore/files",)

# Names that the route's summary does not give well enough.
NAMES = {
    ("GET", "/auth/me"): "whoami",
    ("GET", "/audit"): "search_audit",
    ("GET", "/system/clock"): "get_system_clock",
    ("GET", "/system/health"): "get_system_health",
    ("GET", "/system/info"): "get_system_info",
    ("GET", "/system/version"): "get_system_version",
    ("GET", "/system/logs"): "get_system_log",
    ("GET", "/notifications/email/deliveries"): "list_email_deliveries",
    ("GET", "/notifications/events"): "list_notification_events",
    ("GET", "/notifications/messaging"): "list_messaging_platforms",
    ("GET", "/notifications/{platform}"): "get_messaging_platform",
    ("GET", "/restore/points"): "list_restore_points",
    ("GET", "/restore/vms/{vm_id}/points"): "list_vm_restore_points",
    ("GET", "/restore/vms"): "list_restorable_vms",
    ("GET", "/restore/context"): "get_restore_options",
}

# Words that the route's description should hold and does not yet: the spike's stand-in for better descriptions.
KEYWORDS = {
    "search_audit": "who did what and when: changes, changed, created, deleted, started, stopped, sign-in, activity, actions",
    "get_tls_certificate": "expiry, expires, valid until, issuer, self-signed",
    "list_users": "accounts, administrators, enabled, disabled, two-factor sign-in, TOTP",
    "list_roles": "permissions, rights, custom roles",
    "list_backups": "backup chains, size, encryption, immutability",
    "list_restore_points": "recovery points, last backup of a VM, restorable",
    "list_inventory_vm_tree": "virtual machines, VMs, hosts, clusters, find a VM",
    "list_email_deliveries": "sent, delivered, failed e-mail notifications",
    "list_platform_deliveries": "sent, delivered, failed messages to Telegram, Slack, Discord, ntfy",
    "get_recycle_bin_settings": "deleted backups, how long they are kept",
    "get_history_settings": "how long session history and audit records are kept",
    "get_system_log": "server log lines, errors, warnings, traceback",
}

# Words an agent may use for what the API calls otherwise.
SYNONYMS = {
    "account": "user",
    "permission": "role",
    "right": "role",
    "certificate": "tls",
    "cert": "tls",
    "https": "tls",
    "alert": "notification",
    "mail": "email",
    "smtp": "email",
    "trash": "recycle",
    "deleted": "recycle",
    "hypervisor": "inventory",
    "host": "inventory",
    "vcenter": "vsphere",
    "share": "shares",
    "smb": "shares",
    "event": "audit",
    "who": "audit",
    "point": "restore",
    "configuration": "settings",
    "config": "settings",
    "retention": "history",
}
STOP_WORDS = frozenset(
    "a an and are as at be by do does for from get have how i in is it list me my of on or show the to what when where which with".split()
)


def _words(text: str) -> list[str]:
    """The words of a text for matching: lower case, no plural ending, synonyms folded."""
    found = []
    for word in re.findall(r"[a-z0-9]+", text.lower()):
        if len(word) > 3 and word.endswith("ies"):
            word = word[:-3] + "y"
        elif len(word) > 3 and word.endswith("s") and not word.endswith("ss"):
            word = word[:-1]
        found.append(SYNONYMS.get(word, word))
    return found


@dataclass(frozen=True)
class Operation:
    name: str
    summary: str
    description: str
    method: str
    path: str
    function: str
    tier: str
    properties: dict[str, Any]
    required: tuple[str, ...]
    path_parameters: tuple[str, ...]
    query_parameters: tuple[str, ...]

    def input_schema(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": self.properties,
            "required": list(self.required),
            "additionalProperties": False,
        }

    def card(self) -> dict[str, Any]:
        """What discover tells an agent about the operation."""
        return {
            "name": self.name,
            "summary": self.summary,
            "description": self.description,
            "tier": self.tier,
            "run_with": f"execute_{self.tier}",
            "permission": self.function,
            "arguments": self.input_schema(),
        }

    def as_tool(self) -> dict[str, Any]:
        """The operation as a tool of its own, for the flat list."""
        return {
            "name": self.name,
            "title": self.summary,
            "description": f"{self.description} Permission: {self.function}.",
            "inputSchema": {**self.input_schema(), "properties": {**self.properties, **VIEW_PROPERTIES}},
            "annotations": {"title": self.summary, "readOnlyHint": self.tier == READ, "openWorldHint": False},
        }

    def match_words(self) -> dict[str, list[str]]:
        return {
            "name": _words(self.name.replace("_", " ")),
            "path": _words(re.sub(r"\{[^}]*\}", " ", self.path).replace("/", " ").replace("-", " ")),
            "function": _words(self.function.replace(".", " ").replace("_", " ")),
            "text": _words(self.summary + " " + self.description + " " + KEYWORDS.get(self.name, "")),
        }


def _tier(category: str) -> str | None:
    return {rbac.READ: READ, rbac.OPERATE: "write", rbac.CONFIGURE: "write", rbac.DESTRUCTIVE: "destructive"}.get(
        category
    )


def _parameter_schema(parameter: dict[str, Any]) -> dict[str, Any]:
    schema = dict(parameter.get("schema") or {})
    options = [option for option in schema.pop("anyOf", []) if option.get("type") != "null"]
    if len(options) == 1:
        schema = {**options[0], **schema}
    elif options:
        schema["anyOf"] = options
    schema.pop("title", None)
    if parameter.get("description"):
        schema["description"] = parameter["description"]
    return schema or {"type": "string"}


def build_operations(openapi: dict[str, Any], tiers: tuple[str, ...] = (READ,)) -> dict[str, Operation]:
    """The operations of the catalog, by name, from the application's OpenAPI document."""
    operations: dict[str, Operation] = {}
    for full_path, methods in openapi.get("paths", {}).items():
        if not full_path.startswith(API_PREFIX):
            continue
        path = full_path[len(API_PREFIX) :]
        for method, spec in methods.items():
            function = rbac.FUNCTIONS_BY_ID.get(spec.get(FUNCTION_ID_KEY) or "")
            key = (method.upper(), path)
            if function is None or _tier(function.category) not in tiers:
                continue
            if key in PRIMARY_ROUTES or path.startswith(LATER_PREFIXES):
                continue
            summary = str(spec.get("summary") or key[1])
            name = NAMES.get(key) or re.sub(r"[^a-z0-9]+", "_", summary.lower()).strip("_")
            properties, required, in_path, in_query = {}, [], [], []
            for parameter in spec.get("parameters") or []:
                if parameter.get("in") not in ("path", "query"):
                    continue
                properties[parameter["name"]] = _parameter_schema(parameter)
                (in_path if parameter["in"] == "path" else in_query).append(parameter["name"])
                if parameter.get("required") or parameter["in"] == "path":
                    required.append(parameter["name"])
            # The route's description starts with the note on its function, which the card names by itself.
            description = re.sub(r"^Function `[^`]+`: ", "", str(spec.get("description") or summary)).strip()
            description = re.sub(r"\s+", " ", description)
            if name in operations:
                raise ValueError(f"Two routes ask for the operation name {name}: give one of them a name of its own")
            operations[name] = Operation(
                name,
                summary,
                description,
                key[0],
                full_path,
                function.id,
                _tier(function.category) or READ,
                properties,
                tuple(required),
                tuple(in_path),
                tuple(in_query),
            )
    return dict(sorted(operations.items()))


class Catalog:
    def __init__(self, openapi: dict[str, Any]) -> None:
        self.operations = build_operations(openapi)
        self._words = {name: operation.match_words() for name, operation in self.operations.items()}
        self.misses: list[str] = []

    def allowed(self, functions: frozenset[str]) -> list[Operation]:
        return [operation for operation in self.operations.values() if operation.function in functions]

    def search(self, query: str, functions: frozenset[str]) -> list[tuple[float, Operation]]:
        wanted = [word for word in _words(query) if word not in STOP_WORDS]
        scored = []
        for operation in self.allowed(functions):
            words = self._words[operation.name]
            score = 0.0
            for word in wanted:
                if word in words["name"]:
                    score += 3
                elif word in words["path"] or word in words["function"]:
                    score += 2
                elif word in words["text"]:
                    score += 1
            # One word that only the description holds is too weak a match, unless the agent gave no other word.
            if score >= 2 or (score and len(wanted) == 1):
                # A get of one object needs an ID the agent often lacks, so a list wins a tie.
                scored.append((score + (0.5 if operation.name.startswith("list_") else 0), operation))
        return sorted(scored, key=lambda pair: (-pair[0], pair[1].name))

    async def discover(self, ctx: Context, args: dict[str, Any]) -> tuple[Any, str]:
        query = str(args.get("query") or "").strip()
        found = self.search(query, ctx.functions)
        if not found:
            self.misses.append(query)
            LOGGER.info("MCP discover found nothing for %r", query)
            hint = "No operation matched. Try other words for the object (user, role, certificate, notification, restore point), or say that this server offers no such operation."
            return {"results": [], "hint": hint}, "No operation matched."
        top = [operation.card() for _, operation in found[:5]]
        more = [{"name": operation.name, "summary": operation.summary} for _, operation in found[5:12]]
        result = {"results": top, **({"more": more} if more else {})}
        return result, f"{len(top)} operations match; the first is {top[0]['name']}."

    async def execute(self, ctx: Context, args: dict[str, Any], tier: str) -> tuple[Any, str]:
        name = str(args.get("name") or "")
        operation = self.operations.get(name)
        if operation is None or operation.function not in ctx.functions:
            near = [found.name for _, found in self.search(name.replace("_", " "), ctx.functions)[:5]]
            hint = f"Call discover first. Close names: {', '.join(near)}." if near else "Call discover first."
            raise ToolFailure("unknown_operation", f"There is no operation {name!r} that you may run.", hint)
        if operation.tier != tier:
            raise ToolFailure(
                "wrong_tier", f"{name} is a {operation.tier} operation.", f"Run it with execute_{operation.tier}."
            )
        given = dict(args.get("arguments") or {})
        unknown = sorted(set(given) - set(operation.properties))
        missing = [required for required in operation.required if given.get(required) in (None, "")]
        if unknown or missing:
            problems = ([f"unknown: {', '.join(unknown)}"] if unknown else []) + (
                [f"missing: {', '.join(missing)}"] if missing else []
            )
            allowed = ", ".join(operation.properties) or "none"
            raise ToolFailure("invalid_arguments", f"{name}: {'; '.join(problems)}.", f"Its arguments are: {allowed}.")
        ctx.operation = name
        path = api_path(operation.path, {key: given[key] for key in operation.path_parameters})
        query = {key: given.get(key) for key in operation.query_parameters}
        answer = await ctx.ask(operation.method, path, query=query)
        if not answer.ok:
            raise ToolFailure(**answer.error)
        return answer.body, f"{name} answered."

    def tools(self) -> tuple[Tool, ...]:
        """discover and the execute tool of the read tier."""

        async def run_read(ctx: Context, args: dict[str, Any]) -> tuple[Any, str]:
            return await self.execute(ctx, args, READ)

        return (
            Tool(
                "discover",
                "Find an operation",
                "Finds operations of the backup server that are not in your tool list: users and roles, notification "
                "settings and deliveries, the HTTPS certificate, backups and restore points, inventories and their VMs, "
                "the audit log, the server log and settings. Describe the goal in plain words. Returns up to five "
                "operations with their names and arguments, each to be run with the execute tool it names. Use a tool "
                "from your list when one fits, and discover only for what they do not cover.",
                "auth.whoami",
                {
                    "query": {
                        "type": "string",
                        "description": "What you want to do, such as list users or certificate expiry.",
                    }
                },
                self.discover,
                required=("query",),
                shaped=False,
            ),
            Tool(
                "execute_read",
                "Run a read operation",
                "Runs one read-only operation that discover returned, by its exact name. Never guess a name.",
                "auth.whoami",
                {
                    "name": {"type": "string", "description": "The operation's name, as discover gave it."},
                    "arguments": {
                        "type": "object",
                        "description": "The operation's arguments, as discover listed them.",
                    },
                },
                run_read,
                required=("name",),
            ),
        )


def compact(value: Any) -> Any:
    """A value without its empty parts: nulls, empty lists, empty objects and empty texts."""
    if isinstance(value, dict):
        kept = {key: compact(item) for key, item in value.items()}
        return {key: item for key, item in kept.items() if item not in (None, [], {}, "")}
    if isinstance(value, list):
        return [compact(item) for item in value]
    return value
