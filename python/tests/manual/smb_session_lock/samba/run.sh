#!/bin/sh
# Runs the locked session check against Samba with NT ACLs in a rootless podman container: the repository check on a
# share prepared as documented, the session cycle, and the repository check on shares with a known fault.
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
mkdir -p /srv/repo /srv/plain && chown abr-core:abr-core /srv/repo /srv/plain && chmod 0700 /srv/repo /srv/plain
smbd -D && sleep 2
umask 077; printf 'username=abr-core\npassword=%s\n' "$CORE_PASSWORD" > /root/core.auth
SETUP
podman exec "$NAME" mkdir -p /abr-core
podman cp "$REPO/python" "$NAME:/abr-core/"
podman cp "$HERE/acl.sh" "$NAME:/root/acl.sh"
acl() { podman exec "$NAME" sh /root/acl.sh "$@"; }
check() {
    podman exec -w /abr-core -e ABR_LOCK_CORE_USER='SAMBALOCK\abr-core' -e ABR_LOCK_CORE_PASSWORD="$CORE_PASSWORD" \
        -e ABR_LOCK_HOST_USER='SAMBALOCK\abr-host' -e ABR_LOCK_HOST_PASSWORD="$HOST_PASSWORD" "$NAME" \
        python3 -m python.tests.manual.smb_session_lock.check --server 127.0.0.1 "$@"
}
FAILED=0
acl repo CHANGE RX
acl plain CHANGE RX
check --share repo --probe || FAILED=1
check --share repo --local-root /srv/repo "$@" || FAILED=1
acl repo FULL RX
check --share repo --probe --expect "share permission Full" || FAILED=1
acl repo CHANGE MODIFY
check --share repo --probe --expect "can write into the repository's folder" || FAILED=1
check --share plain --probe --expect "a session cannot be locked" || FAILED=1
exit $FAILED
