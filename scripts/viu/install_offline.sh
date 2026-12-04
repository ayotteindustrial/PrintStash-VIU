#!/bin/bash
# Run as root on the Pi, from a copied offline bundle. Does not fetch anything.
set -euo pipefail
test "$(id -u)" = 0
umask 077
bundle="$(cd "$(dirname "$0")" && pwd)"
compose="$(realpath "${1:?Usage: sudo bash install_offline.sh /path/to/docker-compose.yml /path/to/arm64-image.tar}")"
image="$(realpath "${2:?Specify local ARM64 image archive}")"
cd "$(dirname "$compose")"
for cmd in docker python3 chromium systemctl getent; do command -v "$cmd" >/dev/null; done
docker compose version >/dev/null
test "$(uname -m)" = aarch64
test -f "$compose"
test -f "$image"
id kiosk >/dev/null
id engineering >/dev/null
if id -nG kiosk | grep -Eq '(^| )(sudo|docker|adm|disk|input)( |$)'; then
  echo "Kiosk account must be unprivileged" >&2
  exit 1
fi
for f in kiosk_credentials.py rfid_reader.py register_rfid.py provision_students.py printstash-rfid.service kiosk_lockdown.sh; do test -f "$bundle/$f"; done
test -d "$bundle/wheels"
docker compose -f "$compose" config --quiet
# Determine running application UID/GID before replacing the image.
cid="$(docker compose -f "$compose" ps -q printstash)"
test -n "$cid"
app_uid="$(docker exec "$cid" sh -c 'stat -c %u /data')"
app_gid="$(docker exec "$cid" sh -c 'stat -c %g /data')"
[[ "$app_uid" =~ ^[0-9]+$ && "$app_gid" =~ ^[0-9]+$ ]]
if ! id printstash-rfid >/dev/null 2>&1; then
  useradd --system --user-group --no-create-home --shell /usr/sbin/nologin printstash-rfid
fi
for group in spi gpio; do getent group "$group" >/dev/null; done
install -d -m 0755 /opt/printstash-viu
install -m 0755 "$bundle/"*.py /opt/printstash-viu/
python3 -m venv --system-site-packages /opt/printstash-viu/venv
/opt/printstash-viu/venv/bin/pip install --no-index --find-links "$bundle/wheels" mfrc522 RPi.GPIO spidev
/opt/printstash-viu/venv/bin/python -c 'import mfrc522, RPi.GPIO, spidev'
# umask 077 protects credentials, but the unprivileged reader needs its runtime.
chmod -R a+rX /opt/printstash-viu/venv
runuser -u printstash-rfid -- /opt/printstash-viu/venv/bin/python -c 'import mfrc522, RPi.GPIO, spidev'
python3 /opt/printstash-viu/kiosk_credentials.py init
install -d -m 0700 /var/lib/printstash-viu/students
install -d -m 0750 -o root -g "$app_gid" /var/lib/printstash-viu/rfid
map=/var/lib/printstash-viu/rfid/rfid-users.json
if [[ ! -e "$map" ]]; then printf '{}\n' > "$map"; fi
chown root:"$app_gid" "$map"
chmod 0640 "$map"
# Keep secrets in a root-readable Compose env file, not source control.
envfile=/etc/printstash-viu/backend.env
printf 'VIU_RFID_READER_SECRET=%s\nVIU_RFID_BROWSER_SECRET=%s\nVIU_RFID_MAP=/viu-rfid/rfid-users.json\nVIU_AUTOMATION_SECRET=%s\n' \
  "$(cat /etc/printstash-viu/reader.secret)" "$(cat /etc/printstash-viu/browser.secret)" \
  "$(cat /etc/printstash-viu/automation.secret)" > "$envfile"
chmod 0600 "$envfile"
# Archive must contain this explicitly tagged image; do not pull.
docker load -i "$image"
test "$(docker image inspect -f '{{.Architecture}}' printstash-viu:rfid)" = arm64
override="$(dirname "$compose")/compose.viu-rfid.yml"
cat > "$override" <<'YAML'
services:
  printstash:
    image: printstash-viu:rfid
    env_file:
      - /etc/printstash-viu/backend.env
    volumes:
      - /var/lib/printstash-viu/rfid:/viu-rfid:ro
YAML
docker compose -f "$compose" -f "$override" config --quiet
# Preserve existing volumes, network and base configuration. Never remove data.
install -m 0644 "$bundle/printstash-rfid.service" /etc/systemd/system/printstash-rfid.service
systemctl daemon-reload
# Save a consistent data backup while the existing server is stopped.
backup="/var/backups/printstash-viu/$(date +%Y%m%d-%H%M%S)"
install -d -m 0700 "$backup/data"
docker compose -f "$compose" stop printstash
if ! docker cp "$cid:/data/." "$backup/data"; then
  docker compose -f "$compose" start printstash
  exit 1
fi
cp -p "$compose" "$backup/"
docker compose -f "$compose" -f "$override" up -d --pull never printstash
install -d -m 0755 -o kiosk -g "$(id -gn kiosk)" /home/kiosk/.config/labwc
autostart=/home/kiosk/.config/labwc/autostart
if [[ -f "$autostart" ]]; then cp -p "$autostart" "$backup/autostart"; fi
cat > "$autostart" <<'SH'
#!/bin/sh
(
  while true; do
    /usr/bin/python3 /opt/printstash-viu/kiosk_credentials.py browser
    sleep 2
  done
) &
SH
chown kiosk:"$(id -gn kiosk)" "$autostart"
chmod 0755 "$autostart"
bash "$bundle/kiosk_lockdown.sh"
systemctl enable --now printstash-rfid.service
printf 'Installed. Backup: %s\nCompose override: %s\nReboot to start updated kiosk.\n' "$backup" "$override"
