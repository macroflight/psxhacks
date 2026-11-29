# frankenpush changelog

## 1.11.0 (2026-11-29)

- **Flight Centre's Cargo is retired: frankencargo loads PSX.**
  frankenpush no longer sets PSX's zero fuel weight, CG and cargo doors
  for Flight Centre, and no longer sends the cargo fields in its
  telemetry. Instead it passes Trips from Flight Centre's new Cargo page
  to frankencargo's standby slot, and tells Flight Centre which sims run
  a frankencargo. `--allow-cargo-loading` does nothing any more (remove
  it from your start-script settings).

## 1.10.0 (2026-11-28)

- **Flight Centre's cargo loading is refused while frankencargo runs.**
  When frankenpush hears the new psxhacks addon frankencargo on the network,
  it no longer takes Flight Centre's cargo commands (ZFW, CG, doors, the
  tail-tip warning) and says so in large warnings, so the two can't fight
  over PSX. Three minutes after frankencargo was last heard, Flight
  Centre's commands are accepted again.

## 1.9.0 (2026-11-27)

- **New telemetry field `weight_unit`:** PSX's weight unit setting, "kg"
  or "lb", for Flight Centre's cargo pages.
- **New: the tail tip lifts the nose.** When Flight Centre's tail-tip
  warning arrives while the aircraft is parked, frankenpush raises PSX's
  pitch smoothly to about 12 degrees, holds it for 5 s and lets PSX
  settle back down (`--allow-cargo-loading`). See docs/frankenpush.md.
- **Fix: `engines_running` said 4 on a cold and dark aircraft.** It counted
  PSX's EngRunt, which reads 8 for an engine that has never run; it now
  counts the fuel control switches in RUN.

## 1.8.0 (2026-11-24)

- **New: cargo loading for Flight Centre's Cargo page
  (`--allow-cargo-loading`, opt-in).** On the ground Flight Centre may set
  PSX's zero fuel weight and CG after each loading step, and open and close
  the nose and cargo doors one by one (only while an EXT PWR or APU GEN is
  available, powering the cargo handling bus). The telemetry reports the
  weights, CG, fuel per tank, refuelling, cargo doors and power. When
  Flight Centre's simulation tips the aircraft onto its tail (PSX can't),
  a red FLIGHTCENTRE EICAS warning with MASTER WARNING tells the crew to
  look at Flight Centre. See docs/frankenpush.md.
- **Telemetry for unloading at the destination:** `on_ground`,
  `parking_brake`, `engines_running` (0-4) and `beacon_on`, with or
  without `--allow-cargo-loading`, sent at once while parked when one
  changes. Flight Centre starts unloading when the aircraft is parked with
  the brake set, engines off and the beacon off.
- **Cargo loading: entry door 1L** (`entry_1l` in `cargo_state` and
  `cargo_doors`): Flight Centre opens it for the ground crew and closes it
  once the loadsheet is accepted; it needs no cargo handling bus power.
  The log shows a written ZFW in kg as well as lb.

## 1.7.0 (2026-11-21)

- **`--logon-code-file FILE`:** the logon code from a file, so it isn't in
  the process list or the start script (the same file frankenweather's
  `--logon-code-file` reads).
- **The remembered logon code is kept per portal** (`--portal-url`), so a
  test site's code is never sent to the live Flight Centre. An existing
  remembered code goes on working with the portal you start frankenpush
  with next.
- **The weather is no longer in the Flight Centre telemetry:** frankenweather
  now sends its own, fuller flight report to Flight Centre (same logon code),
  so frankenpush's `weather` part (zones, CBs, turbulence) is gone.
- **Formation autopilot: FLCH and Flight Centre's V/S.** Altitude changes
  are flown the way Flight Centre commands: FLCH for big changes (the
  speed held by pitch), V/S at its rate (500-3,000 ft/min) for small ones
  and for following a climbing or descending lead, switching to FLCH if
  the speed runs away, and ALT HOLD near the altitude. The status reports
  the actual V/S and mode. FLCH is now an accepted pitch mode; an older
  Flight Centre still gets V/S at 1,000 ft/min.
