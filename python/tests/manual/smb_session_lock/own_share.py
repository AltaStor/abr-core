# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""Checks a protected share of this server on a real Samba with abr-core's posix_acl module.

Run it where Samba serves the share as the shares broker writes it in protected mode, as the service account that owns
the repository's folder.
The check lets the share account pass through the folders above the repository, protects the folder and runs the
share check (posix_acl.probe_share).
Then comes a session cycle: this server opens a session, the share account writes a backup into it through Samba,
this server locks it, and every change the share account then tries must be refused while it still reads.
At the end the folder is released again, and no entry of the share account may be left.
With --probe only the share check runs, which --expect makes a check that must fail with the given reason.

The share account's password comes from ABR_OWN_SHARE_PASSWORD, and its SID from ABR_OWN_SHARE_SID.

Example, as the service account:
  ABR_OWN_SHARE_PASSWORD=... ABR_OWN_SHARE_SID=S-1-5-21-... \\
  python3 -m python.tests.manual.smb_session_lock.own_share --share own --account abr-smb-x --root /srv/svc/local
"""

from __future__ import annotations

import argparse
import os
import re
import secrets
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

from python.srv.services import posix_acl

DENIED = ("NT_STATUS_ACCESS_DENIED", "NT_STATUS_CANNOT_DELETE", "NT_STATUS_MEDIA_WRITE_PROTECTED")


class Lab:
    def __init__(self, options: argparse.Namespace) -> None:
        self.options = options
        self.work = Path(tempfile.mkdtemp(prefix="abr-own-share-"))
        self.auth = self.work / "share.auth"
        self.auth.write_text(f"username={options.account}\npassword={os.environ['ABR_OWN_SHARE_PASSWORD']}\n")
        self.auth.chmod(0o600)
        self.data = self.work / "data.bin"
        self.data.write_bytes(secrets.token_bytes(65536))
        self.service = f"//{options.server}/{options.share}"
        self.results: list[tuple[str, str, str]] = []

    def run(self, argv: list[str]) -> tuple[bool, str]:
        done = subprocess.run(argv, capture_output=True, text=True, timeout=120, check=False)
        text = done.stdout + done.stderr
        status = re.findall(r"NT_STATUS_[A-Z_]+", text)
        ok = done.returncode == 0 and not status and "Failed" not in text
        return ok, status[-1] if status else (text.strip().splitlines() or [""])[-1][:80]

    def share(self, commands: str) -> tuple[bool, str]:
        return self.run(["smbclient", self.service, "-A", str(self.auth), "-m", "SMB3", "-c", commands])

    def as_share(self, commands: str) -> str | None:
        ok, detail = self.share(commands)
        return None if ok else detail

    def expect(self, what: str, want: str, result: tuple[bool, str]) -> None:
        ok, detail = result
        got = "ok" if ok else "denied" if detail in DENIED else f"error {detail}"
        self.results.append((what, want, got))
        print(f"[{'PASS' if got == want else 'FAIL'}] {what}: want {want}, got {got} {'' if ok else detail}")

    def local(self, what: str, step) -> None:
        try:
            step()
        except OSError as exc:
            self.expect(what, "ok", (False, str(exc)))
            return
        self.expect(what, "ok", (True, ""))


def probe(lab: Lab, root: Path) -> int:
    try:
        report = posix_acl.probe_share(root, lab.options.account, lab.as_share)
    except posix_acl.ProbeFailed as exc:
        passed = bool(lab.options.expect) and lab.options.expect in str(exc)
        print(f"[{'PASS' if passed else 'FAIL'}] the share check refused the share: {exc}")
        return 0 if passed else 1
    passed = not lab.options.expect and not report.left
    print(f"[{'PASS' if passed else 'FAIL'}] the share check passed in {report.seconds:.2f} s" + (
        f", left {report.left}" if report.left else ""
    ))
    return 0 if passed else 1


def cycle(lab: Lab, root: Path) -> None:
    account = lab.options.account
    chain, session, other = root / "web", root / "web" / "s1", root / "web" / "s2"
    remote = {path: "\\".join(path.relative_to(root).parts) for path in (chain, session, other)}
    file, data = f"{remote[session]}\\disk0.abrd", str(lab.data)

    def made() -> None:
        for folder in (chain, session, other):
            folder.mkdir()
            os.chmod(folder, 0o750)

    lab.local("this server makes a chain and two session folders", made)
    lab.expect("share account lists the repository", "ok", lab.share("ls"))
    lab.expect("share account writes into the repository's folder", "denied", lab.share(f'put "{data}" "root.bin"'))
    into_chain = lab.share(f'put "{data}" "{remote[chain]}\\x.bin"')
    lab.expect("share account writes into the chain folder", "denied", into_chain)
    lab.expect("share account writes into a session not opened", "denied", lab.share(f'put "{data}" "{file}"'))
    posix_acl.open_session(session, account)
    posix_acl.open_session(other, account)
    lab.expect(
        "share account writes a temporary file and renames it",
        "ok",
        lab.share(f'put "{data}" "{file}.tmp"; rename "{file}.tmp" "{file}"'),
    )
    lab.expect("share account writes its index", "ok", lab.share(f'put "{data}" "{remote[session]}\\disk0.abri"'))
    sub = lab.share(f'mkdir "{remote[session]}\\sub"; put "{data}" "{remote[session]}\\sub\\part.bin"')
    lab.expect("share account makes a subfolder and a file in it", "ok", sub)
    scratch = f"{remote[session]}\\scratch"
    lab.expect("share account deletes a file it wrote", "ok", lab.share(f'put "{data}" "{scratch}"; del "{scratch}"'))
    lab.expect("share account writes on into its file", "ok", lab.share(f'reput "{data}" "{file}"'))
    lab.local("this server writes the manifest", lambda: (session / "manifest.json").write_text("{}\n"))
    owners = {os.lstat(path).st_uid for path in session.rglob("*")}
    lab.expect("what the share account wrote belongs to this server", "ok", (owners == {os.geteuid()}, str(owners)))
    report = posix_acl.lock_session(session, account)
    print(f"locked {report.items} items in {report.seconds:.3f} s, {report.changed} changed")
    modes = sorted({f"{stat.S_IMODE(os.lstat(path).st_mode):04o}" for path in [session, *session.rglob("*")]})
    lab.expect("locked folders are 2750 and files 0640", "ok", (modes == ["0640", "2750"], " ".join(modes)))
    lab.expect("share account reads the locked backup", "ok", lab.share(f'get "{file}" "{lab.work / "read.bin"}"'))
    lab.expect("share account overwrites it", "denied", lab.share(f'put "{data}" "{file}"'))
    lab.expect("share account writes on into it", "denied", lab.share(f'reput "{data}" "{file}"'))
    lab.expect("share account deletes it", "denied", lab.share(f'del "{file}"'))
    lab.expect("share account renames it", "denied", lab.share(f'rename "{file}" "{remote[session]}\\y.abrd"'))
    lab.expect("share account deletes the manifest", "denied", lab.share(f'del "{remote[session]}\\manifest.json"'))
    lab.expect("share account adds a file", "denied", lab.share(f'put "{data}" "{remote[session]}\\new.bin"'))
    lab.expect("share account deletes the subfolder tree", "denied", lab.share(f'deltree "{remote[session]}\\sub"'))
    renamed = lab.share(f'rename "{remote[session]}" "{remote[chain]}\\s9"')
    lab.expect("share account renames the session", "denied", renamed)
    lab.expect("share account sets the read-only attribute", "denied", lab.share(f'setmode "{file}" +r'))
    lab.expect("share account hard-links it into the open session", "denied", lab.share(
        f'hardlink "{file}" "{remote[other]}\\link.abrd"'
    ))
    sid = os.environ.get("ABR_OWN_SHARE_SID")
    if sid:
        options = ["-A", str(lab.auth), "--set-security-info=4", "-a", f"ACL:{sid}:ALLOWED/0x0/FULL"]
        full = lab.run(["smbcacls", lab.service, file, *options])
        lab.expect("share account grants itself Full Control (DACL only)", "denied", full)
    lab.expect("share account still writes into the open session", "ok", lab.share(
        f'put "{data}" "{remote[other]}\\after.bin"'
    ))
    def rewrite() -> None:
        (session / "manifest.json").write_text("{}")

    lab.local("this server rewrites the manifest of the locked session", rewrite)
    lab.local("this server deletes the locked session", lambda: shutil.rmtree(session))
    lab.local("this server deletes the open session", lambda: shutil.rmtree(other))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--server", default="127.0.0.1", help="Where smbd answers")
    parser.add_argument("--share", required=True, help="The share as Samba serves it")
    parser.add_argument("--account", required=True, help="The share account")
    parser.add_argument("--root", required=True, help="The repository's folder")
    parser.add_argument("--probe", action="store_true", help="Run only the share check")
    parser.add_argument("--expect", help="With --probe: the check must fail with a reason that holds this text")
    options = parser.parse_args()
    lab = Lab(options)
    root = Path(options.root)
    if options.probe:
        return probe(lab, root)
    passage = posix_acl.grant_passage(root, options.account)
    print(f"the share account may pass through {', '.join(passage) or 'every folder above already'}")
    try:
        changed = posix_acl.protect_tree(root, options.account)
        print(f"protected {root}: {changed} items")
        failed = probe(lab, root)
        lab.results.append(("the share check passes", "ok", "ok" if not failed else "failed"))
        try:
            cycle(lab, root)
        except posix_acl.PosixAclError as exc:
            lab.results.append(("posix_acl", "ok", f"error {exc}"))
            print(f"[FAIL] posix_acl: {exc}")
        finally:
            shutil.rmtree(root / "web", ignore_errors=True)
    finally:
        posix_acl.release_tree(root, options.account)
        posix_acl.revoke_passage(passage, options.account)
    left = subprocess.run(["getfacl", "-R", "-p", str(root.parent)], capture_output=True, text=True).stdout
    lab.expect("no entry of the share account is left", "ok", (options.account not in left, options.account))
    failed = [result for result in lab.results if result[1] != result[2]]
    print(f"\n{len(lab.results) - len(failed)} passed, {len(failed)} failed")
    for what, want, got in failed:
        print(f"  {what}: want {want}, got {got}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
