# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)
#
# The test lab: the Hyper-V hosts reached over PowerShell remoting, the backup server reached through its abr CLI, the
# forwarder in front of the S3 storage, and the log of a test run. Secrets come from the environment only: HV_USER and
# HV_PASSWORD for the hosts, ABR_USER and ABR_PASSWORD for the backup server.

import json
import os
import shlex
import socket
import subprocess
import threading
import time

import requests
from pypsrp.client import Client
from pypsrp.exceptions import AuthenticationError, WinRMError, WinRMTransportError, WSManFaultError
from pypsrp.powershell import PowerShell, RunspacePool

ENDED = ("completed", "failed", "stopped", "canceled")


class LabError(Exception):
    pass


class CheckFailed(Exception):
    """A check of a test case did not hold."""


class Log:
    """Timestamped lines on the terminal and in the run's log file."""

    def __init__(self, path=None):
        self.file = open(path, "a", encoding="utf-8") if path else None
        self.lock = threading.Lock()

    def __call__(self, message):
        line = f"{time.strftime('%H:%M:%S')} {message}"
        with self.lock:
            print(line, flush=True)
            if self.file:
                self.file.write(line + "\n")
                self.file.flush()

    def detail(self, message):
        """A line for the log file only, such as a command's full output."""
        if self.file:
            with self.lock:
                for line in str(message).rstrip().splitlines():
                    self.file.write(f"{time.strftime('%H:%M:%S')}   | {line}\n")
                self.file.flush()


# Every script runs with $a, the arguments it was given, and answers with one JSON list of what it wrote to its output.
# A failure comes back as text of its own, because a command told to be silent about errors counts as one otherwise.
WRAPPER = """param($secret)
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
$a = ConvertFrom-Json '%s'
try { 'ABR-E2E-OK ' + (ConvertTo-Json -InputObject @(& {
%s
}) -Depth 6 -Compress) }
catch { 'ABR-E2E-ERROR ' + ($_.Exception.Message -replace '\\s+', ' ') + ' (line ' + $_.InvocationInfo.ScriptLineNumber + ')' }
"""


class Host:
    """A Hyper-V host, reached over WinRM with the account from HV_USER and HV_PASSWORD."""

    def __init__(self, name, address, log):
        self.name = name
        self.address = address
        self.log = log

    def client(self, timeout):
        user, password = os.environ.get("HV_USER"), os.environ.get("HV_PASSWORD")
        if not user or not password:
            raise LabError("Set HV_USER and HV_PASSWORD to an administrator of the Hyper-V hosts")
        ssl = os.environ.get("HV_SSL", "0") == "1"
        return Client(
            self.address,
            username=user,
            password=password,
            ssl=ssl,
            port=5986 if ssl else 5985,
            auth="ntlm",
            encryption="auto" if ssl else "always",
            cert_validation=False,
            operation_timeout=20,
            read_timeout=timeout,
        )

    def ps(self, script, timeout=900, quiet=False, secret=None, **args):
        """Runs a PowerShell script with its arguments in $a and returns the list of what it wrote to its output. What is
        secret comes in $secret, a parameter of the script, so that neither the script's text nor the run's log has it.
        """
        text = WRAPPER % (json.dumps(args).replace("'", "''"), script)
        try:
            with self.client(timeout) as client, RunspacePool(client.wsman) as pool:
                command = PowerShell(pool)
                command.add_script(text).add_parameter("secret", secret)
                output = "\n".join(str(line) for line in command.invoke())
        except AuthenticationError as exc:
            raise LabError(f"{self.name} refused the account of HV_USER: {exc}") from exc
        except (WinRMError, WinRMTransportError, WSManFaultError, requests.RequestException) as exc:
            raise LabError(f"{self.name} did not run a script over WinRM: {exc}") from exc
        if not quiet:
            self.log.detail(
                f"[{self.name}] PS {script.strip()[:600]}\nwith {json.dumps(args)[:400]}\n-> {output[-3000:]}"
            )
        answer = next((line for line in output.splitlines() if line.startswith("ABR-E2E-")), "")
        if answer.startswith("ABR-E2E-ERROR "):
            raise LabError(f"{self.name}: {answer[len('ABR-E2E-ERROR '):]}")
        if not answer:
            raise LabError(
                f"{self.name}: the script gave no answer: {output[-300:]} "
                f"{' '.join(str(error) for error in command.streams.error)[-500:]}"
            )
        return json.loads(answer[len("ABR-E2E-OK ") :])

    def put(self, local_path, remote_path):
        """Copies a file to the host over WinRM."""
        with self.client(3600) as client:
            client.copy(local_path, remote_path)

    def tool_runs(self, work_dir):
        """The abr-vhdx-tool processes that this backup server started on the host; others may run their own."""
        return self.ps(
            "Get-Process abr-vhdx-tool -ErrorAction SilentlyContinue | "
            '? { $_.Path -like "$($a.work_dir)\\*" } | % { [string]$_.Id }',
            work_dir=work_dir,
            quiet=True,
        )