- **New: frankenweather's weather goes to Flight Centre.** The telemetry
  now has a `weather` part: the weather zones, every CB (position, tops,
  drift, anvil) and the turbulence right now, from frankenweather, when it
  changes. Needs this version's frankenrouter.

## 1.6.0 (2026-11-13)

- **Formation autopilot: LEAD TOO SLOW.** A lead slower than we can fly
  (its ground speed needs an IAS below our minimum) is refused, and after
  20 s of it an engagement stops, instead of overrunning the slot and
  weaving behind it.
- **Logon code no longer accepted:** when Flight Centre refuses a logon code
  that worked earlier in the same run (the sim was deleted or got a new code),
  the log says so plainly instead of the generic "rejected" message.
- **Telemetry: `frankenpush_version`** in every full message, so Flight
  Centre (and its API) can show which version a sim runs.

- **Fix: telemetry `pitch_deg` and `bank_deg` are now in degrees.** They were
  a tenth of the real angle (PSX's unit is 1e-5 rad, divided as if 1e-6);
  Flight Centre's "My sim" page now shows the right values.

- **New (opt-in): formation autopilot.** With `--formation-autopilot`,
  PinguEye's airborne station can fly the aircraft into formation with
  another one: frankenpush turns the MCP heading, speed, altitude and V/S
  knobs (altitude changes in V/S at 1,000 ft/min) while the crew has CMD C
  engaged with SPD, HDG SEL, ALT or V/S and the bank limit at AUTO, and
  stops at once on any pilot input, an autopilot disconnect or 10 s without
  guidance (printed on PSX's printer). See docs/frankenpush.md.
- **Formation autopilot: weight-aware limits and fixes from the first live
  tests.** The minimum speed follows weight and altitude (VREF30 + 80 kt,
  1.3 g buffet), it never climbs above the altitude where a 1,000 ft/min climb
  is still possible, and a V/S climb losing speed is stopped with ALT HOLD;
  the limits are reported to Flight Centre. Fixed false "PILOT OVERRIDE"
  stops: a command arriving while the last one's knob turns were still being
  sent double counted them. The log says what an override was.
- **Fix: formation autopilot "REFUSED – TOO LOW" at FL360** near an island:
  PSX's terrain elevation (Elev) is in feet x 100 and was read as feet.
  Refusals are now logged with the heights, also for a new engagement.
- **Telemetry: `gs_kt`, `trk_deg`, `mag_var_deg` and `pressure_alt_ft`**
  (ground speed, true track, magnetic variation, pressure altitude) for Flight
  Centre's formation geometry; the formation autopilot's MCP speed never ends
  up above the Mach/IAS limit (it showed .853 with the 0.85 limit).
- **PinguEye on the ground:** when PinguEye's operator switches the radar on
  while the aircraft is on the ground (`on_ground` in Flight Centre's
  request), the traffic is sent on the ground too.

- **New (opt-in): PinguEye traffic.** With `--vpilot-api ws://<vPilot
  PC>:10781/api/v1/events`, frankenpush sends Flight Centre's PinguEye the
  traffic vPilot knows about (from the PSX.NET.vPilot plugin's event stream):
  a complete snapshot every few seconds while Flight Centre asks for it and
  the aircraft has been airborne for 10 s, then one final "radar off". See
  docs/frankenpush.md.

## 1.5.0 (2026-11-10)

- **Change: console log times are UTC**, marked with a Z (e.g. `14:05:31Z`), like every psxhacks log.

- **New: VATSIM status from Flight Centre.** Flight Centre's
  `vatsim_status` (is this sim online on VATSIM as a pilot) is logged when
  it changes and relayed to the PSX network as
  `addon=FRANKENPUSH:VATSIM:<the same JSON>` for other add-ons.

## 1.4.0 (2026-10-20)

- **New feature: "join Discord voice chat?" doorbell from Flight
  Centre.** `flight_deck_doorbell` now takes an optional `call` field:
  `"crew_rest"` places a PA CREW REST cabin call (`Qi102=44`), while no
  `call` field keeps the original PARTY LINE call (`Qi102=07`). Unknown
  `call` values are logged and dropped. Both call types are reported as
  resolved to Flight Centre the same way, once the crew clears the call.
- **New feature: print on PSX's own printer from Flight Centre.** A
  `{"type": "psx_print", "text": ...}` message prints `text` directly
  on PSX's printer (`PrinterText`), without frankenprint.
- **Removed: Flight Centre flight info and checklists.** frankenpush no
  longer relays `flight_plan`/`link_status` into the router as FRDP
  FLIGHTINFO, and no longer syncs checklist ticks or scratchpad edits
  back to Flight Centre (`checklist_toggle`/`scratchpad_update`). The
  matching router `/flightinfo` page was removed in the same change.

## 1.3.1 (2026-10-18)

- **Fix: the doorbell-cleared handler
  (`asyncio.ensure_future(self._resolve_doorbell_after_delay())`) never
  kept a reference to the resulting Task** - an exception during the
  10s delay would be silently dropped until (and unless) the Task was
  garbage-collected. Routed through a new `_track_task()` helper
  instead, which keeps the Task alive in `self._fire_and_forget_tasks`
  and logs any exception via a done-callback.

## 1.3.0 (2026-10-17)

- **New feature: flight deck door status for Flight Centre's status
  display.** Watches `FltDkDoorTurn` (`Qh419`) for a switch movement to
  UNLOCK (`0`) or LOCK (`2`) - `1` (the spring-back to neutral) is
  ignored - and pushes `{"type": "flight_deck_door", "locked": ...}` to
  Flight Centre immediately over the existing `/ws/push` connection (same
  immediate-delivery path as `checklist_toggle`/`scratchpad_update`),
  every time, not only on a change (Flight Centre treats a LOCK arriving
  while a doorbell request is pending as a rejection of that request,
  even if the door was already locked). `locked` is a tri-state integer
  (`0`=unknown, `1`=unlocked, `2`=locked, frankenpush's own encoding, not
  a passthrough of `Qh419`'s raw wire values), also sent as
  `flight_deck_door_locked` in every regular telemetry update for resync
  after a reconnect. Also sends the master router's own simulator name
  as `master_sim_name` (delta-tracked, alongside `connected_sim_names`),
  since Flight Centre's status-display name lookup needs it and
  `connected_sim_names` deliberately excludes it.
- **New feature: "ring the flight deck doorbell" from Flight Centre's
  status display.** On a `{"type": "flight_deck_doorbell"}` message from
  Flight Centre, places a fake cabin call in PSX (`Qi102=07`, shows
  "PARTY LINE" on the cabin call display) - the crew clears it as usual
  by switching their mic selector away from CAB. Once `Qi102` is seen
  reset back to `0` (confirming the call was cleared), sends
  `{"type": "flight_deck_doorbell_resolved"}` to Flight Centre 10s later
  so its status display can reset the "ring the doorbell" button. A
  rejection (crew denies via the lock switch instead) is handled
  entirely by Flight Centre from the `flight_deck_door` event above, so
  nothing extra is sent for that case. See `~/to-psxhacks.md` for the
  full Flight Centre side of this contract.
- **New: seatbelt sign state for Flight Centre's status display.**
  Watches `Seatbelts` (`Qh421`) and, whenever the derived on/off state
  actually changes (unknown -> known counts as a change), pushes
  `{"type": "seatbelt_signs", "on": ...}` immediately, plus the current
  state as `seatbelts_on` in every regular telemetry update. `on`/
  `seatbelts_on` are `true` when `Qh421==2`, else `false`.
- **New: initial status sent right on connecting (or reconnecting) to
  Flight Centre.** The currently-known door lock and seatbelt sign
  state (possibly still "unknown"/`null` if PSX hasn't reported anything
  yet) now goes out immediately on the push WebSocket as soon as it's
  established, instead of only with the first regular telemetry update -
  which additionally doesn't happen at all until PSX has reported a
  position fix. Any outstanding doorbell request is also forgotten on
  every (re)connect, matching Flight Centre resetting its own button
  state the same way - otherwise a stale request from a previous
  connection could fire a `flight_deck_doorbell_resolved` nobody is
  tracking anymore.
- **New feature: simulated "flight deck curtain" for freighter variants.**
  The Freighter and Freighter ER variants (`CfgVariant`/`Qi0` `1`/`3` -
  confirmed live across all 5 variants: `0`=Combi, `1`=Freighter,
  `2`=Passenger, `3`=Freighter ER, `4`=Passenger ER) have no flight deck
  door lock and a limited intercom. Sends `is_freighter` (delta-tracked
  in telemetry, plus an immediate `{"type": "is_freighter", ...}` event,
  though it shouldn't change mid-flight) so Flight Centre can show a
  curtain indicator instead of the door lock status for these. The crew
  opens the curtain by pressing "U/D" on the limited intercom panel
  (`CallPanel`/`Qh413==0`, confirmed live to be a momentary pulse and
  never seen during the normal `flight_deck_doorbell` call-clearing
  sequence); frankenpush simulates it auto-closing 60s after the most
  recent press (each press restarts the countdown; there's no described
  way to close it early). Sent as `flight_deck_curtain_open` in
  telemetry and an immediate `{"type": "flight_deck_curtain", "open":
  ...}` event, following the same immediate+telemetry+initial-status
  pattern as the door lock and seatbelt signs.
- **New feature: "send a message to the crew" from Flight Centre's
  status display.** On a `{"type": "crew_message", "sim_name": ...,
  "text": ...}` message, broadcasts `addon=FRANKENPRINT:<sim
  name>:<text>` onto the PSX network (newlines in `text` become `^`,
  matching `PrinterText`'s line format) - printed by `frankenprint.py`
  1.1.0's new `--sim-name` option. Both fields are required; the
  message is dropped (logged, not queued/retried) if either is empty or
  there's no live PSX connection.

## 1.2.0 (2026-10-16)

- **New feature: print the WorldFlight passenger manifest** (same
  `--worldflight-shop-alerts` opt-in, no new CLI option). Once an FMC
  route matching a WorldFlight leg is loaded, the aircraft is stationary,
  and the final boarding door (L1 or L2) has been open and then closed
  again, fetches the seat/name list from flightofthepenguins.se and
  prints it on the AIDS printer - header, a `"<N> OF 76 SEATS SOLD"`
  line, then one line per sold seat, or `"NO PASSENGERS"` if nobody
  bought a ticket for that leg. Printed once per route load; re-arms when
  the FMC route is cleared.
- **Bug fix: the manifest could print as soon as the route loaded, before
  boarding had even started** - the readiness check only required L1/L2
  to be *currently* closed, which looks identical to "closed because
  boarding hasn't started yet" and "closed because boarding just
  finished." Now also requires having actually observed L1 and/or L2
  open at some point since the route was loaded before a closed reading
  counts as "ready."
- `DoorOpenBits` (`Qi180`) bit mapping (L1=bit3, L2=bit5) confirmed live
  against a real PSX session, door by door.

## 1.1.0 (2026-10-03)

- **New feature: NOOT! shop purchase alerts** (opt-in,
  `--worldflight-shop-alerts`, interval configurable with
  `--worldflight-shop-check-interval`, default 60s). Polls the WorldFlight
  musical web shop's sales API; on startup it remembers the highest
  purchase id already seen so purchases made while the sim was offline
  are ignored. Each new purchase is alerted one at a time: sends a
  master warning (`Qs418`/`FreeMsgW`, e.g. `(MERCH: 41)` or
  `(TICKET: 178)`), then waits for either side's master warning/caution
  reset switch (`MastWarnCp`/`MastWarnFo`, `Qh114`/`Qh115`) to be
  pressed before clearing it.
- The `name=`/`clientName=` messages sent to PSX now include the addon's
  version number, matching every other addon - makes it easier to tell
  what's actually running from the PSX client list.
