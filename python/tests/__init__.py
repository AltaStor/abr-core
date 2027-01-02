# SPDX-License-Identifier: Apache-2.0
# Copyright © 2026 Norvitex OÜ (AltaStor.com)

"""Test package for BackupServer."""

import atexit
import os
import shutil
import tempfile
from pathlib import Path

# No test reaches the shares broker of the machine it runs on: a machine set up for a dev server has one, and a
# local repository a test adds would be shared through it for real. Tests of the broker's callers patch its client.
os.environ["ABR_SHARES_BROKER_SOCKET"] = "/nonexistent/abr-tests/altastor-backup-shares.sock"
# No server of a test takes the socket of the console from a server that runs on the machine.
os.environ["ABR_CONSOLE_SOCKET"] = "/nonexistent/abr-tests/console.sock"

_SERVER_FILES = Path(tempfile.mkdtemp(prefix="abr-tests-server-files."))
atexit.register(shutil.rmtree, _SERVER_FILES, True)
os.environ["ABR_CREDENTIAL_KEY_FILE"] = str(_SERVER_FILES / "credentials.key")
os.environ["ABR_TLS_CERT_FILE"] = str(_SERVER_FILES / "tls" / "server.crt")
os.environ["ABR_TLS_KEY_FILE"] = str(_SERVER_FILES / "tls" / "server.key")
os.environ["ALTASTOR_FLR_DIR"] = str(_SERVER_FILES / "flr")
os.environ["ALTASTOR_CONVERT_DIR"] = str(_SERVER_FILES / "convert")


def _disk_tool_stand_in() -> Path:
    root = Path(tempfile.mkdtemp(prefix="abr-tests-disk-tool."))
    atexit.register(shutil.rmtree, root, True)
    launcher = root / "abr-vmdk-tool" / "abr-vmdk-tool.sh"
    launcher.parent.mkdir()
    launcher.write_text(
        "#!/bin/sh\n"
        ': "${ABR_VMDK_TOOL_VDDK_LIB:-}"\n'
        'case " $* " in *" --help "*) exit 0 ;; esac\n'
        'echo "the stand-in for abr-vmdk-tool in the unit tests runs nothing: $*" >&2\n'
        "exit 1\n",
        encoding="utf-8",
    )
    launcher.chmod(0o755)
    library = root / "vddk" / "lib64" / "libvixDiskLib.so"
    library.parent.mkdir(parents=True)
    library.touch()
    return launcher


os.environ["ALTASTOR_DISK_TOOL_PATH"] = str(_disk_tool_stand_in())
os.environ.pop("ABR_VMDK_TOOL_VDDK_DIR", None)
os.environ.pop("ABR_VMDK_TOOL_VDDK_LIB", None)
