#!/bin/bash
# Install the separately built ARM64 Node-RED runtime; no network required.
set -euo pipefail
test "$(id -u)" = 0
test "$(uname -m)" = aarch64
umask 077
update_flows=false
if [[ "${1:-}" == --update-flows ]]; then update_flows=true; shift; fi
test "$#" -eq 0
bundle="$(cd "$(dirname "$0")" && pwd)"
cd "$bundle"
sha256sum -c SHA256SUMS
test -f /etc/printstash-viu/automation.secret
test -f /etc/printstash-viu/interlock.secret
getent group gpio >/dev/null
if ! id viu-nodered >/dev/null 2>&1; then
  useradd --system --user-group --no-create-home --shell /usr/sbin/nologin viu-nodered
fi
if systemctl is-active --quiet viu-nodered; then
  echo "Stop viu-nodered and secure the enclosure before updating its runtime." >&2
  exit 1
fi
if [[ -e /var/lib/viu-nodered/flows.json && "$update_flows" != true ]]; then
  echo "Existing flows found. Use --update-flows to back up and replace managed nodes." >&2
  exit 1
fi
install -d -m 0755 /opt/viu-nodered
tar --no-same-owner -xzf nodered-arm64.tar.gz -C /opt/viu-nodered
chmod -R a+rX /opt/viu-nodered
install -d -m 0700 -o viu-nodered -g viu-nodered /var/lib/viu-nodered
if [[ ! -e /var/lib/viu-nodered/node_modules ]]; then
  ln -s /opt/viu-nodered/node_modules /var/lib/viu-nodered/node_modules
fi
if [[ ! -e /var/lib/viu-nodered/flows.json ]]; then
  install -m 0600 -o viu-nodered -g viu-nodered nodered-flows.json /var/lib/viu-nodered/flows.json
else
  backup="/var/lib/viu-nodered/flows.json.$(date +%Y%m%d-%H%M%S).bak"
  cp -p /var/lib/viu-nodered/flows.json "$backup"
  temp="$(mktemp)"
  python3 nodered-merge-flows.py "$backup" nodered-flows.json "$temp"
  install -m 0600 -o viu-nodered -g viu-nodered "$temp" /var/lib/viu-nodered/flows.json
  rm -f "$temp"
fi
if [[ ! -e /opt/viu-nodered/security.py ]]; then
  install -m 0755 nodered-security.py /opt/viu-nodered/security.py
fi
install -m 0644 nodered-settings.js /etc/printstash-viu/nodered-settings.js
envfile=/etc/printstash-viu/nodered.env
if [[ ! -e "$envfile" ]]; then
  echo "Create the Node-RED administrator password using the following prompt."
  /opt/viu-nodered/bin/node /opt/viu-nodered/node_modules/node-red/red.js admin hash-pw
  read -r -p "Paste the generated bcrypt password hash: " hash
  [[ "$hash" =~ ^\$2[aby]\$[0-9]{2}\$[./A-Za-z0-9]{53}$ ]]
  printf 'VIU_NODERED_PASSWORD_HASH=%s\n' "$hash" > "$envfile"
fi
sed -i '/^VIU_AUTOMATION_SECRET=/d; /^VIU_INTERLOCK_SECRET=/d' "$envfile"
printf 'VIU_AUTOMATION_SECRET=%s\n' "$(cat /etc/printstash-viu/automation.secret)" >> "$envfile"
printf 'VIU_INTERLOCK_SECRET=%s\n' "$(cat /etc/printstash-viu/interlock.secret)" >> "$envfile"
chmod 0600 "$envfile"
install -m 0644 viu-nodered.service /etc/systemd/system/viu-nodered.service
systemctl daemon-reload
systemctl enable --now viu-nodered
echo "Editor: SSH tunnel port 1880 to 127.0.0.1:1880. No physical GPIO pins configured."
