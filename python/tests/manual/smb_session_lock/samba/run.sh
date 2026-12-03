#!/bin/sh
# Runs the locked session check against Samba with NT ACLs in a rootless podman container.
# The accounts get new random passwords on every run, and the container is removed at the end.
# Usage: python/tests/manual/smb_session_lock/samba/run.sh [check options, such as --files 100]
set -eu
HERE=$(cd "$(dirname "$0")" && pwd)
REPO=$(cd "$HERE/../../../../.." && pwd)
NAME=abr-lock-samba-$$
podman build -q -t abr-lock-samba "$HERE" >/dev/null
trap 'podman rm -f "$NAME" >/dev/null 2>&1 || true' EXIT
podman run -d --name "$NAME" abr-lock-samba sleep infinity >/dev/null
CORE_PASSWORD=$(head -c 18 /dev/urandom | base64 | tr -d '/+=')
HOST_PASSWORD=$(head -c 18 /dev/urandom | base64 | tr -d '/+=')
podman exec -i -e CORE_PASSWORD="$CORE_PASSWORD" -e HOST_PASSWORD="$HOST_PASSWORD" "$NAME" sh -eu <<'SETUP'
for user in abr-core abr-host; do useradd -M -s /usr/sbin/nologin "$user"; done
printf '%s\n%s\n' "$CORE_PASSWORD" "$CORE_PASSWORD" | smbpasswd -s -a abr-core >/dev/null
printf '%s\n%s\n' "$HOST_PASSWORD" "$HOST_PASSWORD" | smbpasswd -s -a abr-host >/dev/null
mkdir -p /srv/repo && chown abr-core:abr-core /srv/repo && chmod 0700 /srv/repo
smbd -D && sleep 2
sid() { pdbedit -v "$1" | awk '/User SID/ {print $3}'; }
CORE=$(sid abr-core); HOST=$(sid abr-host)
sharesec repo -R "$CORE:ALLOWED/0/FULL,$HOST:ALLOWED/0/CHANGE" >/dev/null
umask 077; printf 'username=abr-core\npassword=%s\n' "$CORE_PASSWORD" > /tmp/core.auth
smbcacls //127.0.0.1/repo '' -A /tmp/core.auth --sddl --set-security-info=4 \
    -S "D:PARAI(A;OICI;FA;;;$CORE)(A;OICI;0x1200a9;;;$HOST)" 2>/dev/null
rm -f /tmp/core.auth
SETUP
podman exec "$NAME" mkdir -p /abr-core
podman cp "$REPO/python" "$NAME:/abr-core/"
podman exec -w /abr-core -e ABR_LOCK_CORE_USER='SAMBALOCK\abr-core' -e ABR_LOCK_CORE_PASSWORD="$CORE_PASSWORD" \
    -e ABR_LOCK_HOST_USER='SAMBALOCK\abr-host' -e ABR_LOCK_HOST_PASSWORD="$HOST_PASSWORD" "$NAME" \
    python3 -m python.tests.manual.smb_session_lock.check --server 127.0.0.1 --share repo --local-root /srv/repo "$@"
