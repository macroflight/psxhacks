# Changelog

## 1.46.1 (2026-12-29)

- A router shut down from the web interface (the Shutdown button or
  `POST /api/shutdown/yes`, as used by start scripts) now closes its
  window by itself, without waiting for Enter. Other exits (a crash,
  Ctrl-C) still wait, so the message can be read.
- `frankenrouter --help` exits after printing the help, instead of
  waiting for Enter.

## 1.46.0 (2026-12-10)

- **FrankenWeather's weather now reaches the PSX.NET EFB the way it
  reaches PSX.NET.Orchestration**, for the EFB's new weather features.
  `PSX.NET EFB For Windows` is now in the default `[filtering]
  orchestration_names`: the EFB gets FrankenWeather's CB messages
  (`addon=FRANKENWEATHER:CBS`), and the weather-zone writes with the same
  delay and the same smooth CB movement as Orchestration. A router config
  that sets `orchestration_names` itself needs the EFB's name added.

## 1.45.1 (2026-11-29)

- frankencargo and frankenpush no longer get every `addon=FRANKENCARGO`
  message twice (a client that subscribes to the router's FRDP messages
  was sent such lines both as a "frankenrouter" and by its client id).
  The same applies to FRANKENWEATHER, ground handling and the other
  messages sent to frankenrouters plus named clients.

## 1.45.0 (2026-11-28)

- **frankencargo's messages go only where they're needed.** The new
  psxhacks addon frankencargo keeps the frankencargo instances of a shared
  cockpit in step over `addon=FRANKENCARGO` messages (the active one's
  whole Trip every minute, its changes up to once a second). The router
  passes them only to the other routers, to frankencargo and to
  frankenpush, not to every client.

## 1.44.0 (2026-11-24)

- **FrankenWeather's messages also go to FrankenPush**, which puts the
  weather (zones, CBs, turbulence) into its Flight Centre upload. All of
  them, the routers' own CB feed for PSX.NET.Orchestration (CBFEED) too.
- **New: FrankenWeather's CB messages reach PSX.NET.Orchestration.** The
  router passes `addon=FRANKENWEATHER:CBS` (every CB with position, tops,
  drift and anvil) to the other routers and to the `[filtering]
  orchestration_names` clients only.
