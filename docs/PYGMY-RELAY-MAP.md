# Relay map: bambu_mcp -> Pygmy (JSON-RPC)

Goal: ONE MQTT session per printer, owned by Pygmy (running on tommaso-eve, http://100.73.141.66:8765).
bambu_mcp keeps its job layer (jobs.py), slicing (transfer.slice_model), MCP tool surface and safety flags,
and talks to Pygmy instead of the printers. Selected with `BAMBU_BACKEND=pygmy` (default `mqtt` = old
behaviour, untouched). Rollback = unset the variable.

## Spine (bambu_mcp)
server.py tools -> Service (service.py) -> `PrinterConn` (mqtt.py: MQTT) + FTPS (transfer.py).
Only `Service.conn()` builds the connection, so a look-alike `PygmyConn` (pygmy_conn.py) is injected there.
Consumers of the connection: `ensure() pushall() state() age() send_command() last_reply`.
`mqtt.summarize/preflight/trays_of` read a raw `{"print": {...}}` dict -> `PygmyConn.state()` synthesizes it
from Pygmy `status`, so summarize/preflight/_watch run unchanged.

## Spine (Pygmy, src/pygmy/server.py, main 64d90dd)
JSON-RPC `POST /` `tools/call`, Bearer token. 61 agent tools. Controls need `idempotency_key`.
Dangerous actions are two-step: `prepare_*` -> `confirm_token` (TTL 120 s, TOKEN_TTL_S) -> `confirm_*`.
Print start: `PUT /upload/<name>.gcode.3mf` -> {file_id} -> `prepare_print_start(printer,file_id[,slot])`
(plate photo + summary + confirm_token) -> user says yes -> `confirm_print_start(printer,token,key)`.

## Routes (tool -> Pygmy)
| bambu_mcp | route |
|---|---|
| list_printers / printer_status / ams_info | `status` (+ `ams`, `ams_units`), mapped to raw shape |
| pause, resume | `pause`, `resume` (+key) |
| stop (confirm=true) | `prepare_stop` + `confirm_stop` (user approval already given by confirm=true) |
| send_gcode (confirm=true) | `prepare_gcode` + `confirm_gcode` |
| set_light | `set_light(on, light)` |
| set_speed | `set_print_speed(level 1-4)` |
| print_3mf / slice_and_print / print_sd_file | preflight here -> upload to Pygmy -> `prepare_print_start`; job ENDS at `awaiting_confirm` (photo_url, token). New tool `confirm_print(confirm=true)` -> `confirm_print_start` + watch job |
| watch_print / job_* / recent_events | unchanged (poll `status` through PygmyConn.state(), 2 s cache) |
| sd_list | unchanged (FTPS read-only, no MQTT) |

## Known gaps / decisions
- Print start is human-confirmed by Pygmy's design (plate must be clear); relay keeps that: no silent start.
- Token TTL 120 s: `prepare_print` tool re-issues it from the job's file_id.
- Multi-colour (list of trays): `slot` is not forced; Pygmy picks nearest colour. One tray -> slot name.
- Pygmy `material` can read `TPU-AMS` where Bambu raw says `TPU`: expect_filament compares as given.
- Pygmy rejects names not matching `[\w.-]{1,120}\.gcode\.3mf`: remote name is forced to `.gcode.3mf`.

## ai-intuition (written before measuring)
Claim: Pygmy `status` carries every field summarize/preflight/_watch read, and Pygmy's `.gcode.3mf` upload
accepts bambu_mcp's Orca-CLI output, so the relay needs no change to jobs.py.
Rival: upload rejects Orca-CLI 3mf (missing metadata) or tray/material naming breaks preflight.
Predictions (pending -> see RESULTS below):
 P1 printer_status via relay equals Pygmy status for p1s (state FINISH, 256/256 layers) - pending
 P2 trays map: Pygmy B1..B4 -> tray 4..7 - pending
 P3 upload of a real sliced 3mf succeeds and prepare_print_start returns confirm_token + photo - pending
 P4 no second MQTT client from nativedev is opened (ss shows 0 sessions to :8883) - pending

## Fallback (added 2026-11-29)
`BAMBU_BACKEND=auto` (default): Pygmy when `~/.config/bambu_mcp/pygmy.json` exists and the server answers
(`list_printers` probe, 3 s, verdict cached 8 s); otherwise direct MQTT, opened lazily. When Pygmy is back the direct
session is closed first. Triggers: connection refused / unreachable / timeout / HTTP 502-504. HTTP 401/403 is NOT
"absent": it is reported. A command that may already have reached Pygmy is never replayed on direct MQTT.
Print start in fallback = the old direct flow (no plate-photo confirmation, that exists only in Pygmy).
NOT covered: Pygmy up but without a live link to ONE printer (status says `pygmy_link: false`); no fallback there,
on purpose (a second session would fight Pygmy's own reconnects).

## RESULTS (measured 2026-11-29, read-only)
P1 CONFIRMED  printer_status p1s via relay: backend=pygmy, FINISH, 256/256.
P2 CONFIRMED  trays 4:ASA 5:ASA 6:TPU-AMS 7:PETG-CF (B1..B4 -> 4..7); a1mini 0..3.
P3 PARTIAL    upload of a real Orca-CLI 3mf accepted, facts parsed (P1S, ASA, 1036 s, 1.74 g);
              prepare_print_start refused "printer is not connected" (Pygmy<->printer link was down):
              prepare + confirm NOT exercised end to end. Test file removed from Pygmy.
P4 CONFIRMED  0 direct MQTT sessions from nativedev while the relay was used.
Unit tests: 39 pass (8 new: mapping, command translation, fallback, realign, no-replay, strict).
Open: Pygmy<->P1S/A1 mini sessions drop ~27 s after connect and alternate (one printer up at a time).
