# VIU Node-RED integration

The PrintStash RFID automation feed is read-only and separate from reader/browser authentication. It exposes RFID session state, expiry, a bounded sequence of authentication/session events and printer state, including raw provider job state and latest tracked job. It is intentionally in-memory; restart invalidates authority. Normal password logins do not grant physical access.

The separate ARM64 Node-RED workflow builds an offline runtime with the Pi GPIO nodes. After installing the updated PrintStash offline image, extract the Node-RED artifact and run `sudo bash install_nodered.sh`. It installs a dedicated non-root systemd service. Open the editor via `ssh -L 1880:127.0.0.1:1880 engineering@printerman.local`, then browse http://127.0.0.1:1880 and sign in as admin. No firewall or PrinterNet changes.

## Flow contract
- Door input: topic `door`, numeric `bay` (printer ID), boolean payload true=open.
- Button input: topic `button`, numeric `bay`, boolean payload true=pressed.
- Lock output: topic `lock`, numeric bay, boolean payload true=release. Convert to the relay's verified polarity.
- LED output: topic `led`, numeric bay, boolean payload true=illuminate.
- Buzzer output: topic `buzzer`, boolean payload true=on.
- Alarm reset: administrator-only link input with topic `alarm_reset`. All doors must be closed.
- Logical bay IDs default to 1, 3, 4 (Larry, Curly, Moe). No physical pin assignments have been made.
- Defaults: only ready printers with a snapshot may be unlocked; button opens a 10-second grant; door closure, timeout or feed loss cancels it. An unauthorized opening latches the alarm; an authorized door left open on session end warns until closed. Buzzer pulses every 0.5 s for alarms/warnings; normal authentication beeps once, rejected cards three times.
- Incidents go to the Node-RED debug panel and service journal. No persistent audit database is introduced.

## Commissioning
Test with disconnected relay power first. Confirm physical pin mapping, avoid RC522 SPI and reset pins, configure debounce, output polarity and boot-safe levels. Use external pull resistors and fail-secure hardware. Connect the GPIO input/output nodes to the provided logical link nodes and verify each bay individually. Physical access must not depend on a browser remaining responsive. The controller denies new unlocks on missing or stale feed, but hardware must independently return to its safe state if the host or Node-RED process fails. These flows are not a safety-rated guard interlock and do not prevent a print from being started while a door is open.

The Node-RED installer preserves existing flows. Back up /var/lib/viu-nodered and export flows before upgrading.
