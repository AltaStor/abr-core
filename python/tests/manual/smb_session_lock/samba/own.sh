# Serves a protected share of this server inside the container, as the shares broker writes it: the service account
# svc owns /srv/svc/local, whose parent others may not pass, and the share account abr-smb-x has its own Unix user.
# The share own is in protected mode and ownopen, on the same folder, serves it as svc, as an unprotected share does.
# Usage: own.sh <share account password>
set -eu
useradd -M -s /usr/sbin/nologin svc
useradd --system --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin --no-user-group --gid nogroup \
    abr-smb-x
printf '%s\n%s\n' "$1" "$1" | smbpasswd -s -a abr-smb-x >/dev/null
mkdir -p /srv/svc/local && chown svc:svc /srv/svc /srv/svc/local && chmod 0750 /srv/svc /srv/svc/local
cd /abr-core && python3 - >>/etc/samba/smb.conf <<'PY'
from pathlib import Path
from python.srv.brokers import shares_broker as broker
samba = broker.Samba(service_user="svc")
folder = Path("/srv/svc/local")
print()
print(broker.render_sections({
    "own": broker._section(samba, folder, "abr-smb-x", "svc", protected=True),
    "ownopen": broker._section(samba, folder, "abr-smb-x", "svc", protected=False),
}))
PY
testparm -s >/dev/null 2>&1
smbcontrol smbd reload-config
pdbedit -v abr-smb-x | awk '/User SID/ {print $3}'
