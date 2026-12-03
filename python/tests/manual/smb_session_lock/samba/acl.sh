# Sets a share's permissions and its root folder's NT ACL inside the container: the core account always gets share
# Full and Full Control, the host account the given share permission (CHANGE or FULL) and root rights (RX or MODIFY).
# Usage: acl.sh <share> <CHANGE|FULL> <RX|MODIFY>
set -eu
sid() { pdbedit -v "$1" | awk '/User SID/ {print $3}'; }
CORE=$(sid abr-core); HOST=$(sid abr-host)
case "$3" in RX) RIGHTS=0x1200a9 ;; MODIFY) RIGHTS=0x1301bf ;; *) echo "unknown rights $3" >&2; exit 2 ;; esac
sharesec "$1" -R "$CORE:ALLOWED/0/FULL,$HOST:ALLOWED/0/$2" >/dev/null
smbcacls "//127.0.0.1/$1" '' -A /root/core.auth --sddl --set-security-info=4 \
    -S "D:PARAI(A;OICI;FA;;;$CORE)(A;OICI;$RIGHTS;;;$HOST)" 2>/dev/null