- **New: Advanced Icing toggle on `/efb`** (On/Off under SIGMETs, with a
  line saying what it's doing), for FrankenWeather's Advanced Icing
  (testing). Only shown with a FrankenWeather that has it.

## 1.43.0 (2026-11-13)

- **New: FrankenPilot on the `/services` page** (Start/Stop/Restart), like
  the other master-sim add-ons. Needs the updated `frankencontrol.py` on
  the master sim; the router page itself shows whatever FrankenControl
  reports.

- **Fix: pitch and bank in the router log's aircraft status line were 10
  times too small.** PSX sends them in units of 1e-5 rad.

- **New: the master router reports a `(ROUTER)` error when a slave router
  uses the master's simulator name.** The routers tell sims apart by
  `[identity] simulator`, so such a slave sim was taken for the master sim
  and could never get a seat, with no explanation. The error names the
  slave router; give the slave sim its own name.

- **Change: /efb says when the master router is too old for seats.** Seat
  assignment needs frankenrouter 1.42.0 or newer on the master router; an
  older master ignores the seat buttons, so a slave stayed "Observer" with
  no explanation. A slave router's /efb now shows a warning with the
  master's version instead of the buttons.

- **Change: /efb page footer.** The seat controls (slave routers only) are
  now a compact strip in the bottom row, left of the buttons, instead of a
  full-width bar at the top. The "frankenpilot" button is now
  "Frankenpilot". The "In-flight music" button is gone, and with it the
  `rest_api_efb_music_link_enabled` option (an old config that still has it
  is accepted; the setting is ignored).

## 2026-11-10: version 1.42.0

- **New: ground elevation spike filter.** On the ground and below
  40 kt, an `Elev` (Qi198) write from a client that is more than 200 ft
  from the elevation last let through is dropped, unless the aircraft
  was repositioned or a situ loaded in the last 120 s. That means a
  `load1`/`load3`, a `Qs122`, a client writing the position (`Qs121`),
  or PSX's own position jumping more than 1 nm. A changed elevation that
  keeps coming for 30 s is accepted after all. Each spike gets a WARNING
  when it starts and ends, and an `elevation_spike_dropped` (or
  `_accepted`) sim event. On 2026-11-06 at 13:09Z MSFS sent 73, 24 and
  31 ft for a parked aircraft at VOBL (2,935 ft); PSX dropped it 2,900 ft
  and crashed it.

- **Change: console log times are UTC**, marked with a Z (e.g. `14:05:31Z`), like every psxhacks log.

- **Change: `addon=FRANKENWEATHER:MSA` reaches every client** (frankenpilot),
  unlike frankenweather's other state messages, which only go to routers and
  other frankenweather instances. Small, once a minute near the airports.

- **New: VATSIM status per sim.** Each router reports its sim's VATSIM
  connection (online / offline, from the PSX.NET.vPilot plugin) and mode
  (normal / observer, from PSX.NET.VATSIM's callsign: the flight's callsign
  or that plus one letter) in ROUTERINFO, shown on `/utils/sims` and in the
  `/efb` seat strip. The master router reports an error when more than one
  sim is online as a pilot (not observer), and a warning when one is and
  another sim isn't connected. See docs/NOTES.md.
- **Fix: the vPilot plugin's status and PSX.NET.VATSIM / EFB remote control
  messages (`GEOVR.PSX.*`) no longer leave their sim.** They went upstream
  and from the master to every other sim, so each EFB saw every sim's
  PSX.NET.VATSIM.

- **New: seat assignment for shared cockpit.** The master router's
  SHAREDINFO now says which slave sim sits in the left and right seat;
  everyone else is an observer, and the master sim never has a seat.
  - `/efb` on a slave router has "I am in: Left seat / Right seat /
    Observer" buttons. Taking an occupied seat asks first; the occupant
    moves to the other pilot seat if it's free, otherwise to observer,
    and it's up to you to tell them.
  - `/utils/sims` has a Seats section to move any sim.
  - A sim that disconnects keeps its seat for 2 minutes.
  - On a seat change, a sim's own router sets PSX.NET.VATSIM's audio
    control panel (left, right, or center for observers) and, with the
    new `[seat]` config section, switches its PSX layout.
  - New FRDP message `SEAT` (see docs/NOTES.md).
- **New: `/frankenpilot` page** for the new frankenpilot add-on (virtual
  Pilot Monitoring): status, auto/on/off and per-action switches, from
  any router in a shared cockpit (docs/API.md). The router caches
  frankenpilot's `FRANKENPILOT:STATE` messages.
- **New: FRDP `YOUAREON`.** A client that sends SUBSCRIBE now gets its
  own router's sim and router name back, so add-ons know which sim they
  are on.

## 2026-11-06: version 1.41.1

- The opt-in fix for frozen vPilot traffic no longer says the cause is
  in vPilot (config, docs and the web page): it's a workaround, and the
  cause is still being investigated.

## 2026-11-06: version 1.41.0

- **New: a client can opt out of the post-connect quarantine** by
  sending `addon=FRANKENROUTER:1:NO_QUARANTINE`. For test tools that load
  a situ right after connecting; the router logs a warning for each such
  client.
- **New: SIGMET type toggles on /efb**, below the SIGMET presets: TS, TC,
  TURB, MTW, VA, ICE. A type switched off is used by neither frankenweather
  nor PSX (Normal preset). They're greyed out with Off and PSX. VA is off
  by default. Needs a frankenweather with the toggles.
- **New (temporary, opt-in): a fix for frozen vPilot traffic.**
  vPilot sometimes repeats an aircraft's last position for 20 s, or
  for minutes, while its altitude keeps changing. On TCAS such a
  target stops, climbs or descends in place, then jumps: the ghost
  targets crews have reported.
  - With `[filtering] stale_traffic_dead_reckon_seconds = 60`, a
    router fixes the traffic from its vPilot plugin client
    (`stale_traffic_client_names`, default `VPLG`) as it arrives. It
    dead-reckons a repeated position along the target's last track and
    speed, and removes a target frozen for over 60 s until it moves
    again.
  - The speed it dead-reckons with is the average of the target's last
    3 normal updates, capped by altitude (350 kt below 10,000 ft, 480 kt
    below FL250, 650 kt above). One jittery vPilot step no longer sends
    slow airport traffic off at 600+ kt. A target that's frozen from
    the moment it appears is dead-reckoned along the track vPilot sends,
    at a typical speed for its altitude.
  - Each change gets a WARNING, once when it starts and once when it
    stops.
  - It's off by default, and only a workaround: the cause of the
    frozen positions is still being investigated.
  - **Utils → Stale traffic filter** switches it on and off at runtime
    and sets its time, until the router restarts. It shows the 7 traffic
    slots (position, altitude, range and bearing), which of them are
    dead-reckoned or removed, and the recent changes, refreshed every
    5 s. It's for checking the fix while the problem is happening.

## 2026-11-05: version 1.40.0

- **Change: a router's clock difference is only a warning.** The master
  router used to raise a critical error once another router's clock was
  more than `clock_skew_critical` (120 s) off, which puts a red
  `(ROUTER)` on every sim's EICAS. A sim joining with its PC clock an
  hour off did that just before takeoff, and the crew had to disconnect
  it. Now any difference over `clock_skew_warning` (30 s) is a warning,
  shown on the router console and on every sim's `/efb` page, never on
  the EICAS. `clock_skew_critical` is no longer used.
- **New: weather-zone writes reach PSX.NET.Orchestration as late as
  PSX's radar shows them, and drifting CBs move smoothly in MSFS.** For
  the clients in the new `[filtering] orchestration_names` (default
  `PSX.NET.Orchestration`), every router delays `Wx`/`WxMode`/`Metar`
  1-7 by the delay frankenweather announces (with `--advanced-zones`,
  default 10 s), and works out a drifting zone's `WxMode` for them itself,
  5 times a second by default, from frankenweather's new
  `FRANKENWEATHER:CBFEED` messages (each drifting CB's position and drift,
  every 5 s; frankenrouters only), each with the `TimeEarth` it's for: PSX
  sends that only every ~3.5 s, and between those a drifting CB hopped
  back in MSFS. PSX and every other client get the writes as before. MSFS showed
  the CBs at once, well before the radar, and a drifting CB jumped back
  every 15 s.
- **`CfgPin3Prog` is quarantined** (`default_seconds`, all connections).
  A joining sim's PSX main client wrote its own aircraft model pin
  programming (88) over the master's (8) as it connected.

## 2026-11-03: version 1.39.0

- **Change: only the traffic master sim supplies traffic, from any
  client.** A router whose sim isn't the traffic master used to drop
  traffic (`TfcPos`/`TfcVel`, `Qs450`/`Qs451`) only from a client named
  vPilot. One sim's vPilot ran the PSX.NET plugin twice, and the copy
  that never sent a name fed the master sim for days, alongside the real
  traffic master. Now such a router drops traffic from all its clients.
  The master router also drops traffic from a slave router (any version)
  whose sim isn't the traffic master, and from its own clients when
  another sim is. With no traffic master, the master accepts all, as
  before.
- **New: errors for unexpected traffic senders.** "More than one client
  is sending traffic (TfcPos)" when two clients of one router each sent
  it at least 3 times in the last minute, and, on the master, "Dropping
  traffic (TfcPos) from a slave router: its sim is not the traffic master".
  A PSX main client's single write when it connects doesn't count.
- The bundled `known-good.situ` now matches what a master router
  enforces (traffic under external control, PSX's ATIS off) and has no
  traffic in it, so a PSX instance started from it doesn't send old
  traffic to the network.
- **New: a slave router resets each PSX main client once, 15 s after it
  joins.** A freshly started PSX main client reacts to its first welcome
  as if it had loaded its own start situ, which overwrites part of the
  welcome inside the client: DRIVE DISC lights on, a wrong
  standby horizon or IAS, no wind corridor or no SIGMETs, until someone
  pressed "Reset clients". Now the router does that reset itself, for
  the clients on `[filtering] client_reset_whitelist`.
  `[filtering] client_auto_reset_delay` sets the delay; `0` turns it off.
- **New: a slave router recognises PSX main clients by their behaviour.**
  A client that writes `MfEvent` within 1 s of its first welcome is a PSX
  main client: it gets the automatic reset even if it's not on
  `[filtering] client_reset_whitelist`, and is pre-selected on the
  "Reset clients" page.
- **Change: the quarantine gives a client the network's value back.**
  When it drops a write and the router has a different value cached, the
  router sends that value to the client, at most 3 times per variable.
  The client had already applied its own value: PSX main clients kept
  their own empty wind corridor after joining, even after a reset, and
  showed a slightly different wind, temperature, IAS and EPR.
- **Change: the centre tank pump switches are quarantined for 10 s.**
  Starting PSX main clients wrote `FuelCtrL`/`FuelCtrR` (1 or 257, the
  switch with its PRESS light) for about 4.5 s after their welcome, five
  of them back and forth, and every write reached the master.
- **Change: a welcome reset restarts the post-connect quarantine.** A
  PSX main client writes the same stale values (e.g. `MfEvent`, its own
  SIGMETs) after a reset as after its first welcome; they used to pass.

## 2026-11-03: version 1.38.0

- **New: PSX's "Collision causes damage" is always turned off.** With
  VATSIM traffic around it breaks the aircraft out of the blue, even
  parked at the gate: on 2026-11-03 five PSX instances of one slave sim
  activated a cabin explosion, hydraulic leaks, engine FOD and
  compressor stalls on the master at once (engines wouldn't start). A
  master router now keeps that setting (bit 1 of `TfcBits`, `Qi202`) off,
  with the other settings it enforces every 10 s. `[psx]
  collision_damage_off = false` turns this off, for testing only.
- **Change: an enforced setting is also sent to the clients.** When a
  master router corrects one (TfcMode, ATIS off, and now collision
  damage), it sends the corrected value to its clients as well as to
  PSX, since PSX doesn't send a client's write back. Slave sims' PSX
  instances now get it at once.
- The bundled `known-good.situ` now has "Collision causes damage" off.

## 2026-11-03: version 1.37.0

- **New: a slave router keeps other sims' PPR ADV presses out.** A
  router of type `slave` drops PrinterPush (`Qh415`, the printer's PPR ADV
  button) coming from its upstream: frankenprint feeds the real paper on a
  press, and another sim's press shouldn't feed this sim's paper. On by
  default; `[filtering] slave_drop_printer_push = false` turns it off.

## 2026-11-03: version 1.36.0

- **New: post-connect quarantine.** For a while after a program
  connects, the router drops its writes of certain variables:
  malfunctions (30 s), the TAKEOFF REF no-go string (5 s), the master
  warning bits (60 s) and, from everything but frankenweather, the
  weather (120 s). Each drop is logged at `INFO`. A PSX instance that has
  just started sends a few of its own values first: during WorldFlight
  one on a slave sim started the A/P disconnect wailer in the shared
  cockpit at the gate and wiped the SIGMETs, and slave sims sent their
  old weather zones, SIGMETs and METARs, overwriting frankenweather's.
  This works on every router type, so a slave router catches its own
  programs as they start and the master catches a slave sim joining. The
  times can be changed, and variables added, in the new `[quarantine]`
  section. It replaces the malfunction and TAKEOFF REF connect filters
  (same times; malfunction drops are now logged at `INFO`, not
  `WARNING`).

- **Fix: a slave router no longer puts `(ROUTER)` on the master sim when
  it joins.** For its first seconds on the master, before it knew its
  upstream was a router, a slave ran the master's own error check, found
  no other routers yet and could write the `(ROUTER)` warning to the master
  sim (seen on 30 October).

- **Docs: the crew alertness monitor only sees inputs that pass through a
  router.** Controls used on the PSX main server itself, or on a PSX
  instance connected straight to it, don't count as crew input.

## 2026-11-02: version 1.35.0

- **Change: turning on observer mode asks first.** The *Enable
  read-only observer mode* button now explains that observer mode is
  read-only: nothing done in the sim reaches the shared aircraft, so the
  sim's own controls must not be used while it's on (they'd only change
  that sim's screens). A WorldFlight 2026 crew took "observer" to mean
  sitting in the jump seat.

- **New: a slave router shows `(ROUTER)` in its own sim when it loses the
  master.** After 10 seconds without the master connection (the sim then
  gets no data and seems frozen), the slave router puts the `(ROUTER)`
  warning on its own sim's EICAS, so the crew looks at the router console.
  Reconnecting clears it (the master's state replaces it).

- **New: Download logs and Report a problem pages** (start page, every
  router type). *Download logs* (`/logs`) lists the router's log files with
  the time each covers (UTC); download one file, a ZIP of the files you
  tick, or a ZIP of every log covering a time interval (or the last 1, 3 or
  24 hours). *Report a problem* (`/report`) takes a description of what
  happened and when, and gives a ZIP of the description and the logs for
  that time, to keep and report in the PSCC Discord or the Aerowinx forum.

- **Fix: no traceback when closing a connection that timed out on
  Windows.** The timeout (`WinError 121`) is a plain `OSError` there; it's
  now logged as a one-line warning, like other connection errors, rather
  than as an unhandled exception.

- **Change: traffic logging is on by default, and all logs have new
  names, rotate every hour and are compressed.** The router's three logs
  are now `<sim>-<router>-router.txt`, `<sim>-<router>-traffic.txt` and
  `<sim>-<router>-simevents.txt` (no start time in the name). They're
  rotated at the top of every UTC hour to
  `<sim>-<router>-<log>-<YYYY-MM-DD_HH>.txt.gz` and kept for 48 hours of
  router running by default (`[log] keep_hours`, `keep_gb` for a size
  limit). Every file is reopened every minute, so Windows Explorer and
  sync tools see a running log's current size. Turn traffic logging off
  with `[log] traffic = false`. Logs under the old names are gzipped at
  startup and deleted once they're older than all the hourly logs kept
  (or first, with `keep_gb`). `--log-traffic` and the old `[log]`
  rotation settings (`traffic_max_size`, `traffic_keep_versions`,
  `output_max_size`, `output_keep_versions`, `compress_old`) are no
  longer used: they give a warning.

## 2026-11-02: version 1.35.1

- **Change: a sim that drops off the network gets its elevation and
  traffic source roles back when it returns.** The master router still
  removes them at once (so the missing-source error shows), but now
  remembers the sim and gives the roles back when it's on the network
  again, unless another sim has taken them meanwhile.

- **Fix: a slave router's `(ROUTER)` warning now shows on PSX main
  clients.** Like PSX's main server, the slave also sends the warning
  list, the message paging and update signals and both MASTER WARNING
  lights; a MASTER WARNING push turns the lights off.

## 2026-11-02: version 1.34.0

- **Change: the crew alertness monitor on every slave router's Utils
  page.** Slave routers show the master's monitor state (from SHAREDINFO)
  and their button turns it on or off (new FRDP message
  `CREW_ALERTNESS`, relayed to the master). A Test button next to it
  shows `PILOT RESPONSE` as a warning with the sound, until the next crew
  input (30 seconds at most).

- **New (opt-in): compress old logs.** With `[log] compress_old = true`
  the router gzips earlier runs' traffic logs at startup and rotated log
  backups as they're rotated out, in background threads. Traffic logs
  shrink to about 17%: on a WorldFlight master router that's about
  18 GB less per week.

- **New (opt-in): crew alertness monitor in the master router**, working
  like CMC-PSX's. `[crew_alertness] mode = "on"` (or `"debug"`): with no
  crew input (any `Qh` variable from a client, except `Tiller` and
  `ParkBrkLev`) at or above FL200, the router puts `PILOT RESPONSE` on
  the EICAS as an advisory, then a caution, then a warning (after 15, 20,
  25 minutes in cruise, 5, 6, 7 in a descent; none in a climb or on the
  ground or paused), and can broadcast a sound message (e.g. PSX
  Sounds). The next input clears it. Turn it on and off and see its
  state on the Utils page.

- **New (opt-in): CDU menu prompt tracking.** With `[filtering]
  cdu_menu_tracking = true` the router keeps track of which client put
  each menu prompt on a CDU (`cduL`/`cduC`/`cduR`). A prompt whose addon
  crashed or whose slave sim left the network is removed after
  `cdu_menu_stale_timeout` seconds (default 15), logged at `WARNING`;
  two addons registering the same position is a critical error; and
  after an upstream reconnect the router registers its clients' prompts
  again. Routers report the setting in ROUTERINFO: a slave router that
  doesn't track CDU menus keeps its sim's prompts when it disconnects,
  since it wouldn't put them back.

- **Change: more than one CMC-PSX on the network is a critical error on
  the master router**, like two BACARS. Two CMC-PSX send each other's
  MCP button values (VNAV, LOC) back and forth endlessly: at WorldFlight
  on 2026-11-01 that ran for hours at up to about 450 messages a second
  each, with a master caution every minute.

- **New: MSROUTER's "CHECK SWITCHES" stays in its own sim.** A master
  router now drops `Qs419=CHECK SWITCHES` (PSX's free caution message)
  from its clients and logs it at `INFO`, so a slave sim's MCP mismatch
  caution doesn't reach PSX or the other sims. The clear and other
  `Qs419` text pass as before. Opt out with `[filtering]
  master_drop_check_switches = false`.

- **Change: the turbulence Reason and Trend on the `/efb` page are no
  longer cut short.** Reason now has room for three lines and Trend for
  two. The rows keep a fixed height, so the page still doesn't jump when
  you fly in and out of turbulence.

- **Change: `client_reset_blacklist` is replaced by
  `client_reset_whitelist`.** The `/utils` "Reset clients" page now
  pre-selects only the clients you list, usually your PSX main clients,
  instead of everything except a blacklist. Most sims have only a few
  main clients, but many addons, and several of them misbehave when
  reset. Entries match the start of a client's display name, ignoring
  case, because many clients put their version number in their name
  (`"PSX FO"` matches `PSX FO 10.195`). An empty list (the default)
  pre-selects nothing. An old `client_reset_blacklist` setting is ignored
  with a warning at startup.

## 2026-10-31: version 1.33.0

- **Change: unknown PSX navdata is no longer a warning.** Not every sim
  uses the start scripts, so the master router now only logs a router
  whose navdata is unknown, at INFO and once per router, and a router
  without `psx_navdata.json` logs that at INFO at startup. A navdata
  mismatch between the known versions is still an error, and an
  out-of-date AIRAC cycle still a warning.

- **Change: a more compact `/efb` page, in three columns.** Router
  and weather status share the first column, all the weather controls
  are in the second, and extra turbulence and surface weather are in
  the third.
  - The explanations under each set of weather buttons moved to a Help
    popup (tap it to close), so the controls take much less room.
  - Button names: weather mode Normal/PSX Auto/PSX Manual (Normal was
    Full), CB near dep/arr Normal/Move CB/Remove CB (were Off/Move
    zone/Remove CB), SIGMETs in the order Normal/PSX/Off.
  - The weather mode buttons follow only FrankenWeather's weather mode:
    Normal stays highlighted with extra turbulence off.
  - The turbulence profile buttons are greyed out while extra
    turbulence is off.
  - Extra turbulence is always the same three one-line rows (now,
    reason, trend), so the page no longer jumps when flying in and out
    of turbulence.
  - "Current Location Weather" is now "Surface Weather": the surface
    weather of the zone PSX uses at the aircraft's position, not the
    weather at the aircraft's altitude.
  - The PIREP popup explains what its ride reports are:
    FrankenWeather's own forecast, not real pilot reports.
  - Flight control locks show as "None (all sims can fly)" or "All (no
    sim can fly)" instead of `NO_CONTROL_LOCKS`/`ALL_CONTROL_LOCKS`, on
    the main page too.

- **New: PANIC and RESTORE DEFAULTS buttons on `/efb`.** PANIC (red),
  for when the weather gets too much: one press disables
  FrankenWeather's extra turbulence, sets CB near dep/arr to Remove CB
  and SIGMETs to Off (greyed out when they already are). RESTORE
  DEFAULTS (red, shown only when one of
  those settings or the weather mode, turbulence profile or enroute
  wind differs from how FrankenWeather started) puts them all back, from
  its config file and command line options. It needs FrankenWeather
  2.1.4 or later.

- **New: a "Router errors and warnings" button on `/efb`**, shown only
  when there's something to report: yellow with warnings, red with
  errors. It opens a popup listing them all: the master router's and
  this router's own. Critical errors are still shown at the top of the
  page too. The master router now sends its warnings to all sims along
  with its errors (FRDP SHAREDINFO `warnings`), so e.g. its navdata
  warnings show on every sim's `/efb`, not only in its own log.

## 2026-10-30: version 1.32.0

- **Fix: sim events now include disconnections.** A client that had a
  `client_connected` event gets a `client_disconnected` event when it
  disconnects (with the reason: connection lost, client exit or closed
  by the router, and how long it was connected), and the upstream gets
  `upstream_disconnected`. They're in the sim events log, the web UI and
  the SIMEVENTS sent to the network (and so to Flight Centre).
- **New: PSX navdata check.** At startup the router reads
  `psx_navdata.json` from its working directory (written there by the
  start scripts, see `start_scripts/README.md`; `--navdata-file` to read
  another file) and logs a warning if it's missing or broken. Each router
  sends its navdata (e.g. `2610-Navigraph`) in FRDP ROUTERINFO and shows
  the other routers' navdata in the status display. The master sim
  router reports an error to all sims if they use different navdata, and
  a warning for a router whose navdata is unknown (no file, or an older
  version) or older than the AIRAC cycle in effect today (cycles are
  28 days apart, so this needs no download).

## 2026-10-29: version 1.31.1

- **Change: `addon=PSXNETVATSIM` messages are no longer logged as an
  unknown addon.** With `unknown_addons = true` every PSX.NET.VATSIM
  `SELECT_ACP` message from a local client was logged as a "Non-frankenrouter
  addon message"; it's a known addon now, logged at debug only. Forwarding
  is unchanged (dropped between sims, as before).

## 2026-10-29: version 1.31.0

- **Change: `addon=GEOVR.PSX` messages are no longer forwarded between
  sims.** PSX.NET.VATSIM's voice client messages (`CONTROL`, `STATUS`,
  `STATUS.REQUEST`) from another sim's frankenrouter are dropped, like
  PTT presses and `PSXNETVATSIM:SELECT_ACP`; with `--debug` each drop is
  logged. Both sims' routers need this version to filter both directions.
- **Change: the weather map shows every valid SIGMET area** frankenweather
  downloaded (zoom out to see the far ones), and the legend lists only
  the types in view. Needs FrankenWeather with `--sigmet`.

## 2026-10-25: version 1.30.0

- **New: /efb has a Turbulence Profile selector** (Stable/Testing) for
  FrankenWeather 1.26.0 and later: Stable is the released turbulence,
  Testing also turns on changes being tried out. The router logs which
  profile is in use (also without `--debug`) and when it changes.

## 2026-10-24: version 1.29.0

- **Change: /efb shows the kind of turbulence readably**: "wind shear
  CAT" for FrankenWeather's "mechanical+shear" and the like, "mountain
  wave SIGMET" for "mtw".

## 2026-10-24: version 1.28.0

- **Change: /efb shows the turbulence intensity that's actually
  injected**, with FrankenWeather's intensity settings and MSFS in-cloud
  factor applied (from frankenweather 1.16.0; the computed intensity
  with older versions).

## 2026-10-24: version 1.27.0

- **Change: /efb's "Avoid CB Near Airport" on/off is now "CB Near
  Dep/Arr": Off / Move zone / Remove CB.** Move zone is the old
  behaviour; Remove CB (frankenweather 1.14.0 or later, not offered with
  older ones) removes every CB within 15 nm of the departure or arrival
  airport.

## 2026-10-24: version 1.26.0

- **New: `/api/sigmet/latest/json` on the router's web port**: the
  parsed SIGMET download of frankenweather 1.13.0 (with `--sigmet`), the
  same JSON frankenweather serves on its own web port (up to 5 minutes
  old), so it can be fetched from any router in a shared cockpit. It
  comes from frankenweather's new `addon=FRANKENWEATHER:SIGMETJSON:`
  message (about 30 KB, lzma-compressed), which the router keeps and
  forwards only to other frankenrouters (upstream only when upstream is
  a frankenrouter), never to other clients.
## 2026-10-24: version 1.25.0

- **New: PIREP button on /efb**, a bit like asking ATC for ride
  reports: a popup (closing by itself after a few seconds) with the
  reported ride, smooth, light, moderate or rough, at each whole flight
  level up to 4,000 ft above and below the current one (at most FL470),
  from frankenweather 1.12.0.
- **Change: the "SIGMET intensity" row on /efb is now "Intensity
  trend"** and shows the ramp of whatever drives the turbulence (a
  SIGMET, a G-AIRMET or the gustiness of the physically computed
  turbulence), with its altitude layer, e.g. `FL275-295 holding at 13%
  for 2:48 more, then a new level`. A ramp that hardly changes the
  level shows as "steady". Works with frankenweather 1.11.0 too.
- **New: the weather pages get frankenweather 1.12.0's changes**:
  G-AIRMET turbulence areas on the weather map, and a legend saying that
  weather areas are only shown within 640 nm.

## 2026-10-24: version 1.24.0

- **New: SIGMET presets on /efb**, replacing the "PSX SIGMETs On/Off"
  toggle, for frankenweather 1.11.0's SIGMET system:
  - **Off**: no SIGMETs at all, neither frankenweather nor PSX uses any.
  - **Normal** (only with frankenweather's `--sigmet`): frankenweather
    handles TS, TC, TURB and MTW, PSX gets VA and ICE.
  - **PSX**: frankenweather's SIGMET system is switched off and PSX
    handles every SIGMET itself.

  A custom choice made on frankenweather's SIGMETs page highlights no
  preset. Works with frankenweather 1.10.0 too, except that Off and PSX
  then don't switch its SIGMET system off.
- **New: /efb shows where SIGMET turbulence is heading.** While a TURB
  or MTW SIGMET drives the turbulence, a "SIGMET intensity" row shows the
  current ramp, e.g. `rising 25% → 70%, 49 s left, then holds 1:01`, or
  `holding at 56% for 3:50 more, then a new level` (frankenweather 1.11.0
  or later).
- **New: the weather pages get frankenweather 1.11.0's changes**: preset
  buttons on the SIGMETs page, and SIGMET areas on the map drawn dashed
  when frankenweather doesn't use them (see frankenweather's changelog).
- **Quieter logging for unknown addons.** The router no longer logs
  "Non-frankenrouter addon message ... forwarded" for every `addon=`
  message from an addon it doesn't recognise. These are now logged at
  debug level only, unless the new `[log]` setting `unknown_addons =
  true` is set (see [Configuration](Configuration.md)). The messages
  are forwarded as before.
- `addon=MSFS.WEATHER` and `addon=PSX.NET.VPILOT.*` (e.g. vPilot's
  `STATUS` message every 5 seconds) are now known addons, logged at
  debug level even with `unknown_addons = true`.

## 2026-10-23: version 1.23.1

- **New: CB turbulence on the weather map**, for frankenweather 1.10.0:
  each CB's turbulence area is drawn as rings around where PSX draws the
  CB, the core (red) and the inner (yellow) and outer (green) half of
  the flank zone (see frankenweather's changelog). Needs frankenweather
  1.10.0 or later, which sends the ring sizes; with an older one the map
  is as before.

## 2026-10-23: version 1.23.0

- **New: SIGMETs page in the weather web UI**, for frankenweather 1.9.0's
  SIGMET system (`--sigmet`): which SIGMET types frankenweather handles,
  download status, counts per type, nearest and nearby areas,
  unparseable SIGMETs and the raw text. The page and its button only
  appear when frankenweather runs with `--sigmet`. The weather map also
  gets range rings, SIGMET areas of every type and the CBs' actual
  positions (see frankenweather's changelog).
- The weather web UI is reorganised into six pages (see frankenweather's
  changelog), with the same buttons at the top of every page, including
  "⌂ Router home" back to the router's start page.
- The /efb "PSX SIGMETs Off" hint now describes what the setting does
  with frankenweather 1.9.0: PSX doesn't use SIGMETs, and with
  frankenweather's `--sigmet` gets none at all.

## 2026-10-23: version 1.22.1

- **Fixed:** a client connecting while the router was still learning new
  variables (typically at startup) could be disconnected with "dictionary
  changed size during iteration" and had to reconnect.

## 2026-10-23: version 1.22.0

- **New: malfunctions from newly connected clients are dropped.** For the
  first 30 seconds after a client connects, the router drops any
  malfunction variable (`Mf*`, e.g. `MfAcBus1`) it sends, and logs a
  warning for each one. A PSX instance in a slave sim that starts from a
  situ with a stale malfunction (seen after a lightning strike) could
  otherwise send it on connecting and fail systems in the whole shared
  cockpit. This happened twice in flight, failing all four AC buses.
  Malfunctions triggered deliberately from a slave sim later on are
  unaffected, and nothing coming from upstream is ever filtered. For the
  protection to work, it's the slave sim's router that needs this version.
- **Fixed:** the router no longer drops the PSX main server's own takeoff
  page no-go string (Qs546) for the first 5 seconds after connecting
  upstream. Clients joining later could get no value, or a stale one,
  until it next changed. The 5-second filter now only applies to
  newly connected clients, as intended.
- In Basic Mode, the console now switches to the normal router log and
  status display once data is flowing from the master sim.
- The Basic Mode checklist now warns not to run BACARS, a VATSIM CPDLC
  client, FrankenWeather, SRSL (except in client mode) or CMC-PSX in a
  slave sim, since in a shared cockpit these only run in the master sim.

## 2026-10-21: version 1.21.0

- **New: Basic Mode is now a web page.** Basic Mode is meant for
  first-time shared cockpit flyers who just double-click the router EXE.
  Instead of asking questions on the console, the router prints its
  version and tells the user to open <http://localhost:8747/basicmode/>,
  which has everything needed to get connected:
  - A very prominent warning if the router can't open its port (10747),
    which almost always means the PSX main server is still running. The
    rest of the page stays hidden until the port is free; the router
    retries every 5 seconds, so it also recovers without a restart.
  - Fields for the user's crew code (5 characters, used as the simulator
    name; the router is always named `basicrouter`), the master sim's
    address, port and password, and a single Connect/Disconnect button.
  - A connection indicator that turns green once data is flowing from
    the master sim, and shows why if connecting fails.
  - Lists of the user's own connected clients and of the other slave
    sims in the shared cockpit.
  - A step-by-step checklist, from starting the router to reconfiguring
    the PSX main server as a main client.
  - A "Shutdown router" button (with a confirmation), which leaves a
    page saying the router must be restarted manually.
- **Changed: Basic Mode is only used when the router is started without
  any options and there is no `frankenrouter.toml`.** With options but no
  config file, the router now exits with an error instead of falling
  back to Basic Mode, so `--no-basic-mode` is no longer needed (it is
  still accepted).
- In Basic Mode, the router is always a slave router, assumes its
  upstream is a frankenrouter, and keeps the console quiet (no periodic
  status display; everything still goes to the log file).
- In Basic Mode, a wrong password is shown on the web page instead of
  shutting down the router, and a new master sim address is tried at
  once instead of after up to a minute of reconnect backoff.
- The console now says "Shut down from the web interface" instead of
  "Shut down due to ^C" when the router was shut down from the web
  interface.

## 2026-10-20: version 1.20.0

- **Removed: the flight info page and Flight Centre flight info /
  checklist support.** The `/flightinfo` web page and its APIs are gone,
  along with the "Checklist incomplete" badge. Incoming FRDP FLIGHTINFO
  messages are now silently dropped, so older routers and frankenpush
  versions that still send them cause no errors. The `[sharedinfo]`
  settings `crew`, `airframes`, `portal_account`, `airline_icao` and
  `checklist` are no longer used; old config files that still set them
  load fine, but the router logs a warning suggesting they be removed.
- **Fix: the "Copy to clipboard" button on the session password page did
  nothing** when the web interface was opened over plain HTTP on a LAN
  address (browsers only allow the modern clipboard API over HTTPS or on
  localhost). It now falls back to the older copy method, and shows
  "Copy failed" if copying still isn't possible.

## 2026-10-18: version 1.19.6

- Cleanup: `webapi.py`'s top-level exception handler used
  `__import__('traceback').format_exc()` instead of a normal
  `import traceback` at the top of the file - no behavior change, just
  dropped the redundant inline import.

## 2026-10-18: version 1.19.5

- **Fix: password comparisons in `update_access_level()` used plain
  `==`**, a non-constant-time string compare whose timing can in theory
  leak how many leading characters of a guess were correct, on this
  unencrypted, Internet/shared-network-facing connection. Switched the
  `match_password`, session password, and observer session password
  checks to `secrets.compare_digest()` (the FRDP HMAC path already used
  the equivalent `hmac.compare_digest()`).

## 2026-10-18: version 1.19.4

- **Removed the cleartext FRDP AUTH fallback.** A router/downstream
  client authenticating with a plain `AUTH:<password>` (rather than the
  HMAC-SHA256-over-nonce `AUTH:hmac-sha256:<hmac>` format introduced
  alongside `AUTH_CHALLENGE`) is now simply rejected instead of being
  checked against the password in cleartext. No routers still send the
  old format, and dropping it removes a password-sniffing opportunity
  for anyone who can observe this (Internet/shared-network-facing,
  unencrypted) connection.

## 2026-10-18: version 1.19.3

- **Fix: a peer sending data with no line separator on the PSX listen
  port could spin that connection's read loop at ~100% CPU forever,
  flooding the log with one critical message per iteration.**
  `read_line_from_stream()`'s `readuntil()` call raises
  `asyncio.LimitOverrunError` once more than the 1MiB line-length limit
  accumulates without a separator, but left the offending bytes in the
  stream's internal buffer and fell through to the generic
  "log and keep going" exception handler -- so the very next read
  attempt hit the exact same error immediately, with no backoff. Now
  caught specifically: the connection is closed outright instead
  (not a valid PSX client either way).

## 2026-10-18: version 1.19.2

- **Security hardening of the PSX listen port** (`port`, the actual
  Internet/shared-network-facing port — unlike `rest_api_port`, which
  trusts the sim's own internal network and was left alone): client
  passwords are no longer written to the log in cleartext
  (`update_access_level()` now logs only whether one was given/matched),
  and a new `max_new_connections_per_minute_per_ip` setting (default 30,
  0 disables) caps how many new connections a single source IP may open
  within a rolling 60-second window, rejecting (and closing) further
  attempts until it clears — closes a flood vector where an
  unauthenticated peer on that port could otherwise open unlimited
  connections. See `docs/Configuration.md`'s `[listen]` section.

## 2026-10-17: version 1.19.1

- **The periodic aircraft-status log line now shows a rough local time
  of day** next to its `ttwf=...` (time to WorldFlight) field, e.g.
  `ttwf=14dh14 LT: afternoon`. Estimated from longitude as solar time
  (`UTC + lon/15` hours) -- deliberately no timezone database, just a
  coarse "early morning/morning/mid-morning/lunchtime/afternoon/evening/
  late evening/night" bucket, good enough for "what's it roughly like
  down there right now" at a glance. See
  `Frankenrouter._local_time_phase_str()`/`_TIME_PHASES`.

## 2026-10-16: version 1.19.0

- **New: a master router now enforces a small set of PSX settings that
  should never drift** -- `Qi201`/`TfcMode` must stay `1` (external
  control, since vPilot always injects traffic) and `Qs445`/`Atis` must
  always start with `_` (ATIS off), with only that first character
  corrected and the rest of the per-pilot record string left untouched.
  A situ load (or someone poking at PSX's own config UI) can silently
  revert either one; a shared-cockpit setup never wants them set
  differently sim to sim. Checked every housekeeping tick (10s, already
  well under a 30s requirement) on master routers only; any correction is
  logged at INFO and pushed upstream. See `ENFORCED_SETTINGS` in
  `frankenrouter.py` -- only meant for settings with exactly one sane
  value, not a general config-sync mechanism.
- **Bug fix: the `/efb` page's "FrankenWeather ← VATSIM METAR" status row
  always judged freshness against VATSIM's cache**, even on an
  installation using frankenweather's experimental
  `--primary-metar-source noaa`. Since VATSIM's cache is then legitimately
  never populated, this showed a permanent false "not getting data,
  never" warning. The row now checks whichever source frankenweather
  reports as primary and shows that source's own freshness and label
  (`"FrankenWeather ← NOAA METAR"` when NOAA is primary) -- defaults to
  VATSIM for older frankenweather builds that don't send this field yet.

## 2026-10-13: version 1.18.1

- **Removed: the "force wheels onto ground" `/utils` button.** It wasn't
  working correctly.
- **Removed: the "toggle towing direction" button from `/utils`.** This
  is now available from the EFB instead.
- **Change: the `/efb` elevation+traffic claim-sources button is now
  restricted to slave routers.** A master router is already the
  network's elevation/traffic authority, so claiming "itself" is
  meaningless there. Enforced both in the HTML rendering and the POST
  handler itself, not just by hiding the button.
- **Change: the HAFAP(CPDLC) reset button on `/utils` now asks for
  confirmation** before resetting, matching the existing Global BANG
  button's confirm prompt -- a reset can interrupt a CPDLC message
  already in progress.
- **Bug fix: the connected-sims table on `/utils/sims` could misalign**
  -- a global `td:first-child` CSS rule meant for other, 2-column
  pages was squeezing this 4-column table, and the "Disconnect sim" /
  service action buttons lacked an explicit `margin:0`, picking up
  `button.btn`'s base top margin and sitting visibly offset from their
  row. Both this page and `/services` are fixed.

## 2026-10-12: version 1.18.0

- **New: `[filtering] notify_filtered_non_q_keywords`** (default
  `["addon"]`) -- non-Q-code keywords withheld from a client's *ongoing*
  traffic once it has sent `notify=`, on top of the Q-code restriction
  `notify=` already applies on its own. Real-world testing of two
  CS-Technologies-style lighting boards, each restricted to 2 Q-code
  variables via `notify=`, found they were still receiving 160+ `addon=`
  messages each -- traffic such a board has no use for. Does not cover
  the initial welcome a client gets before it has had a chance to send
  `notify=` in the first place; that remains a separate, larger piece of
  work. See `docs/Configuration.md`.
- **New: `monitor_task()` now tracks CPU starvation, not just raw
  delay.** Alongside the existing measurement of how much longer than
  1.0s its own sleep actually took, it now also reads `time.process_time()`
  to see how much of that time this process was actually scheduled to
  run. A large gap between the two means the OS simply wasn't giving the
  router any CPU at all during the overrun (another process, or thermal
  throttling, starving the whole machine) rather than something inside
  the router's own event loop running slow. Every sample is now kept
  (not just ones crossing the existing warning threshold), and the
  periodic status display shows a running median/max of both delay and
  estimated starvation over the last 5 minutes -- previously only
  threshold-exceeding samples were ever visible, with no way to see the
  overall picture after the fact. Prompted by this session's forensic
  log analysis of a PC apparently struggling under load during a
  takeoff-roll anomaly investigation.
- **New: the router now learns Q-code names/modes from the Lexicon a
  real upstream (or another frankenrouter relaying its own upstream's)
  sends on connect, instead of trusting only the locally-bundled
  `Variables.txt`.** That Lexicon is authoritative for the exact PSX
  version on the other end of the connection; an unknown Q-code is now
  added on the fly, and a mismatch against `Variables.txt` (name or
  mode) is logged as a warning and the upstream's own definition wins.
- **New, experimental, opt-in: `[psx] known_good_situ_enabled`
  (default off).** A safety net that resets the router's own cached
  variable state to a known-good baseline (the bundled
  `router/known-good.situ`) before any client is ever welcomed with it.
  On a `master` router this happens once at startup, and the same situ
  is also replayed onto the real upstream PSX Main Server itself as a
  genuine `load1`/`load2`/&lt;burst&gt;/`load3` sequence (matching what a
  real Instructor-triggered situ load looks like on the wire), so the
  live simulation resets too, not just the router's own cache -- before
  listener_task() starts accepting any client connections. On a `slave`
  router it happens before each (re)connect attempt to its own upstream,
  resetting its own already-connected clients first; nothing is sent
  upstream in this case, since there's no real PSX Main Server on the
  other end of a slave's upstream link yet. No effect on `standalone`.
  See `docs/Configuration.md`.
- **New: a "make this sim elevation+traffic master" button on the
  `/efb` page**, shown whenever `SHAREDINFO` reports no sim currently
  sending elevation and/or traffic data. Reuses the same FRDP addon-
  message mechanism as the existing `/api/filter/elevation|traffic/
  start_sending` endpoints.
- **New: a connection that never authenticates/identifies itself is
  now closed and purged after 30s** (`AUTH_PENDING_TIMEOUT`), instead
  of lingering as "auth pending" indefinitely -- closes out stale or
  abandoned (e.g. port-scanner) connections.
- **Change: the flight-control-lock master-caution message is now
  wrapped in parentheses**, making it easier to recognize as a
  router-generated message rather than a real 747 EICAS message.
- **Bug fix: a hang on shutdown.** `Server.wait_closed()` could hang
  forever if a client's own graceful close was still in flight when
  Ctrl-C arrived (Python 3.12+'s `wait_closed()` waits for every
  connection task the server spawned, none of which are part of our own
  `TaskGroup`) -- now explicitly aborts them via `Server.abort_clients()`
  first.

## 2026-10-10: version 1.17.0

- **New: `notify=` client keyword.** A protocol extension some
  third-party routers/clients speak (e.g. Simstack Switch) that is not
  itself a real PSX keyword: a client sends e.g.
  `notify=Qs323;Qs324;` to ask to receive only that set of Q-code
  variables from then on, instead of everything. The router terminates
  the message (never forwards it) and stores the parsed set on that
  one connection; every other system command (`bang`,
  `load1`/`load2`/`load3`, `start`, `exit`, ...) and every non-Q-code
  key=value line (`name=`, `addon=`, `version=`, `metar=`, ...) still
  reaches the client unfiltered -- only Q-code *variables* are
  restricted, matching how Simstack Switch itself documents the
  feature. An empty `notify=` clears the filter back to the default
  (send everything). Applies to both ordinary live traffic and any
  full resend to that connection (a bang reply, or "Reset clients").
  Added for the same CS Technologies-style lighting boards as
  `egress_name_filter` above, which do speak this convention
  themselves.
- **New: `[[egress_name_filter]]`** -- withholds specific keywords
  (Q-codes) from any connected client whose display name matches a
  configured regular expression, regardless of that client's own
  `nolong` state. A config-side workaround for hardware that can't be
  relied on to request PSX's own `nolong` protection itself (e.g.
  boards connecting through a third-party router that never sends
  `nolong` on their behalf) but still can't handle particular
  variables -- prompted by a user report of CS Technologies-style
  lighting boards disconnecting after receiving long printer/flight-plan
  text. Besides literal Q-codes, a filter entry's `keywords` list can
  include the special name `ALLNOLONG`, shorthand for every keyword the
  real `nolong` protection would withhold. Each entry can optionally log
  every message it drops at `INFO` level. Applies everywhere a keyword
  could reach a matching client: ordinary live traffic, the initial
  welcome, and any full resend (a bang reply, or "Reset clients"). See
  `Configuration.md` for the full syntax and an example.
- **Fix: rare traceback on shutdown.** `listener_task()`'s cleanup
  handlers unconditionally called `.close()` on `self.proxy_server`,
  which is still `None` if the router is stopped (e.g. via Ctrl-C)
  while still waiting for its upstream's welcome -- i.e. before
  `asyncio.start_server()` ever ran. Both handlers now guard on
  `self.proxy_server is not None` first.

## 2026-10-09: version 1.16.0

- **New: `[performance] load_marker_pause_enabled` / `load_marker_pause_delay`**
  (default off, 0.1s), a candidate mitigation for this session's
  situ-load/connect state-divergence investigation -- **likely to
  help, but not proven**; later, more careful A/B testing could not
  reliably reproduce the original problem even with the pause
  disabled, so the mechanism remains a theory, not a confirmed fix, and
  is treated as experimental: off by default, and only a `master` or
  `slave` router can ever turn it on (a `standalone` router has no
  other router to synchronize with and refuses to start if it's
  enabled in its config). It's a live, network-wide setting rather than
  a fixed per-router value: only a `master` router reads these two
  config options, as its initial on-connect state; from then on the
  current enabled/delay is distributed to every router over FRDP
  SHAREDINFO, and can only be changed live from a `master` router's own
  new `/utils` &rarr; "Load marker pause" web page -- a `slave` router's
  own copy of the config options is ignored. When enabled, pauses
  briefly both right before and right after sending/forwarding each of
  `load1`/`load2`/`load3` to downstream clients, flushing any writes
  already batched for throughput first so the pause is real on the
  wire, not just in the router's own processing -- see
  `Frankenrouter._pause_for_load_marker()`. Theory: the router's "burst
  batching" (coalescing many lines into one `writer.write()` for
  throughput) could deliver `load1` and the burst of new state right
  behind it with none of the small natural gap a live PSX Main Server
  would have, leaving a PSX Main Client no time to act on `load1`
  (pause the sim) before new data arrived. The "Reset clients" button
  (version 1.14.0) stays as a manual recovery option for corner cases
  (e.g. a plain reconnect) this does not cover.

## 2026-10-09: version 1.15.0

- **Default clock skew limits raised**: `clock_skew_warning` 5.0 -> 30.0s,
  `clock_skew_critical` 30.0 -> 120.0s (see `[performance]` in
  `docs/Configuration.md`).
- **New: `[performance] clock_sync_script`.** If set to the local path of
  `start_scripts/sync_clock.ps1` (or an equivalent script), every router
  (not just master) now launches it once, fire-and-forget, the first
  time after connecting to its own upstream that it notices its clock
  differs from its upstream's by more than `clock_skew_warning`. The
  script forces a Windows clock resync (`w32tm /resync /force`), self-
  elevating via UAC if needed, and gives up after a minute if the
  prompt is never approved. Empty (default) disables the feature; only
  useful on Windows. See `docs/Configuration.md` and
  `docs/Changelog-start_scripts.md` (version 1.7.0) for the
  startup-time half of this ("has the clock synced in the last 24h at
  all, independent of any router").

## 2026-10-09: version 1.14.0

- **New: "Reset clients" button on a slave router's `/utils` page.**
  Lists every locally-connected, non-router client with a checkbox
  (all checked by default except any `display_name` listed in the new
  `[filtering]` `client_reset_blacklist` config option, see
  `docs/Configuration.md`), plus "Select all"/"Deselect all". Sending
  it re-runs the normal welcome handshake for each selected client --
  a fresh `load1`/`load2`/`load3` and full state refresh, exactly as
  if it had just reconnected, without dropping its TCP connection.
  Investigation this session found that a situ load or even a plain
  PSX Main Client reconnect can occasionally leave a client's engines,
  gear, LNAV, or other non-continuously-synced systems state
  diverged from the rest of the shared cockpit; a fresh welcome
  reliably recovers it, giving each site a self-service fix without
  needing a real network disconnect/reconnect from the Instructor
  station.
- `/efb`'s Weather Mode card now detects when FrankenWeather itself
  isn't running (no recent STATE message) and shows a dimmed
  "FrankenWeather is not running" banner instead of a set of controls
  that would otherwise appear active but do nothing.
- `/efb`'s Weather Mode, Extra Turbulence, Avoid CB, and SIGMETs
  buttons are smaller and their explanatory text shorter, so the card
  fits without scrolling on a typical EFB-sized display.

## 2026-10-08: version 1.13.0

- **New: the master router detects clock skew between routers.** Every
  FRDP ROUTERINFO already carried the sender's own UTC clock, so no wire
  protocol change was needed -- only the master router now compares each
  other router's self-reported clock against its own, correcting for
  network delay using the measured FRDP PING/PONG round trip time where
  one is available (i.e. for a directly-connected router; a router more
  than one hop away falls back to the uncorrected figure). If the skew
  exceeds `clock_skew_warning` (default 5.0s), a local warning is
  printed; if it exceeds `clock_skew_critical` (default 30.0s), a
  critical error is raised and included in ROUTERINFO, visible
  network-wide. Both limits are configurable in `[performance]`, see
  `docs/Configuration.md`.
- Each router's clock skew (as seen by the master) is now also shown in
  the "Remote ..." status line for that router.

## 2026-10-07: version 1.12.1

- Update frankenrouter.toml and include in EXE ZIP

## 2026-10-07: version 1.12.0

- **New: "Global BANG" button on `/utils`**, for master and slave routers
  (not standalone), guarded by a confirmation prompt warning that it can
  trigger sound playback etc. A master (or standalone) router sends
  `bang` straight to its own upstream (the real PSX Main Server), which
  makes it re-send every variable -- a blunt but sometimes useful way to
  resync a shared cockpit. A slave router has no such connection, so it
  instead sends a new FRDP message, `addon=FRANKENROUTER:<version>:
  MASTER_BANG`, which bubbles upstream (via the same forwarding logic
  already used for `ELEVATION_SOURCE`/`TRAFFIC_SOURCE`) until it reaches
  the router that actually owns the upstream connection to the real Main
  Server, which then sends the real `bang`.

## 2026-10-06: version 1.11.0

- **New: `/efb` shows an "in SIGMET area" indicator and a "PSX SIGMETs
  On/Off" toggle.** The indicator (in the Current Location Weather card)
  reports every hazard type (TS, TURB, ICE, VA, TC, MTW) FrankenWeather
  currently finds the aircraft's position inside, not just thunderstorms.
  The toggle, next to the existing CB-avoidance toggle, flips
  FrankenWeather's new `disable_psx_sigmets` setting through the same
  generic `/api/efb/toggle` route already used for other settings.
- **Fix: `/efb` and `/api/efb/status` could serve a stale page after
  reload.** Neither response had any `Cache-Control` header, so a browser
  was free to serve a cached copy instead of re-fetching current state —
  even though the underlying data (FrankenWeather's state broadcast → the
  router's cache → this page) was already up to date. Both now send
  `Cache-Control: no-store`.

## 2026-10-03: version 1.10.0

- **New: a non-flying sim can now arm the speedbrake.** The flight-control
  input filter (which normally drops a slave sim's own `SpdBrkLever`
  updates entirely when it isn't the pilot-flying sim) now lets an
  increase through as long as it doesn't exceed the lever's armed
  position (value 44) - so the pilot not flying can arm the speedbrake
  to help the pilot flying. Decreasing, or any value past 44, is still
  dropped as before - once armed, only the flying sim can change it
  further. No config option; this applies automatically wherever
  `SpdBrkLever` was already being filtered.
- **Fix: a flight-control input dropped by this filter now gets its own
  local PSX resynced.** A sim's own hardware/PSX window applies a
  throttle, speedbrake, etc. change locally regardless of whether the
  router lets it reach the network, so when the filter above (or the
  all-control-locks or armed-exception-overshoot case) drops it, that
  sim's instruments/levers would silently drift out of sync with what
  the rest of the shared cockpit actually sees. The router now sends
  that one sim's own cached (last authoritative) value straight back to
  it, snapping its controls back into sync.
- **Change: flight control inputs (ailerons/elevator/rudder, brakes,
  throttle levers, speedbrake, tiller) are no longer written to the
  router event log at all, filtered or not.** These were either noisy
  (continuous axis input) or, for the speedbrake, redundant with the
  resync behavior above - removed the dedicated `spdbrk_change` event
  type entirely rather than just hiding it.

## 2026-10-03: version 1.9.0

- **New: Weather Mode preset on the `/efb` page.** A 3-way toggle - Full,
  PSX Auto, PSX Manual - sets FrankenWeather's mode, turbulence, and
  enroute wind in one tap instead of three. Full turns everything on;
  PSX Auto turns FrankenWeather off and lets PSX fetch its own
  automatic METAR-based weather; PSX Manual turns FrankenWeather off
  and freezes weather at its last state for manual control from the
  instructor station (addresses PSX not immediately updating zone
  weather after switching away from FrankenWeather mid-flight). Reuses
  FrankenWeather's existing `enabled`/`paused`/`disabled` modes - no
  frankenweather.py changes were needed. The turbulence half of each
  preset goes out as its own `addon=FRANKENWEATHER:TURBCOMMAND:`
  message (`mode`/`enroute_wind_enabled` use a separate `COMMAND:`
  message) - they're handled by two different functions in
  frankenweather.py and aren't interchangeable, which an earlier build
  of this feature got wrong (the chip never highlighted after switching
  away from Full, since turbulence silently didn't follow the preset).

## 2026-10-03: version 1.8.1

- **Change: the master caution text for a router/filter-state error is
  now `(ROUTER)` instead of `FRANKENROUTER`** (Qs418/FreeMsgW), so it
  reads as an obvious addon-generated message rather than something
  that could pass for a genuine Boeing EICAS caution.
- **Quieter logging for `addon=MSFS.CLIENT` messages** (PSX.NET.MSFS
  Client's jetway control traffic, e.g. `QUERYJETWAY`/`TOGGLEJETWAY`/
  `STOPJETWAY`) - now logged at debug instead of info, like the other
  known-noisy addons.

## 2026-10-03: version 1.8.0

- **New feature: forced sim disconnect.** A new FRDP `DISCONNECT_SIM`
  addon message (`addon=FRANKENROUTER:<ver>:DISCONNECT_SIM:<json>`,
  carrying `from_sim`/`target_sim`/`reason`) is flooded to every
  frankenrouter in the topology, the same way `ROUTERINFO`/`SHAREDINFO`
  already are. Only the *edge* router of a `slave` sim (the one whose
  own upstream connects to a router in a different sim, rather than
  another router within the same sim) matching `target_sim` acts on it,
  closing its upstream connection. The new `on_forced_disconnect`
  setting in `[[upstream]]` controls what happens next: `disconnect`
  (default) stays with no upstream at all, `switch` immediately falls
  back to the configured upstream instead, and `ignore` opts a router
  out of DISCONNECT_SIM entirely. The start page now shows a banner
  with who disconnected us and why, plus a "Reconnect to last upstream"
  button (`POST /api/upstream/reconnect`).
- **New Utils page: Connected sims** (`/utils/sims`), listing every sim
  currently visible via `ROUTERINFO` (excluding our own), each with a
  "Disconnect sim" button that requires a free-text reason and
  confirmation before sending the `DISCONNECT_SIM` message. The page
  auto-refreshes every 5s.

## 2026-10-03: version 1.7.0

- **New feature: `/services` page**, showing the status of sim-support
  services monitored by the new `frankencontrol.py` addon (BACARS,
  HAFAP/CPDLC, FrankenWeather, SRSL-PSX, CMC-PSX, FrankenTanker,
  FrankenPush, psx_simlink_bridge), with confirm-gated Start/Stop/Restart
  buttons per service. The router caches FrankenControl's
  `addon=FRANKENCONTROL:1:STATUS:<json>` broadcasts unconditionally (not
  gated on any forwarding restriction), and the page itself is driven
  entirely by whatever that status contains - no service list is
  hardcoded on the router side, so it can't drift out of sync with
  `frankencontrol.py`'s own list. Button presses send
  `addon=FRANKENCONTROL:1:COMMAND:<json>` both upstream and to all
  clients, the same pattern as the existing HAFAP/CPDLC reset button.

## 2026-10-01: version 1.6.7

- **Bug fix: `PNF_MODE_BITS` (the `PnfMode`/`Qi217` bit-label table used for
  sim-event logging) didn't match reality.** It listed masks 16 and 256 for
  "silent tasks"/"S/C alt", which can never occur since `Qi217`'s real
  range is 0-15 (4 bits), and had masks 2 and 4 mislabeled too. Verified
  live against a real PSX instance and its Instructor Station display
  (alongside the related `frankenusb.py` `SEAT_SELECT` fix): mask 1 = seat
  (set = left, clear = right), mask 2 = callouts, mask 4 = silent tasks,
  mask 8 = "Sets S/C alt if VNAV PTH engaged" (step climbs).

## 2026-09-29: version 1.6.6

- **New feature: "HAFAP(CPDLC) reset" button on the `/utils` page**, sending
  `addon=HAFAP:1:RESET` (both upstream and to all connected clients, so it
  reaches Hoppie PSX CPDLC regardless of where in the router mesh it's
  connected).

## 2026-09-28: version 1.6.5

- **Bug fix: a "FRANKENROUTER" master caution could get permanently stuck**
  after an upstream reconnect. `_housekeeping_enable_master_caution()` could
  run before the upstream's welcome handshake (`load1`/`load2`/`load3`)
  finished, while `self.routerinfo` was still empty -- a guaranteed false
  "no sim is sending elevation/vPilot data" positive on every (re)connect. If
  that false positive wrote `Qs418=FRANKENROUTER` to PSX while its own
  resync was still in flight, PSX's resync could land moments later and
  silently reset the cached `Qs418` back to empty behind our back -- which
  then permanently broke the clear check (`mcmessage == message`), since the
  cache never again read back exactly what we'd sent, so the router never
  issued the explicit `Qs418=` clear again. Diagnosed from a real incident:
  a reconnect during a 50+-client mass-simultaneous-connect event left the
  caution stuck for the rest of the session. Fixed by not evaluating/acting
  on error state until `upstream_ever_welcomed` is true.

## 2026-09-28: version 1.6.4

- **New feature: on Windows, closing the router's console window (the X
  button), logging off, or a system shutdown now also trigger a graceful
  shutdown**, matching `SIGTERM`/Ctrl-C/the web UI button. Windows delivers
  these as `CTRL_CLOSE_EVENT`/`CTRL_LOGOFF_EVENT`/`CTRL_SHUTDOWN_EVENT`
  through a console-control mechanism that's entirely separate from POSIX
  signals, so none of the existing handling caught them. Requires `pywin32`
  (a silent no-op if it's not installed, or on non-Windows platforms).
  Windows still forcibly terminates the process after ~5 seconds regardless,
  so this is a best-effort grace window, not a guarantee -- and it still
  doesn't cover `kill -9`/Task Manager "End Task" (`SIGKILL`/
  `TerminateProcess`), which no process can catch.

## 2026-09-28: version 1.6.3

- **New feature: `SIGTERM` now triggers the same graceful shutdown as the
  web UI's "Shutdown router" button** (sends `"exit"` to every connected
  client and the upstream connection, then closes sockets cleanly), instead
  of killing the process outright. Covers a plain `kill <pid>`, a process
  manager, or a `systemd stop`. Does not cover a forceful `kill -9`/Task
  Manager "End Task" (not catchable by any process), or closing a Windows
  console window (a separate `CTRL_CLOSE_EVENT` mechanism Python doesn't
  expose without an extra dependency).
- **Bug fix: the web UI's "Shutdown router" button never actually performed
  a graceful shutdown.** It reset `SIGINT`'s handler to `signal.SIG_DFL`
  before re-raising it — but `SIG_DFL` means "let the OS terminate the
  process", not "raise `KeyboardInterrupt`" (that's `signal.default_int_handler`,
  a different thing). The button has been hard-killing the router since
  this code was written, skipping the "exit" messages and clean socket
  closes entirely. Found and fixed while adding the `SIGTERM` handler above.

## 2026-09-26: version 1.6.2

- Add In-flight music link to /efb page

## 2026-09-23: version 1.6.1

- **Raised the default message-rate-limit thresholds** (`[performance]`
  `received_messages_per_second_warning_limit`/`_critical_limit` and the
  `sent_*` equivalents) from 80/120 to 140/175. Forensic analysis of a
  real EKCH go-around showed the previous limits tripping the cockpit
  "FRANKENROUTER" master caution during entirely normal, expected
  traffic: PSX's own flight-control variables (`FltControls` etc.)
  legitimately run at 20-80 Hz inside PSX's internal high-speed physics
  loop during active hand-flying, and a go-around itself is a
  high-event-density maneuver (TOGA, flap/gear retraction, several FMA
  mode changes in quick succession). There is no evidence the previous
  limits reflected an actual capacity problem for the router or any
  addon; this is a false-alarm fix, not a performance change.

## 2026-09-19: version 1.6.0

- **New feature: cross-sim PTT presses are now translated into a
  synthetic `addon=GROUND.HANDLING` event for PSX.NET.Orchestration.**
  Controlled by the new `[filtering] ptt_ground_handling_translation`
  config option, on by default.

## 2026-09-12: version 1.5.0

- **Bug fix / config safety: `[[access]]` rules now reject unknown
  keys.** A typo'd key (e.g. a misspelled `password`) was previously
  silently ignored rather than raising an error. For a rule like
  `match_ipv4 = ["ANY"]`, that meant the intended password check
  simply never happened, silently granting full access to anyone who
  connected. Any unrecognized key in an `[[access]]` rule now fails
  the router at startup instead.

- **New feature: EFB-friendly `/efb` web page.** A compact,
  single-screen status/control page designed to be embedded in an EFB
  app: router status, weather status and controls, and current
  location weather, with live polling and a persistent errors banner.

- **New feature: the "Shutdown router" button is now opt-in.** The web
  UI's shutdown button (and its `/shutdown` confirmation page) is
  hidden by default; enable it with the new `rest_api_shutdown_enabled`
  config option under `[listen]`. This only gates the human-facing
  button/confirmation page - the `POST /api/shutdown/yes` API used by
  scripts/automation to shut the router down directly is unaffected
  either way.

- **New feature: FRANKENWEATHER addon messages are now filtered
  per-client.** These messages are large but infrequent. Only clients
  that actually need them - frankenweather itself (to detect other
  running instances) and every frankenrouter (for the weather web UI)
  - now receive them, reducing load on slow or limited clients such as
  Arduino-based hardware.

- **New feature: GROUND.HANDLING addon messages are now filtered
  per-client**, for the same reason as the FRANKENWEATHER filtering
  above - these are small but frequent, so only clients that need them
  now receive them. Also suppresses a spurious warning about
  PSX.NET.GroundHandling's own addon messages.

- **Bug fix / workaround: ingress-filter `Qs546` for 5 seconds after a
  client connects.** Some PSX clients send `Qs546` right after
  connecting - apparently when their current situ differs from what
  they received in the welcome message - which wipes CG and
  runway/position data from the master server's FMC. Filtering it out
  for the first 5 seconds after connection works around this.

- **New feature: non-router clients can now subscribe to FRDP
  broadcasts** (`ROUTERINFO`/`SHAREDINFO`), needed to give addons like
  frankenpush access to that data without themselves being a router.

- **New feature: per-addon version numbers.** Every major addon
  (frankencduproxy, frankenprint, frankenpush, frankenrouter,
  frankentanker, frankenusb, frankenweather) now has its own version
  number - frankenrouter_ident always mirrors frankenrouter's - sent
  as part of the `name=`/`clientName=` messages every addon sends to
  PSX. A new `release.py` script manages version bumps and changelog
  reminders across all of them.

## 2026-07-14: version 1.4.3

- **New feature: work around PSX not always broadcasting the
  jettison selector position (`Qh274`) after its MLW configuration
  (`Qi25`) changes.** PSX recomputes `Qh274` internally to keep the
  jettison switch position consistent whenever `Qi25` changes (e.g.
  when loading a situ with a different jettison switch type), but
  doesn't always send the network the recomputed value (see [Aerowinx
  forum topic](https://aerowinx.com/board/index.php/topic,7861.0.html)).
  Rather than hardcode PSX's undocumented remap table (an earlier,
  removed attempt at that got the mapping wrong), the router now asks
  its own upstream for a `bang` whenever it sees `Qi25` change, and
  forwards only whatever in that private reply actually differs from
  what it already had cached - so an unsolicited full resync never
  floods already-connected clients. Sending `bang` can have side
  effects of its own (some addons react to a variable arriving even
  when its value is unchanged), so this is controlled by the new
  `[psx] jettison_resync_fix` config setting, defaulting to enabled.

## 2026-07-14: version 1.4.2

- **Bug fix: the 1.4.1 START-leak fix was still incomplete for chains
  of three or more routers.** A router relaying a `start` request on
  behalf of a chained child frankenrouter (rather than one it sent for
  its own directly-connected client) never updated its own
  `router.start_sent_at`. When the response then arrived from
  upstream, the private-response window check on that hop compared
  against a stale timestamp, failed, and let the value fall through to
  a normal broadcast - leaking it to that router's own unrelated local
  clients. `handle_start()` now refreshes `router.start_sent_at`
  whenever it relays *any* `start` upstream, own-client or chained, so
  every hop in the chain correctly treats the response as private.

## 2026-07-12: version 1.4.1

- **Bug fix: a new client connecting to a master router could cause
  visible aircraft repositioning on already-connected clients of a
  chained slave router.** The master's private "start" response
  (e.g. `Qs122`) was forwarded unconditionally to any connected
  frankenrouter, regardless of whether that router was actually
  welcoming one of its own clients. The receiving router had no way
  to tell the message was meant to stay private, and would
  re-broadcast it locally using its own unrelated timing state. Fixed
  by tracking, per connection, when it last relayed a `start` request
  upstream, and only forwarding the private response to a
  frankenrouter that has one currently in flight.
- **Bug fix: the previous START-mode fix (1.4.0) didn't actually
  work.** Its window check was keyed off `router.last_load3`, which
  is only updated when a `load3` message is itself routed - but the
  `load3` sent to a newly-welcomed client bypasses routing entirely,
  so the check was effectively always false. Now keyed off
  `router.start_sent_at`, which is set at the moment the router
  actually sends `start` upstream.

## 2026-07-12: version 1.4.0

- **Flight Info page now driven by Flight Centre.** A planned flight's
  data is sent to the router automatically from Flight Centre (via
  frankenpush). It is no longer possible to edit planned flight
  information (crew, airline, route, etc.) directly in the router
  control panel; the in-flight scratchpad and checklist toggles are
  still available there. Related config file entries that are no
  longer needed were removed.
- **GPS jamming/spoofing improvements.**
  - The spoofed GPS position is now propagated to Navigraph Charts'
    moving map via the PSX SimLink Bridge, by feeding it fake Qs121
    data calculated from the true position plus the GPS drift.
  - While jamming is active, the SimLink Bridge now sees a
    slowly-changing mix of the true position and several implausible
    decoy positions, rather than a frozen position (which was itself
    a giveaway that something was wrong).
  - The Qs121 keepalive that re-broadcasts stale data for a stationary
    aircraft is now inhibited unless the aircraft is confirmed on the
    ground, since it could otherwise interfere with gate
    repositioning while airborne but momentarily stationary (e.g.
    paused).
- **MSFS weather bridge & wind corridor automation.** The router web
  UI's weather zones page gained a live MSFS bridge status section
  (in-cloud, QNH, wind vertical, precip) with sync toggles, and the
  wind corridor can now be refreshed automatically from hourly
  OpenMeteo forecast data during flight.
- **Bug fix: Qs122 (a START mode variable) was incorrectly filtered
  from upstream outside of an active client welcome.** This meant
  e.g. an EFB-initiated repositioning never reached the PSX main
  clients (one of which runs the boost server), desyncing shared
  cockpit instances. Qs121 would normally paper over this, but PSX
  does not send Qs121 while stationary.
- **Router type handling made more robust.** Elevation, traffic and
  flight control filters are now explicitly forced off for `master`
  and `standalone` routers; those router types now shut down if they
  end up connected to a frankenrouter upstream (which should never
  happen); the router type is now shown in the web UI.
- **Code review pass: several correctness bugs fixed and dead code
  removed**, including:
  - A missing exception guard around the parking-brake-release fix's
    `Qh397` cache lookup that could crash the message forwarder task
    entirely.
  - An unbound/stale `reader`/`writer` reuse on unexpected upstream
    connect errors.
  - `addon=FRANKENMSFSBRIDGE` was incorrectly filtered even when
    relayed legitimately from upstream, unlike the equivalent
    `Qi198` filter.
  - The FRDP SHAREDINFO "should never happen" invariant guard now
    also covers `standalone` routers, not just `master`.
  - An unescaped `.` in the frankenrouter self-identification regex,
    two unused `RulesCode` enum members, and a couple of latent
    missing-`continue` bugs in the connection retry/read loops were
    also cleaned up.
- **Command line option cleanup.** Removed a number of command line
  options that were unused, redundant with the config file, or better
  handled as fixed internal values: `--forward-please-be-so-kind-and-quit-upstream`,
  `--read-buffer-size`, `--housekeeping-interval`, `--upstream-interactive`,
  and the entire router state-cache-to-disk feature
  (`--use-state-cache`, `--state-cache-file`, `--no-state-cache-file`).
  The router's variable cache is now always in-memory only for the
  lifetime of the process and is never read from or written to disk.
  Removed options are still accepted but now print a deprecation
  warning instead of failing outright.
- **Master addon duplicate-check patterns updated:** removed the
  little-used `TURB`/`UTIL` patterns and the separate "at least one
  BACARS client" warning check; added a `WEATHER` pattern to match
  frankenweather's client ID.
- The router now flushes its log and traffic log files every 60
  seconds, to help with mid-flight log analysis.
- Added a button under *Util* in the web UI to force aircraft wheels
  to ground level.
- Own (potentially large) `addon=` messages in psxhacks' own
  namespaces are no longer sent to `nolong` clients regardless of
  their current length, matching how other long messages are already
  withheld.
- Fixed a broken EXE build.

## 2026-07-04: version 1.3.8

- **Event log.** The router now maintains a log of significant in-flight
  events, written to a file alongside the router log and viewable live in
  the web UI under *Util > Event log*. Events include changes to MCP window
  content, PSX human pilot settings, and shared cockpit state transitions.
- **Fix: master sim router elevation filter causing PSX to use built-in
  elevation database.** When a slave sim was stationary the Qi198 value
  sent by its MSFS Router did not change, causing every received Qi198 on
  the master router to take the "send upstream only" code path in the
  rules engine. That path forwarded the value to PSX but did not update
  the router cache age for Qi198. After 60 seconds the housekeeping check
  concluded no elevation was being received and sent `Qi198=-999999` to
  PSX, switching it back to its internal elevation database. The cache is
  now updated on every received Qi198 regardless of whether the value
  changed, keeping the housekeeping check satisfied.
- **Fix: master sim router incorrectly enabling elevation, traffic and
  flight control filters on upstream connect.** All router types enabled
  these filters on every upstream reconnect. Master sim routers must never
  block elevation or traffic data from reaching PSX, so the filter enable
  is now skipped for `type = master` routers. The flight control filter
  status display also now always shows `off` for master routers.

## 2026-06-30: version 1.3.7

- **Hold client connections until upstream is ready (default on).** The
  router now waits for the upstream PSX main server or master router to
  complete its welcome sequence (i.e. send `load3`) before it opens its
  listening port to clients. This guarantees that every connecting client
  receives a full and current set of PSX variables, rather than an empty
  or stale cache. Once the upstream has welcomed the router at least once,
  the port stays open even if the upstream later disconnects and
  reconnects. Opt out by setting `wait_for_upstream_welcome = false` in
  the `[listen]` section of the config file.
- **FRDP password hashing.** Passwords are no longer sent in cleartext
  over the network. When connecting to an updated upstream router, the
  downstream now authenticates with an HMAC-SHA256 challenge-response
  (the upstream sends a one-time nonce; the downstream replies with
  `AUTH:hmac-sha256:<HMAC-SHA256(password, nonce)>`). Old routers that
  do not issue a challenge still receive the cleartext password, so
  mixed-version networks continue to work during the transition.
- **Bad-password handling.** When authentication fails, the upstream
  router now sends an explicit `AUTH_FAILED:<reason>` message before
  closing the connection. The downstream router intercepts this, logs a
  prominent error (with `!` separator lines), stops the reconnect loop,
  and prompts the user to press a key before exiting. Previously the
  router would silently retry the bad password in an endless loop.
- **Password character validation.** Passwords in the config file
  (`match_password` and `[[upstream]] password`) are now validated on
  startup; only printable ASCII characters (`!` through `~`, no spaces)
  are accepted. The same check applies to passwords entered interactively
  in dumb-client mode or with `--upstream-interactive`.

## 2026-06-18: version 1.3.6

- Added weather control panel to the router web UI

## 2026-06-06: version 1.3.5

- Document how to configure the flight info page
- Make it more clear that observer mode is passive observer mode (you
  cannot be observer and e.g do pushback)
- Add new flight info toggle "Captain is VATPRI"
- Make the state cache file opt-in. We probably don't want or need the
  variable cache to be persistent. Make it opt-in and consider
  removing later.

## 2026-05-24: version 1.3.4

- Remove temporary SRSL filter (SRSL 0.3 now supports shared cockpit)
- Add possible workaround for IRS alignment failures

## 2026-05-20: version 1.3.3

- Observer mode controllable from web interface
- Show critical errors in web interface
- Check network for new errors (e.g more than one BACARS)
- Disconnect clients if write buffer too big
- Improve message rate monitoring
- Exponential backoff delay when reconnecting to upstream
- Drop PTT presses from other sims
- Use UTC in logs
- Possible workaround for "rubberband bug" (send Qs121 when main server is not)

## 2026-05-14: version 1.3.2

- Added flight information page in the router web UI. This can be used
  as a scratchpad for shared cockpit data, e.g who sits in which seat,
  which route we are flying, airframe, etc.
- Added a "session password" feature - the master sim owner can now
  generate a random session password and shared that with the crew,
  who can use that instead of a normal static password to connect to
  the master sim router. This is intended both to make it easier to
  handle multiple master sims, but also to make it less likely that
  people accidentally connect to an active master sim that is in use
  without realizing it.
- Router web UI revamped
- Elevation and traffic filters easier to use

## 2026-05-03: version 1.3.0

- Router network error reporting: each router now includes an `errors`
  list in its FRDP ROUTERINFO message. The master sim router collects
  errors from all routers and triggers the FRANKENROUTER master caution
  if any router has an active error. Errors are also shown in the
  status display of every router in the network.
- The following conditions are now reported as errors:
  - Write buffer for a connection exceeds `write_buffer_critical_limit`
    (renamed from `write_buffer_warning`)
  - Received or sent messages per second for a connection exceeds the
    new `received_messages_per_second_critical_limit` /
    `sent_messages_per_second_critical_limit` settings (default: 60/s)
  - More than one sim sending MSFS elevation data to PSX
  - No sim sending MSFS elevation data to PSX (master sim router only)
  - More than one sim sending vPilot traffic data
  - No sim sending vPilot traffic data (master sim router only)
- Configurable per-sim keyword filtering: `filter_from_other_sim`
  drops listed keywords when received from a frankenrouter in a
  different simulator; `filter_to_other_sim` suppresses listed keywords
  when forwarding to frankenrouters in other simulators. Useful for
  cockpit lighting variables (Qh6–Qh12) that should not bleed between
  simulators in a shared cockpit setup.
- Removed non-functional Alt-F4 / window-close protection (it was
  advertised in 1.2.0 but could not be made to work reliably on modern
  Windows). Ctrl-C protection is still in place.
- Bug fix: master router no longer incorrectly enables its own
  elevation/traffic filters when broadcasting SHAREDINFO.
- Bug fix: jettison selector workaround no longer crashes when the
  router is not connected to upstream.
- Maintenance: replaced deprecated aiohttp `make_handler()` API with
  the `AppRunner`/`TCPSite` API.

## 2026-05-02: version 1.2.0

- Single-click setting of elevation and traffic filters. Now only one
  person needs to do this, and the other routers change their filters
  automatically.
- Make it more difficult to accidentally stop the router with e.g
  Control-C or Alt-F4
- Workaround for jettison selector bug
- Warn if routers in the network run different versions
- frankenrouter_ident.py will now send both ID and display name

## 2026-04-24: version 1.1.7

- Major changes to improve latency. We now batch forward messages that
  are in the queue (so we don't add latency, we just batch the
  messages to each recipient and then send them in one go)

## 2026-04-24: version 1.1.6

- Minor improvement to "basic mode" on-screen info

## 2026-04-12: version 1.1.5

- Performance improvements, including using TCP_NODELAY
- Include the last 10 FRDP RTT measurements in routerinfo, allows all
  routers to see how the other router-to-router connections in the
  network are doing

## 2026-03-26: version 1.1.4

- A/P disconnect button will now enable the flight controls in your
  sim (i.e no need to use frankenusb just for this)
- Performance improvements

## 2026-03-25: version 1.1.3

- add per-client message/s and bytes/s to API
- minor improvements to /api/stats
- bug fixes

## 2025-12-18: version 1.1.2

- Minor bug fixes, e.g fixing situ load and save that was broken when
  we optimized some things in 1.1.0
- Remove some unwanted debug output.

## 2025-12-08: version 1.1.0

- Stop sending (the rather long) FRDP ROUTERINFO and SHAREDINFO
  messages to non-frankenrouter clients. This caused problems for some
  embedded clients with limited cpu or memory. However, this also
  means that you now need to be a little careful when using multiple
  routers in your sim, see the "PSX network topology" section of
  [README.md](../README.md)
- Changes to client name handling to be more like other PSX routers
  (message on the format name=X:Y are now interpreted as X being a
  short client identifier that is different if you have multiple
  copies of that addon running, while Y is a longer more descriptive
  name).
- Various changes to improve how the router works in more complex
  simulators with many (tested with >50) clients.
- More performance data available in API (messages/second, etc.)
- Log files (both the traffic log and the status output log) can now
  be rotated when they reach a certain size (and a configurable number
  of old versions kept on disk).

## 2025-12-01: version 1.0.4

- Show router version in status display, and from now on - update the
  router version number for each publicly available release. Not all
  router versions might a changelog entry, though.

## 2025-??-??: version 1.0

- Selectively filter Qs119 to avoid unwanted printouts, e.g after
  "bang"
- Add toggleable filter for elevation injection from MSFS (for shared
  cockpit - avoids more than one sim trying to control the shared
  aircraft's elevation).
- Add toggleable filter for traffic data from the vPilot plugin (for
  shared cockpit - avoids having more than one sim injecting other
  aircraft's position into PSX)
- Improve filtering to PSX.Sound to avoid nuisance sounds after "bang".
- Filter most CPDLC messages so they won't be printed by BACARS
- Various API improvemends (better documentation, disconnect client,
  IP blocklist, ...)
- Improved flight control lock for shared cockpit, filtering moved
  from frankenusb to the router to handle even flight controls
  connected via PSX or other I/O solutions.
- Add API call to print messages (used in shared cockpit to route
  vPilot private messages to the shared sim printer)
- Can now switch to another shared cockpit master sim (or local PSX
  main server) using the API or a simple web page.

## 2025-09-19: version 0.9

- Support for the PSX 10.184 clientName keyword
- Improve multi-router support

## 2025-08-03: version 0.8

- Simplify shared cockpit slave sim setup - no config file needed
- Binary frankenrouter.exe available

## 2025-07-20: version 0.7

- Now has a single set of forwarding rules in a unit-testable module
  (rules.py)
- Various minor improvements

## 2025-07-12: version 0.6

- Improve documentation
- Add basic REST API
- Improve performance monitoring
- Use TOML for config file
- Start tracking variable stats
- Use addon= prefix for FRDP messages instead of frankenrouter=
- Start moving parts of the code into separate modules

## 2025-06-30: version 0.5: first proper release

- All addons (at least in my sim) are working when connected to the router
- Stable enough for long flights
- Useable for shared cockpit
