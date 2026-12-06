# VIU three-bay controller specification

Design specification only; these behaviors supersede the current starter flows when implemented. Apply each indexed variable independently to Larry (printer ID 1), Curly (3), and Moe (4). GPIO numbers are BCM, provisional pending wiring and RFID pin verification.

## Inputs

| Variable | Type | Source / BCM |
|---|---|---|
| rfid_success | Event | PrintStash |
| rfid_failure | Event | PrintStash |
| authenticated | Boolean | PrintStash |
| session_timeout | Event | PrintStash |
| user_id | Integer / nullable | PrintStash |
| printer_status[3] | Enum | PrintStash |
| print_progress[3] | Float 0–1 | PrintStash |
| button_pressed[3] | Boolean | 5, 6, 13 |
| door_open[3] | Boolean | 23, 24, 4 |

Printer statuses: ready, printing, paused, error, offline, unknown.

## Outputs

| Variable | Type | Destination / BCM |
|---|---|---|
| button_led[3] | Boolean | 17, 27, 22 |
| door_unlock[3] | Boolean | 16, 20, 21 |
| led_strip[3] | RGB array | TBD |
| buzzer | Boolean | 26 |
| print_enabled[3] | Boolean | PrintStash |
| security_trigger | Event | Python script (TBD) |

## Internal variables

| Variable | Type | Default |
|---|---|---|
| led_count[3] | Integer | Configurable |
| led_filled[3] | Integer | 0 |
| unlock_duration | Integer | 10 seconds |
| door_warning_delay | Integer | 60 seconds |
| beep_interval | Float | 0.5 seconds |
| door_open_time[3] | Timestamp / nullable | Null |
| authorized_access[3] | Boolean | False |
| bed_clear[3] | Boolean | False |
| warning_acknowledged[3] | Boolean | False |
| timeout_warning[3] | Boolean | False |

## Pseudocode

### Authentication

```text
RFID success → authenticate user
RFID success → beep once
RFID failure → beep three times
Session ends → extinguish button LEDs
Session ends → lock doors
```

### Door access and printing

```text
Authenticated AND printer ready AND NOT bed_clear → blink button LED
Authenticated AND printer ready AND bed_clear → solid button LED
Button pressed AND authenticated AND printer ready AND door closed → unlock for 10 seconds
Door opens during authorized unlock → authorized_access = TRUE
Door opens → bed_clear = FALSE
Door closes following authorized access → bed_clear = TRUE
Door closes → lock door
Print starts → bed_clear = FALSE
Print completed or cancelled → bed_clear = FALSE
Print enabled = printer ready AND bed_clear AND door closed
```

### Security

```text
Unauthorized door opens → execute security.py once per opening
```

Pass printer ID, timestamp and current user ID if available. Script implementation TBD.

### WS2812 lighting

```text
Error → blink RED
Paused → solid YELLOW
Door open OR awaiting bed clearance → blink WHITE
Ready AND bed_clear → solid GREEN
Printing → floor(led_count × print_progress) pixels BLUE
Offline OR unknown → strip OFF
```

### Audible warnings

```text
Door opens → start timer
Door open > 60 seconds AND NOT acknowledged → repeat beep
Corresponding button pressed → acknowledge warning
Session times out AND door open → repeat beep
Door closes → reset timer and warnings
Timeout warning → override acknowledgement
```

## Backend integration to design

- Extend the existing authenticated read-only automation feed with normalized, nullable live print progress.
- Add a separate restricted controller-write interface to report door and access-cycle/interlock state per printer. Keep RFID/browser credentials separate. Include controller heartbeat and sequence/epoch checks; deny new starts for unknown, stale or disconnected controller state.
- Enforce interlock at every backend path that can start a print, including direct send-and-start, existing printer files, and queued dispatch. Atomically reserve/consume the clearance on start; no double dispatch. Reset after completion, cancellation, or invalid controller state. Decide treatment of existing queued requests and retries explicitly.
- Expose the interlock state to the UI so students can understand why dispatch is blocked. No raw GPIO configuration in PrintStash.
- Test direct and queued dispatch, controller restart, stale state, unauthorized access, timeout, and concurrency.
- Confirm actual RFID pin assignments before wiring. GPIO 4 replaces previously proposed GPIO 25 to avoid the standard RC522 reset pin. WS2812 physical data pins and driver remain TBD.
- Door open/close is a procedural confirmation, not proof that the bed is physically clear. A fixed ten-second maximum energization must be observed even if the door is open; confirm the actual latch duty rating. This is not a safety-rated interlock and cannot prevent starts performed directly through Moonraker or the printer's own controls. Security script and lighting precedence in overlapping states remain to be finalized.

No implementation changes in this specification commit.


## Backend protocol (implemented on feature branch)

When enabled by `VIU_INTERLOCK_ENABLED=1`, the three-bay deployment uses a separate shared SQLite database at `/data/viu-interlock.sqlite3`. API startup clears old authority. A five-second heartbeat lease is required; losing the lease, changing controller epoch, observing a non-ready printer, or opening the door invalidates clearance.

POST /api/v1/auth/rfid/automation/interlock/{printer_id} with header X-VIU-Interlock-Secret (separate from the read-only token). Body fields: server_epoch (from read feed), controller_epoch (random per Node-RED startup/feed restart), sequence (per printer, starts at 0, strictly increases), door_open (boolean), access_id (unique random identifier of an authorized opening, null otherwise). Send initial closed baseline, then authorized open with a new access ID, then closed with same ID; heartbeat closed/open state at least once per second. Send every edge, not only a sampled heartbeat. After reconnect/reset use a new controller epoch and sequence zero. Door state unknown must not be reported as closed. Backend accepts the access ID as a trusted attestation from Node-RED, not independent RFID verification. The read feed adds print_progress (nullable 0–1) and interlock state; the authenticated printer status response adds interlock when enabled.

A clearance is printer-wide and single-use. The first eligible manual or queued start consumes it atomically immediately before the provider start. A provider failure does not restore it. Queued jobs remain queued while clearance is missing; if lost during upload they are requeued. Upload-only does not consume clearance. UI rendering and Node-RED event/heartbeat wiring are implemented on this branch. Hardware testing remains outstanding; deploy the backend and updated controller together (starts remain blocked until valid door inputs and cycle reports arrive). Direct printer controls remain outside this application-level interlock.

Missing controller sequence numbers invalidate clearance. Before issuing a start, the backend additionally queries live provider readiness and consumes clearance only after that query succeeds.

Unlock reservation: the controller reports a closed door with unlock_requested=true and a new access ID, then waits for unlock_allowed=true with the matching unlock_id before energizing the latch. This invalidates any existing clearance before unlocking. The start path reserves the printer at consumption until active printing is observed; if a start fails or its outcome is ambiguous before the printer reports active, the bay remains blocked pending administrator investigation and backend restart. Never clear an ambiguous start by merely opening the door.

The frontend displays door controller health and clearance on printer cards, details, and selected send targets. It refreshes enabled interlocks once per second; backend enforcement remains authoritative. Strip lengths default to zero pending configuration, and the security hook is a local logging stub.