class Abr:
    """The backup server, through its abr CLI with JSON output."""

    def __init__(self, cli, inventory, log):
        self.cli = cli
        self.inventory = inventory
        self.log = log

    def run(self, *args, env=None, check=True, timeout=1800):
        command = [self.cli, "--output", "json", *[str(a) for a in args]]
        full_env = dict(os.environ, **(env or {}))
        proc = subprocess.run(command, capture_output=True, text=True, env=full_env, timeout=timeout)
        if proc.returncode != 0 and "Not authenticated" in proc.stdout + proc.stderr and args[:1] != ("auth",):
            self.login()
            proc = subprocess.run(command, capture_output=True, text=True, env=full_env, timeout=timeout)
        self.log.detail(
            f"$ abr {' '.join(shlex.quote(str(a)) for a in args)}\n-> {proc.returncode}\n"
            f"{proc.stdout[-4000:]}\n{_cli_errors(proc.stderr)[-2000:]}"
        )
        if check and proc.returncode != 0:
            raise LabError(
                f"abr {' '.join(map(str, args[:3]))} failed ({proc.returncode}): "
                f"{(_cli_errors(proc.stderr) or proc.stdout).strip()[-800:]}"
            )
        text = proc.stdout.strip()
        try:
            data = json.loads(text) if text else {}
        except ValueError:
            data = {"text": text}
        if isinstance(data, dict):
            data.setdefault("returncode", proc.returncode)
            data.setdefault("stderr", _cli_errors(proc.stderr))
        return data

    def login(self):
        """Signs in again when the CLI's session ran out, as ABR_USER with ABR_PASSWORD."""
        if not os.environ.get("ABR_PASSWORD"):
            raise LabError("the abr CLI is signed out; set ABR_USER and ABR_PASSWORD to sign in again")
        proc = subprocess.run(
            [self.cli, "auth", "login", "--name", os.environ.get("ABR_USER", "admin")],
            capture_output=True,
            text=True,
            timeout=120,
        )
        if proc.returncode != 0:
            raise LabError(f"abr auth login failed: {_cli_errors(proc.stderr)[-500:]}")

    def items(self, *args):
        data = self.run(*args)
        return data.get("items", []) if isinstance(data, dict) else data

    # Jobs

    def job(self, name):
        return next((job for job in self.items("job", "list") if job.get("name") == name), None)

    def create_job(self, name, vm, repository, *extra, env=None):
        """Makes a job for a VM; a scan of the inventory comes first, since the VM was made after the last one. The server
        does not retry a failed backup of its own accord, which would get in the way of what the case does next."""
        if self.job(name):
            self.delete_job(name)
        self.rescan()
        self.run(
            "job",
            "create",
            "--name",
            name,
            "--inventory",
            self.inventory,
            "--vm",
            vm,
            "--repository",
            repository,
            "--retention-days",
            30,
            "--active-full-schedule",
            "monthly",
            "--active-full-day-of-month",
            1,
            "--active-full-time",
            "02:00",
            "--retry-count",
            0,
            *extra,
            env=env,
        )
        return self.job(name)

    def rescan(self):
        """Reads the inventory's VMs again, so that VMs made or moved since are known."""
        self.run("inventory", "rescan", "--name", self.inventory, timeout=900)

    def delete_job(self, name):
        """Deletes a job with its backups."""
        job = self.job(name)
        if not job:
            return
        for chain in self.chains(job["id"]):
            self.run("backup", "delete", "--id", chain["id"], "--yes", check=False)
        self.run("job", "delete", "--name", name, "--yes")

    def start_job(self, name, full=False, synthetic=False):
        args = ["job", "start", "--name", name]
        args += ["--full"] if full else []
        args += ["--synthetic"] if synthetic else []
        sessions = self.run(*args).get("items") or []
        if len(sessions) != 1:
            raise LabError(f"job {name} started {len(sessions)} sessions, expected one")
        return sessions[0]["id"]

    # Sessions

    def session(self, session_id):
        return self.run("session", "info", "--id", session_id)

    def wait(self, session_id, timeout=3600):
        """Waits until the session ends and returns it."""
        deadline = time.monotonic() + timeout
        last_message = None
        while True:
            session = self.session(session_id)
            message = f"{session.get('state')} {session.get('progress')}% {session.get('message') or ''}"[:160]
            if message != last_message:
                self.log.detail(f"session {session_id[:8]}: {message}")
                last_message = message
            if session.get("state") in ENDED:
                return session
            if time.monotonic() > deadline:
                raise LabError(f"session {session_id} did not end within {timeout} s")
            time.sleep(3)

    def wait_text(self, session_id, text, timeout=900):
        """Waits until a running session's log says something; fails when the session ends first."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            session = self.session(session_id)
            if text in session_text(session):
                return session
            if session.get("state") in ENDED:
                raise CheckFailed(
                    f"the session ended {session.get('state')} before its log said '{text}': "
                    f"{session_failure(session)[:300]}"
                )
            time.sleep(1)
        raise CheckFailed(f"session {session_id} did not say '{text}' within {timeout} s")

    def run_job(self, name, full=False, synthetic=False, expect="completed", timeout=3600):
        session = self.wait(self.start_job(name, full=full, synthetic=synthetic), timeout=timeout)
        return self.ended(name, session, expect)

    def ended(self, name, session, expect="completed"):
        self.log(
            f"  job {name}: {session.get('state')}, {session.get('resolved_backup_type')} "
            f"({session.get('resolved_backup_reason')})"
        )
        if expect and session.get("state") != expect:
            raise CheckFailed(f"job {name} ended {session.get('state')}, expected {expect}: {session_failure(session)}")
        return session

    def stop(self, session_id):
        """Stops a session and waits for its end."""
        self.run("session", "stop", "--id", session_id)
        return self.wait(session_id)

    # Restore points

    def chains(self, job_id):
        return [chain for chain in self.items("backup", "list") if (chain.get("job") or {}).get("id") == job_id]

    def start_restore(self, point_id, *args, env=None):
        result = self.run("restore", "start", "--restore-point", point_id, *args, env=env)
        session_id = result.get("restore_session_id")
        if not session_id:
            raise LabError(f"restore of {point_id} started no session: {result}")
        return session_id

    def restore(self, point_id, *args, env=None, expect="completed", timeout=3600):
        session = self.wait(self.start_restore(point_id, *args, env=env), timeout=timeout)
        self.log(f"  restore of {point_id[:8]}: {session.get('state')}")
        if expect and session.get("state") != expect:
            raise CheckFailed(
                f"the restore ended {session.get('state')}, expected {expect}: {session_failure(session)}"
            )
        return session


def session_failure(session):
    """The error lines of a session, for a failure message."""
    messages = [
        str(entry.get("message", ""))
        for entry in session.get("logs") or []
        if str(entry.get("level", "")).lower() in ("error", "warning")
    ]
    return "; ".join(messages[-4:]) or str(session.get("message") or session.get("result") or "")


def session_text(session):
    """The whole log of a session as one text, for checks of what it says."""
    return "\n".join(str(entry.get("message", "")) for entry in session.get("logs") or [])


def warning_codes(session):
    """The codes of a session's warnings."""
    return [str(warning.get("code") or "") for warning in session.get("warnings") or [] if isinstance(warning, dict)]


