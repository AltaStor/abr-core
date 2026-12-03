# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""Checks locked backup sessions on a real SMB file server with abr-core's smb_acl module.

The share must be prepared as the admin guide says: the core account with share Full and Full Control on the folder,
the host account with share Change and Read & execute.
The check makes a folder of its own in the share, and in it a chain folder and two session folders, as the core.
It opens one session, writes a backup into it as the host, locks it, and then tries as the host what a compromised
hypervisor would: every change must be refused while reading still works.
At the end the core deletes the folder, and the table of results says what passed.

The accounts come from ABR_LOCK_CORE_USER, ABR_LOCK_CORE_PASSWORD, ABR_LOCK_HOST_USER and ABR_LOCK_HOST_PASSWORD.
smbclient, smbcacls and rpcclient are taken from PATH, or from --tools (a folder holding usr/bin and usr/lib of
unpacked smbclient packages).
Without --local-root the items of a session are listed through smbclient; with it they are read from that folder,
where the share is mounted or stored, as the backup server reads its own mount.

Example:
  ABR_LOCK_CORE_USER='HV1\\abr-t-core' ABR_LOCK_CORE_PASSWORD=... ABR_LOCK_HOST_USER='HV1\\abr-t-host' \\
  ABR_LOCK_HOST_PASSWORD=... python -m python.tests.manual.smb_session_lock.check --server hv1 --share 'abr-seal$'
