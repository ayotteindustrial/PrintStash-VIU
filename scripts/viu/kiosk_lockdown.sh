#!/bin/bash
# Install restrictions for the dedicated kiosk account only.
# Administrator access: Ctrl+Alt+F3, log in as engineering, then sudo.
set -euo pipefail
test "$(id -u)" = 0
id kiosk >/dev/null
id engineering >/dev/null
if id -nG kiosk | grep -Eq '(^| )(sudo|docker|adm|disk|input)( |$)'; then
  echo "Refusing to configure a privileged kiosk account" >&2
  exit 1
fi
dir=/home/kiosk/.config/labwc
install -d -m 0755 -o kiosk -g "$(id -gn kiosk)" "$dir"
if [[ -f "$dir/rc.xml" && ! -f "$dir/rc.xml.pre-viu" ]]; then
  cp -p "$dir/rc.xml" "$dir/rc.xml.pre-viu"
fi
# No default compositor shortcuts, application menu or desktop launchers.
# Keep system VT switching available for password-protected maintenance.
cat > "$dir/rc.xml" <<'XML'
<?xml version="1.0"?>
<labwc_config>
  <keyboard>
    <keybind key="A-F4"><action name="None"/></keybind>
    <keybind key="W-Return"><action name="None"/></keybind>
    <keybind key="A-Tab"><action name="None"/></keybind>
  </keyboard>
  <mouse/>
</labwc_config>
XML
chown kiosk:"$(id -gn kiosk)" "$dir/rc.xml"
chmod 0644 "$dir/rc.xml"
# A dedicated kiosk session must not launch a panel, desktop manager or terminal.
# The existing per-user autostart runs only the Chromium supervisor.
# Prevent student access to the kiosk's stored browser secret through a shell:
# account login must remain password protected outside LightDM autologin.
passwd -S kiosk
systemctl enable getty@tty3.service
echo "Maintenance: Ctrl+Alt+F3; log in as engineering. Return to the graphical VT after maintenance."
echo "Verify all keyboard shortcuts and physical access restrictions on the actual Pi."