def _cli_errors(stderr):
    return "\n".join(line for line in (stderr or "").splitlines() if "log directory" not in line)


class Forwarder:
    """A TCP forwarder in front of the S3 storage. A repository registered with its address loses the storage when the
    forwarder is cut, while everything else that uses the storage goes on."""

    def __init__(self, listen, target, log):
        self.listen = (listen.rsplit(":", 1)[0], int(listen.rsplit(":", 1)[1]))
        self.target = (target.rsplit(":", 1)[0], int(target.rsplit(":", 1)[1]))
        self.log = log
        self.lock = threading.Lock()
        self.server = None
        self.sockets = set()
        self.rate = None
        self.free_at = 0.0

    def slow(self, mib_per_second):
        """Limits what all connections together carry to the storage, so that a case has time to break a run."""
        self.rate = mib_per_second * (1 << 20) if mib_per_second else None

    def _pace(self, size):
        if not self.rate:
            return
        with self.lock:
            self.free_at = max(self.free_at, time.monotonic()) + size / self.rate
            wait = self.free_at - time.monotonic()
        time.sleep(max(0.0, wait))

    def open(self):
        server = socket.create_server(self.listen, backlog=64)
        self.server = server
        threading.Thread(target=self._accept, args=(server,), daemon=True).start()

    def cut(self):
        """Refuses new connections and breaks the open ones."""
        with self.lock:
            server, self.server = self.server, None
            sockets, self.sockets = self.sockets, set()
        if server:
            # A thread that waits in accept() keeps the port open until the listening socket is shut down.
            server.shutdown(socket.SHUT_RDWR)
            server.close()
        for item in sockets:
            _close(item)
        self.log(f"  S3 forwarder: cut, {len(sockets) // 2} connection(s) broken")

    def restore(self):
        self.open()
        self.log("  S3 forwarder: open again")

    def _accept(self, server):
        while True:
            try:
                client, _ = server.accept()
            except OSError:
                return
            try:
                remote = socket.create_connection(self.target, timeout=20)
            except OSError:
                _close(client)
                continue
            remote.settimeout(None)
            with self.lock:
                if self.server is not server:
                    _close(client)
                    _close(remote)
                    return
                self.sockets |= {client, remote}
            threading.Thread(target=self._copy, args=(client, remote), daemon=True).start()
            threading.Thread(target=self._copy, args=(remote, client), daemon=True).start()

    def _copy(self, source, sink):
        try:
            while data := source.recv(1 << 16):
                self._pace(len(data))
                sink.sendall(data)
        except OSError:
            pass
        for item in (source, sink):
            _close(item)
        with self.lock:
            self.sockets -= {source, sink}