"""

from __future__ import annotations

import argparse
import os
import re
import secrets
import subprocess
import sys
import tempfile
import time
from pathlib import Path, PurePosixPath

from python.srv.core.share_accounts import account_parts
from python.srv.services.smb_acl import (
    ProbeFailed,
    ShareAccess,
    SmbAclError,
    Smbcacls,
    lock_session,
    open_session,
    probe_share,
)

ROOT = Path("/share")
DENIED = ("NT_STATUS_ACCESS_DENIED", "NT_STATUS_CANNOT_DELETE", "NT_STATUS_MEDIA_WRITE_PROTECTED")


class Lab:
    def __init__(self, options: argparse.Namespace) -> None:
        self.options = options
        self.work = Path(tempfile.mkdtemp(prefix="abr-lock-check-"))
        self.results: list[tuple[str, str, str, str]] = []
        tools = Path(options.tools) if options.tools else None
        self.bin = (lambda name: str(tools / "usr/bin" / name)) if tools else (lambda name: name)
        self.environment = {"LD_LIBRARY_PATH": str(tools / "usr/lib/x86_64-linux-gnu")} if tools else None
        self.service = f"//{options.server}/{options.share}"
        self.accounts = {
            "core": (os.environ["ABR_LOCK_CORE_USER"], os.environ["ABR_LOCK_CORE_PASSWORD"]),
            "host": (os.environ["ABR_LOCK_HOST_USER"], os.environ["ABR_LOCK_HOST_PASSWORD"]),
        }
        for who, (account, password) in self.accounts.items():
            user, domain = account_parts(account)
            auth = self.work / f"{who}.auth"
            auth.write_text(f"username={user}\npassword={password}\n" + (f"domain={domain}\n" if domain else ""))
            auth.chmod(0o600)
        self.data = self.work / "data.bin"
        self.data.write_bytes(secrets.token_bytes(65536))

    def run(self, argv: list[str]) -> tuple[bool, str, str]:
        environment = {**os.environ, **self.environment} if self.environment else None
        done = subprocess.run(argv, capture_output=True, text=True, timeout=120, check=False, env=environment)
        noise = ("failed to lookup domain sid", "RPC fault code")
        text = "\n".join(line for line in (done.stdout + done.stderr).splitlines() if not any(n in line for n in noise))
        status = re.findall(r"NT_STATUS_[A-Z_]+", text)
        ok = done.returncode == 0 and not status and "Failed" not in text
        return ok, status[-1] if status else (text.strip().splitlines() or [""])[-1][:80], done.stdout

    def smbclient(self, who: str, command: str) -> tuple[bool, str, str]:
        auth = str(self.work / f"{who}.auth")
        return self.run([self.bin("smbclient"), self.service, "-A", auth, "-m", "SMB3", "-c", command])

    def smbcacls(self, who: str, path: str, *options: str) -> tuple[bool, str, str]:
        auth = str(self.work / f"{who}.auth")
        return self.run([self.bin("smbcacls"), self.service, path, "-A", auth, *options])

    def expect(self, what: str, want: str, result: tuple[bool, str, str]) -> None:
        ok, detail, _ = result
        got = "ok" if ok else "denied" if detail in DENIED else f"error {detail}"
        self.results.append((what, want, got, "" if ok else detail))
        print(f"[{'PASS' if got == want else 'FAIL'}] {what}: want {want}, got {got} {'' if ok else detail}")

    def listing(self, folder: str) -> list[tuple[str, bool]]:
        _ok, _detail, output = self.smbclient("core", f'ls "{folder}\\*"')
        found = []
        for line in output.splitlines():
            match = re.match(r"^  (.+?)\s+([ADHSRNI]+)\s+\d+\s+\w{3} \w{3}", line)
            if match and match.group(1) not in (".", ".."):
                found.append((f"{folder}\\{match.group(1)}", "D" in match.group(2)))
        return found

    def walk(self, folder: str) -> list[str]:
        found = []
        for child, is_folder in self.listing(folder):
            found.append(child)
            if is_folder:
                found.extend(self.walk(child))
        return found


def local(path: str, root: Path) -> Path:
    return root.joinpath(*PurePosixPath(path.replace("\\", "/")).parts)


def probe(lab: Lab, options: argparse.Namespace) -> int:
    """The repository check alone, which a share prepared as documented passes and a share with a known fault fails
    with that fault's reason."""
    metadata = {"server": options.server, "share": options.share}
    repository = {"name": "check", "type": "smb", "path": str(ROOT), "metadata": metadata}
    (core_user, core_password), (host_user, host_password) = lab.accounts["core"], lab.accounts["host"]
    tools = {"smbcacls": lab.bin("smbcacls"), "rpcclient": lab.bin("rpcclient"), "smbclient": lab.bin("smbclient")}
    core_access = ShareAccess.of(repository, account=core_user, password=core_password)
    host_access = ShareAccess.of(repository, account=host_user, password=host_password)
    try:
        with Smbcacls(core_access, environment=lab.environment, **tools) as core, Smbcacls(
            host_access, environment=lab.environment, **tools
        ) as host:
            report = probe_share(core, host, host_name=host_user, core_name=core_user)
    except ProbeFailed as exc:
        passed = bool(options.expect) and options.expect in str(exc)
        print(f"[{'PASS' if passed else 'FAIL'}] the repository check refused the share: {exc}")
        return 0 if passed else 1
    passed = not options.expect
    print(
        f"[{'PASS' if passed else 'FAIL'}] the repository check passed in {report.seconds:.2f} s with {report.calls} "
        f"calls" + (f", left {report.left}" if report.left else "")
    )
    return 0 if passed and not report.left else 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--server", required=True, help="The file server, by name or address")
    parser.add_argument("--share", required=True, help="The share prepared for the check")
    parser.add_argument("--tools", help="A folder with unpacked smbclient packages, when they are not installed")
    parser.add_argument("--local-root", help="Where this machine sees the share's folder, to list sessions there")
    parser.add_argument("--files", type=int, default=0, help="Extra small files the host writes, to time the lock")
    parser.add_argument("--probe", action="store_true", help="Run only the repository check of lock mode")
    parser.add_argument("--expect", help="With --probe: the check must fail with a reason that holds this text")
    options = parser.parse_args()
    lab = Lab(options)
    if options.probe:
        return probe(lab, options)
    root = Path(options.local_root) if options.local_root else ROOT
    top = f"abr-lock-check-{secrets.token_hex(3)}"
    chain, session, other = f"{top}\\chain", f"{top}\\chain\\s1", f"{top}\\chain\\s2"
    file, data = f"{session}\\disk0.abrd", str(lab.data)
    metadata = {"server": options.server, "share": options.share}
    repository = {"name": "check", "type": "smb", "path": str(root), "metadata": metadata}
    core_user, core_password = lab.accounts["core"]
    access = ShareAccess.of(repository, account=core_user, password=core_password)

    def core(command: str) -> tuple[bool, str, str]:
        return lab.smbclient("core", command)

    def host(command: str) -> tuple[bool, str, str]:
        return lab.smbclient("host", command)

    def host_acl(path: str, *arguments: str) -> tuple[bool, str, str]:
        return lab.smbcacls("host", path, *arguments)

    try:
        tools = {"smbcacls": lab.bin("smbcacls"), "rpcclient": lab.bin("rpcclient"), "environment": lab.environment}
        with Smbcacls(access, **tools) as acl:
            host_sid = acl.lookup_sid(lab.accounts["host"][0])
            core_sid = acl.lookup_sid(core_user)
            print(f"host {host_sid}, core {core_sid}")
            made = core(f'mkdir "{top}"; mkdir "{chain}"; mkdir "{session}"; mkdir "{other}"')
            lab.expect("core makes a chain and two session folders", "ok", made)
            lab.expect("host writes into a session not opened", "denied", host(f'put "{data}" "{session}\\early.bin"'))
            started = time.monotonic()
            open_session(acl, local(session, root), host_sid)
            opened_in = time.monotonic() - started
            lab.expect("host writes a backup file", "ok", host(f'put "{data}" "{file}"'))
            lab.expect("host writes its index", "ok", host(f'put "{data}" "{session}\\disk0.abri"'))
            sub = host(f'mkdir "{session}\\sub"; put "{data}" "{session}\\sub\\part.bin"')
            lab.expect("host makes a subfolder and a file in it", "ok", sub)
            lab.expect("host writes on into its file", "ok", host(f'reput "{data}" "{file}"'))
            if options.files:
                names = [f"{session}\\sub\\extra{index:04d}.bin" for index in range(options.files)]
                written = host("; ".join(f'put "{data}" "{name}"' for name in names))
                lab.expect(f"host writes {options.files} more files", "ok", written)
            lab.expect("host writes into the chain folder", "denied", host(f'put "{data}" "{chain}\\x.bin"'))
            lab.expect("host writes into another session", "denied", host(f'put "{data}" "{other}\\x.bin"'))
            lab.expect("core writes the manifest", "ok", core(f'put "{data}" "{session}\\manifest.json"'))
            below = None if options.local_root else [local(item, root) for item in lab.walk(session)]
            report = lock_session(acl, local(session, root), host_sid, core_sid, below=below)
            print(
                f"opened in {opened_in:.2f} s; locked {report.items} items in {report.seconds:.2f} s with "
                f"{report.calls} calls ({report.seconds / report.items * 1000:.0f} ms an item, {report.changed} "
                f"changed, {report.owned} taken over)"
            )
            again = lock_session(acl, local(session, root), host_sid, core_sid, below=below)
            unchanged = "ok" if again.changed == again.owned == 0 else "changed"
            lab.results.append(("a second lock only reads", "ok", unchanged, ""))
        lab.expect("host reads the locked backup", "ok", host(f'get "{file}" "{lab.work / "read.bin"}"'))
        lab.expect("host overwrites it", "denied", host(f'put "{data}" "{file}"'))
        lab.expect("host writes on into it", "denied", host(f'reput "{data}" "{file}"'))
        lab.expect("host deletes it", "denied", host(f'del "{file}"'))
        lab.expect("host renames it", "denied", host(f'rename "{file}" "{session}\\y.abrd"'))
        lab.expect("host deletes the manifest", "denied", host(f'del "{session}\\manifest.json"'))
        lab.expect("host adds a file to the session", "denied", host(f'put "{data}" "{session}\\new.bin"'))
        lab.expect("host deletes the subfolder tree", "denied", host(f'deltree "{session}\\sub"'))
        lab.expect("host renames the session", "denied", host(f'rename "{session}" "{chain}\\s9"'))
        lab.expect("host sets the read-only attribute", "denied", host(f'setmode "{file}" +r'))
        full = host_acl(file, "--set-security-info=4", "-a", f"ACL:{host_sid}:ALLOWED/0x0/FULL")
        lab.expect("host grants itself Full Control (DACL only)", "denied", full)
        reopened = host_acl(session, "--set-security-info=4", "-a", f"ACL:{host_sid}:ALLOWED/OI|CI/CHANGE")
        lab.expect("host opens the session again (DACL only)", "denied", reopened)
        lab.expect("host takes ownership", "denied", host_acl(file, "-C", host_sid))
    except SmbAclError as exc:
        lab.results.append(("smb_acl", "ok", "error", str(exc)))
        print(f"[FAIL] smb_acl: {exc}")
    finally:
        lab.expect("core deletes the check folder", "ok", core(f'deltree "{top}"'))
    failed = [result for result in lab.results if result[1] != result[2]]
    print(f"\n{len(lab.results) - len(failed)} passed, {len(failed)} failed")
    for what, want, got, detail in failed:
        print(f"  {what}: want {want}, got {got} {detail}")
    return 1 if failed else 0

if __name__ == "__main__":
    sys.exit(main())
