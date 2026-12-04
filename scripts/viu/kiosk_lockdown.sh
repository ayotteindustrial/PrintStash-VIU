#!/bin/bash
# Dedicated Wayland session; no desktop panel, file manager or application menu.
# Maintenance: Ctrl+Alt+F3, then log in as engineering.
set -euo pipefail
test "$(id -u)" = 0
for cmd in labwc lightdm python3 chromium systemctl; do command -v "$cmd" >/dev/null; done
id kiosk >/dev/null
id engineering >/dev/null
if id -nG kiosk | grep -Eq '(^| )(sudo|docker|adm|disk|input)( |$)'; then
  echo "Refusing to configure a privileged kiosk account" >&2
  exit 1
fi
# Check existing LightDM configuration before changing the automatic session.
# Do not silently switch a different account to automatic login.
current="$(lightdm --show-config 2>&1)"
if ! grep -Eq '^[[:space:]]*([A-Z]+[[:space:]]+)?autologin-user[[:space:]]*=[[:space:]]*kiosk[[:space:]]*$' <<< "$current"; then
  echo "Expected existing LightDM autologin-user=kiosk; configure this first." >&2
  exit 1
fi
test -x /opt/printstash-viu/kiosk_credentials.py
install -d -m 0755 /etc/printstash-viu/labwc /usr/share/wayland-sessions /etc/lightdm/lightdm.conf.d
dir=/etc/printstash-viu/labwc
# Explicit bindings prevent Labwc from falling back to its default bindings.
# A dedicated config directory also prevents Raspberry Pi desktop autostart.
cat > "$dir/rc.xml" <<'XML'
<?xml version="1.0"?>
<labwc_config>
  <keyboard>
    <keybind key="A-F4"><action name="None"/></keybind>
    <keybind key="A-F3"><action name="None"/></keybind>
    <keybind key="W-Return"><action name="None"/></keybind>
    <keybind key="A-Tab"><action name="None"/></keybind>
    <keybind key="A-Space"><action name="None"/></keybind>
    <keybind key="Super_L" onRelease="yes"><action name="None"/></keybind>
    <keybind key="Super_R" onRelease="yes"><action name="None"/></keybind>
  </keyboard>
  <mouse>
    <context name="Desktop">
      <mousebind button="Right" action="Press"><action name="None"/></mousebind>
      <mousebind button="Middle" action="Press"><action name="None"/></mousebind>
    </context>
  </mouse>
</labwc_config>
XML
cat > "$dir/menu.xml" <<'XML'
<?xml version="1.0"?>
<openbox_menu><menu id="root-menu" label="Kiosk"/></openbox_menu>
XML
for file in autostart shutdown environment xinitrc; do
  printf '# Dedicated VIU session: no desktop startup hooks.\n' > "$dir/$file"
done
chmod 0644 "$dir/"*
cat > /opt/printstash-viu/kiosk-supervisor <<'SH'
#!/bin/sh
[ "$(id -un)" = kiosk ] || exit 1
while true; do
  /usr/bin/python3 /opt/printstash-viu/kiosk_credentials.py browser
  sleep 2
done
SH
cat > /opt/printstash-viu/kiosk-session <<'SH'
#!/bin/sh
[ "$(id -un)" = kiosk ] || exit 1
# Do not run labwc-pi, startlxde, lxsession or desktop autostart programs.
export XDG_CURRENT_DESKTOP=VIU-Kiosk
export XDG_SESSION_TYPE=wayland
exec /usr/bin/labwc -C /etc/printstash-viu/labwc -S /opt/printstash-viu/kiosk-supervisor
SH
chmod 0755 /opt/printstash-viu/kiosk-session /opt/printstash-viu/kiosk-supervisor
cat > /usr/share/wayland-sessions/viu-kiosk.desktop <<'DESKTOP'
[Desktop Entry]
Name=VIU Chromium Kiosk
Comment=Dedicated PrintStash kiosk
Exec=/opt/printstash-viu/kiosk-session
TryExec=/opt/printstash-viu/kiosk-session
Type=Application
DesktopNames=VIU-Kiosk
DESKTOP
chmod 0644 /usr/share/wayland-sessions/viu-kiosk.desktop
# Override only automatic login session on the local seat; normal manual logins
# and the engineering desktop retain their existing default session.
conf=/etc/lightdm/lightdm.conf.d/99-viu-kiosk.conf
backup=/var/backups/printstash-viu/kiosk-lightdm
install -d -m 0700 "$backup"
if [[ -f "$conf" && ! -f "$backup/99-viu-kiosk.conf" ]]; then
  cp -p "$conf" "$backup/"
fi
cat > "$conf" <<'CONF'
[Seat:seat0]
autologin-session=viu-kiosk
CONF
chmod 0644 "$conf"
# Verify the new setting is visible to LightDM. A site-specific override may
# still need to be removed by the administrator before restarting LightDM.
effective="$(lightdm --show-config 2>&1)"
if ! grep -Eq '^[[:space:]]*([A-Z]+[[:space:]]+)?autologin-session[[:space:]]*=[[:space:]]*viu-kiosk[[:space:]]*$' <<< "$effective"; then
  if [[ -f "$backup/99-viu-kiosk.conf" ]]; then
    cp -p "$backup/99-viu-kiosk.conf" "$conf"
  else
    rm -f "$conf"
  fi
  echo "LightDM configuration conflicts with VIU autologin session; no restart performed." >&2
  exit 1
fi
passwd -S kiosk
systemctl enable getty@tty3.service
echo "Kiosk session configured. Reboot to activate; no active desktop was stopped."
echo "Maintenance: Ctrl+Alt+F3; log in as engineering. Test escape paths on the Pi."