def _close(item):
    try:
        item.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
    item.close()


SHARE_ROUTE = """
$prefix = "$($a.address)/32"
Get-NetRoute -DestinationPrefix $prefix -PolicyStore ActiveStore -ErrorAction SilentlyContinue | Remove-NetRoute -Confirm:$false
if ($a.there) {
    $index = (Find-NetRoute -RemoteIPAddress $a.gateway | ? InterfaceIndex | select -First 1).InterfaceIndex
    $null = New-NetRoute -DestinationPrefix $prefix -InterfaceIndex $index -NextHop $a.gateway -PolicyStore ActiveStore
}
"""


SURROUNDINGS = """
$counters = (Get-Counter '\\PhysicalDisk(_Total)\\Avg. Disk Queue Length', '\\Processor(_Total)\\% Processor Time', '\\Memory\\Available MBytes' -SampleInterval 2).CounterSamples
"${env:COMPUTERNAME}: disk queue $([math]::Round($counters[0].CookedValue, 1)), processor $([math]::Round($counters[1].CookedValue)) %, $($counters[2].CookedValue) MiB of memory free"
Get-VM | ? { $_.State -eq 'Running' -and -not $_.Name.StartsWith($a.prefix) } | % { "${env:COMPUTERNAME}: $($_.Name) runs, processor $($_.CPUUsage) %" }
Get-Process abr-vhdx-tool -ErrorAction SilentlyContinue | ? { $_.Path -notlike "$($a.work_dir)\\*" } | % { "${env:COMPUTERNAME}: another server's $($_.Path)" }
"""


