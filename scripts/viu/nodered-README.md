# VIU Node-RED integration

The PrintStash RFID automation GET feed is read-only and separate from reader/browser authentication. It exposes RFID session state, expiry, a bounded sequence of authentication/session events and printer state, including raw provider job state and latest tracked job. It is intentionally in-memory; restart invalidates authority. Normal password logins do not grant physical access.

Node-RED polls the local feed every 250 ms (at most one request in flight); physical inputs remain event-driven. Measure CPU utilization and latency during commissioning.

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
Test with disconnected relay power first. Confirm physical pin mapping, avoid RC522 SPI and reset pins, configure debounce, output polarity and boot-safe levels. Use external pull resistors and fail-secure hardware. Connect the GPIO input/output nodes to the provided logical link nodes and verify each bay individually. Physical access must not depend on a browser remaining responsive. The controller denies new unlocks on missing or stale feed, but hardware must independently return to its safe state if the host or Node-RED process fails. These flows are not a safety-rated guard interlock and do not stop a print already in progress if a door is forced open. Application print starts are gated by the new backend interlock. Direct printer commands bypass it.

For upgrades, stop viu-nodered with enclosure secured, then run sudo bash install_nodered.sh --update-flows. The installer backs up flows.json, replaces managed nodes by stable ID and preserves custom nodes and links. Review custom wiring before reconnecting relay power.

## Dedicated kiosk session
The PrintStash offline installer configures a root-owned VIU Chromium-only Labwc Wayland session for the existing LightDM kiosk autologin. The normal Raspberry Pi desktop is not launched by this session. Chromium restarts on exit; manual engineering access remains available on Ctrl+Alt+F3. No running session is restarted by the installer. After reboot, verify the active session, Super/Start key, desktop right-click, Alt+F4, Alt+Tab, Chromium shortcuts and recovery after browser closure. This is not a physical security boundary against unrestricted hardware access. To revert, use the engineering VT or SSH and remove /etc/lightdm/lightdm.conf.d/99-viu-kiosk.conf (or restore its backed-up original), then reboot.

## Interlock and RGB revision
The button requests an atomic backend unlock reservation before relay energization; the relay is off no later than 10 seconds after energization, including if the door remains open. Door edges and 1-second heartbeats are serialized per printer; stale acknowledgements reset the stream. Unknown limit-switch state never becomes a closed baseline. Node-RED sends the matching access ID on opening and closure. New printing requires the backend-confirmed cycle, and cannot overlap an unlock reservation. Print-start uncertainty is fail-closed until observed printing or administrator investigation.

RGB output is a logical array of RGB triplets, not a physical WS2812 driver. Configure actual strip lengths using VIU_LED_COUNT_1, VIU_LED_COUNT_3, VIU_LED_COUNT_4 in /etc/printstash-viu/nodered.env; default zero means no pixels until configured. Assign transport/data pins and test separately. Lighting precedence is error, paused, open/awaiting clearance, printing, ready, off. Auth beep patterns and the 60-second door warning are implemented; timeout warnings cannot be acknowledged while open. Unauthorized opening triggers the fixed Python hook once; the default hook only logs JSON. Existing global alarm latch and admin reset remain.
