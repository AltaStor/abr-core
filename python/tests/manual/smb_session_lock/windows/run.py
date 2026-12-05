# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""Runs the locked session check against a Windows file server reached over WinRM as an administrator.

setup.ps1 makes two local accounts with new random passwords, a folder and a hidden share; the repository check and
the session cycle run from this machine over SMB, and then the repository check again with each fault fault.ps1 can
put in, which it must name; cleanup.ps1 removes everything again, also when a check fails.
The administrator comes from ABR_LOCK_ADMIN_USER and ABR_LOCK_ADMIN_PASSWORD; other options go to the check.

Example:
  ABR_LOCK_ADMIN_USER='CORP\\admin' ABR_LOCK_ADMIN_PASSWORD=... \\
  python -m python.tests.manual.smb_session_lock.windows.run --server 192.0.2.10 --files 100
"""

from __future__ import annotations

import os
import secrets
import subprocess
import sys
from pathlib import Path

from pypsrp.powershell import PowerShell, RunspacePool
from pypsrp.wsman import WSMan

HERE = Path(__file__).resolve().parent
SHARE = "abr-lock-check$"
# Faults the repository check must name, and words of the reason it gives for each.
# A host account in Backup Operators is not among them: the check's accounts are local ones, and Windows filters the
# privileges of local accounts out of network logons (UAC remote restrictions), so they cannot delete with backup
# intent over SMB anyway. A domain account in that group would be refused.
FAULTS = (
    ("full", "share permission Full"),
    ("root", "can write into the repository's folder"),
)


def powershell(server: str, script: Path, parameters: dict[str, str]) -> list[str]:
    wsman = WSMan(
        server,
        username=os.environ["ABR_LOCK_ADMIN_USER"],
        password=os.environ["ABR_LOCK_ADMIN_PASSWORD"],
        ssl=False,
        auth="ntlm",
        port=5985,
        operation_timeout=300,
        read_timeout=330,
    )
    with wsman, RunspacePool(wsman) as pool:
        shell = PowerShell(pool)
        shell.add_script(script.read_text(encoding="utf-8")).add_parameters(parameters)
        output = shell.invoke()
        if shell.had_errors:
            errors = "; ".join(str(error) for error in shell.streams.error)
            raise RuntimeError(f"{script.name} failed on {server}: {errors}")
        return [str(line) for line in output]


def main() -> int:
    arguments = sys.argv[1:]
    if "--server" not in arguments:
        sys.exit("Give --server, the Windows file server")
    server = arguments[arguments.index("--server") + 1]
    passwords = {"CorePassword": secrets.token_urlsafe(18) + "!7a", "HostPassword": secrets.token_urlsafe(18) + "!7a"}
    try:
        computer = powershell(server, HERE / "setup.ps1", passwords)[-1].strip()
        environment = {
            **os.environ,
            "ABR_LOCK_CORE_USER": f"{computer}\\abr-lock-core",
            "ABR_LOCK_CORE_PASSWORD": passwords["CorePassword"],
            "ABR_LOCK_HOST_USER": f"{computer}\\abr-lock-host",
            "ABR_LOCK_HOST_PASSWORD": passwords["HostPassword"],
        }
        command = [sys.executable, "-m", "python.tests.manual.smb_session_lock.check", "--share", SHARE, *arguments]
        failed = subprocess.run([*command, "--probe"], env=environment, check=False).returncode
        failed |= subprocess.run(command, env=environment, check=False).returncode
        for fault, expected in FAULTS:
            powershell(server, HERE / "fault.ps1", {"Fault": fault})
            probe = [*command, "--probe", "--expect", expected]
            failed |= subprocess.run(probe, env=environment, check=False).returncode
        powershell(server, HERE / "fault.ps1", {"Fault": "none"})
        return failed
    finally:
        print(f"{server}: {' '.join(powershell(server, HERE / 'cleanup.ps1', {}))}")


if __name__ == "__main__":
    sys.exit(main())