class Lab:
    def __init__(self, config_path, log):
        with open(config_path, encoding="utf-8") as handle:
            self.config = json.load(handle)
        self.log = log
        self.keep = False
        self.hosts = {name: Host(name, address, log) for name, address in self.config["hosts"].items()}
        self.abr = Abr(self.config["abr_cli"], self.config["inventory"], log)
        self.volume = self.config["volume"]
        self.root = self.config["folder"]
        self.forwarder = None
        if self.config.get("s3_forwarder"):
            self.forwarder = Forwarder(
                self.config["s3_forwarder"]["listen"], self.config["s3_forwarder"]["target"], log
            )

    def share_route(self, there):
        """Gives a host a route to the address that only the repository of the lost share uses, or takes it away, which
        loses the share for these tests alone. The route is in no permanent store, so a restart of the host ends it."""
        share = self.config["lost_share"]
        self.host(share["host"]).ps(SHARE_ROUTE, address=share["address"], gateway=share["gateway"], there=there)
        self.log(f"  {share['host']} {'has' if there else 'lost'} the share")

    def server(self, action):
        """Stops or starts the backup server with the commands of the config; start waits until its API answers."""
        self.log(f"  backup server: {action}")
        subprocess.run(
            self.config["server"][action],
            shell=True,
            check=True,
            timeout=120,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        if action == "start":
            deadline = time.monotonic() + 180
            while self.abr.run("system", "version", check=False).get("returncode"):
                if time.monotonic() > deadline:
                    raise LabError("the backup server did not answer within 180 s of its start")
                time.sleep(1)

    def surroundings(self):
        """What others run on the hosts: their VMs, their disk tools, and how busy the host is. The lab is shared, so this
        tells a case that failed from one that was disturbed."""
        lines = []
        for host in self.hosts.values():
            try:
                lines += host.ps(SURROUNDINGS, prefix="abr-e2e-", work_dir=self.config["work_dir"], timeout=120)
            except LabError as exc:
                lines.append(str(exc)[:200])
        return lines

    def host(self, name=None):
        return self.hosts[name] if name else next(iter(self.hosts.values()))

    def other_host(self, name):
        return next(host for host in self.hosts.values() if host.name != name)

    def repository(self, key):
        name = self.config["repositories"].get(key)
        if not name:
            raise LabError(f"the config names no repository '{key}'")
        return name

    def vms(self, prefix):
        """The VMs whose name starts with the prefix, on every host, as {id: {name, state, host, clustered}}."""
        found = {}
        for host in self.hosts.values():
            for vm in host.ps(
                'Get-VM -Name "$($a.prefix)*" -ErrorAction SilentlyContinue | % { @{ id = [string]$_.Id; '
                "name = $_.Name; state = [string]$_.State; clustered = [bool]$_.IsClustered } }",
                prefix=prefix,
                quiet=True,
            ):
                found[vm["id"]] = dict(vm, host=host.name)
        return found
