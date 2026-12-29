# Configuring the router

## Default values, configuration file and command line options

Frankenrouter uses a configuration file in [TOML](https://toml.io/)
format.

Some config file options can be overridden with command line
options. Run frankenrouter with the `--help` option to see the command
line options available.`

You can choose which config file to use on startup using the
`--config-file` command line option.

If you do not use the `--config-file` option, the default file
`frankenrouter.toml` will be read.

You can also do some config changes while the router is running using
the REST API, e.g

- Allow or disallow access from a remote sim (based on IP address or
  password)
- Disconnect and block a client (in case someone forgets their slave
  sim on).
- Force the router to change upstream connection

For complete example config files, see the
[`router/config_examples`](config_examples/) directory.

## Config file sections

All sections are optional. If you omit a section, the router will use
some safe default (e.g allow connections from 127.0.0.1, not log
traffic, etc.)

Note that some sections have two brackets around the name. This means
that that section can be listed more than once in the file. E.g
`[[access]]`, NOT `[access]`.

### `[identity]`

- `simulator`: a string desribing the name of the simulator the router
  is located in. Every sim in a shared cockpit needs its own name: the
  routers tell sims apart by it. A slave sim with the master sim's name is
  taken for the master sim (it can never get a seat, for one), so the
  master router reports a `(ROUTER)` error when a slave router connects
  with its name. This is easy to get wrong when you run a master and a
  slave router yourself: name them e.g. "CRAVE-MASTER" and "CRAVE".
- `router`: a name describing the router. If you only have one router
  in your sim, you can use the same name as for the simulator.
- `type`: set this to "master" (master router in a shared cockpit
  setup), "slave" (router in a slave sim in a shared cockpit setup) or
  "standalone" (single router not part of a shared cockpit setup).
- `stop_minded`: if you want the router to stop if encountering
  unhandled but not necessarily fatal problems, set this to
  true. Useful for e.g router development.

Example:

```text
# Hint: you can use comments in the comfig file
[identity]
simulator = "FrankenSim"
router = "router1"
type = "slave"
```

### `[seat]`

Shared cockpit only (slave routers). What this sim's router does locally
when the sim's seat changes (seats are assigned on any router's `/efb`
page or `/utils/sims`, and stored by the master in SHAREDINFO). PSX
layouts are local to each sim, so each sim configures its own.

- `send_layout`: send `layout=<n>` to this sim's own PSX instances when
  its seat changes (default false).
- `layout_left`, `layout_right`, `layout_observer`: the layout number for
  each seat (defaults 1, 2, 2). Several seats may use the same layout.

The PSX.NET.VATSIM audio control panel (`SELECT_ACP:LEFT|RIGHT|CENTER`)
is always set by the router, no configuration needed.

Example:

```text
[seat]
send_layout = true
layout_left = 1
layout_right = 2
layout_observer = 2
```

### `[listen]`

- `port`: the port number the router should listen on
- `rest_api_port`: the port the router web interface and REST API
  should listen to. Defaults to 8747. If you do not want to use the
  web interface, set to false.
- `rest_api_shutdown_enabled`: set to true to show a "Shutdown
  router" button in the web interface. Defaults to false, since most
  users stop the router by other means (closing the start-script
  console, a process manager, etc.) and an accidental tap on a
  shared/EFB-embedded screen would be disruptive. A direct API call
  to shut the router down still works regardless of this setting.
  A router shut down this way closes its console window without
  waiting for Enter.
- `max_new_connections_per_minute_per_ip`: caps how many new connections
  on `port` (the actual PSX protocol port, not `rest_api_port`) a single
  source IP may open within a rolling 60-second window; further attempts
  are refused until the window clears. Defaults to 30. Set to 0 to
  disable the limit.

Note: the normal port for a PSX router is 10748. If you want to use
the router as a drop-in replacement for your PSX main server for a
shared cockpit setup, you probably want to use port 10747, as your
addons will already be configured to connect to that port.

### `[[upstream]]`

This section can be listed several times in the file. Each one
describes one upstream connection. An upstream connection can either
be directly to a PSX main server, or to another frankenrouter.

- `default`: set to true for the upstream that the router should
  connect to on startup. In most cases, this will be a PSX main server
  or other frankenrouter in your own sim.
- `name`: a name that identifies this upstream connection
- `host`: the upstream hostname or IP that the router should connect
  to.
- `port`: the upstream port that the router should connect
  to.
- `password`: if set, use this password to auenthicate to the upstream
  router. Only use this if the upstream is a frankenrouter that has a
  password configured.
- `on_forced_disconnect`: only relevant for the edge router of a
  `slave` sim (i.e. its own upstream connects to a router in a
  *different* sim, not another router within the same sim) - what to
  do when another sim sends a FRDP DISCONNECT_SIM message targeting
  this sim (see the web UI's Utils &rarr; Connected sims page). One of:
    - `disconnect` (default): drop the upstream connection and stay with
      no upstream at all until someone clicks "Reconnect to last
      upstream" on the start page.
    - `switch`: drop the upstream connection and immediately reconnect to
      this (the default/configured) upstream instead.
    - `ignore`: don't act on DISCONNECT_SIM messages at all.

Example - just one upstream:

```text
[[upstream]]
default = true
name = "My local PSX main server"
host = "127.0.0.1"
port = 10747
```

Example - three upstreams

```text
[[upstream]]
default = true
name = "My local PSX main server"
host = "127.0.0.1"
port = 10747

[[upstream]]
name = "Macroflight's master sim"
host = "123.123.123.123"
port = 10748

[[upstream]]
name = "Voipmeister's master sim"
host = "145.12.14.22"
port = 10748
```

### `[log]`

The router writes three logs in `directory`, named after the simulator
and router names from `[identity]` (characters that aren't safe in a
file name, such as spaces, become `_`):

- `<sim>-<router>-router.txt`: what the router prints, its status and
  warnings.
- `<sim>-<router>-traffic.txt`: every message the router receives and
  sends (traffic log).
- `<sim>-<router>-simevents.txt`: sim events (connections, MCP changes,
  FMA changes, ...).

All three are rotated at the top of every UTC hour: the hour's file is
renamed to `<sim>-<router>-<log>-<YYYY-MM-DD_HH>.txt` (the UTC hour it
covers) and gzipped (`.txt.gz`, which Windows 11 opens in File Explorer;
`zcat`/`zgrep` on Linux), in the background. Traffic logs shrink to
about 17% of their size: a WorldFlight master router writes about 125 MB
of traffic log an hour, a slave about 40 MB. Every line is written to
disk at once, and each file is closed and reopened every minute so that
Windows (File Explorer, sync tools such as Syncthing) shows its current
size while the router runs. The router's web UI has a *Download logs*
page listing them all with the time each covers.

Logs under the names older versions used (`frankenrouter-<router>.log`,
`<router>-traffic*.psxnet.log`, `<router>-simevents.log`) are gzipped at
startup and deleted along with the hourly logs: once `keep_hours` hours
of hourly logs exist, the ones older than all of those go, and with
`keep_gb` they're the first to go.

- `traffic`: defaults to `true`. Set to `false` to stop logging traffic.
- `directory`: the directory the logs are written to (default: the
  current working directory of the router process).
- `keep_hours`: how many rotated hours of each log to keep, default `48`
  (two days of router running; hours when the router isn't running don't
  count). `0` keeps them all.
- `keep_gb`: if set, also deletes the oldest logs (all three, rotated and
  old-style together; never the current ones) to keep them within this
  many gigabytes. The default, `0`, sets no size limit. Set both to `0`
  to keep everything.
- `unknown_addons`: if set to true, `addon=` messages from addons the
  router doesn't recognise are logged ("Non-frankenrouter addon message
  ... forwarded"). The default is false, which only logs them at debug
  level. They are forwarded either way.

`traffic_max_size`, `traffic_keep_versions`, `output_max_size`,
`output_keep_versions` and `compress_old` are no longer used: the router
starts with them, with a warning.

Example:

```text
[log]
directory = 'C:\fs\PSX\Routerlogs'
keep_hours = 168
```

### `[psx]`

- `variables`: The path to the Variables.txt file (from the Devel
  folder of your Aerowinx installation or [downloaded from the
  Forum](https://aerowinx.com/assets/networkers/Variables.txt)). If
  the file is not found, the router will print a warning and try to
  download a copy of the file from Aerowinx.
- `filter_flight_controls_ap_disc`: defaults to true. If set to true,
  pressing the A/P disconnect button on the yoke will turn off the
  flight control axis lock in your router and turn it on in all other
  slave sim routers, i.e giving you control. This can be handy if you
  don't use frankenusb for your controls but still wants to use the
  flight control lock.
- `qs121_keepalive`: defaults to true. PSX only sends `Qs121`
  (`PiBaHeAlTas` - pitch/bank/heading/altitude/TAS/lat/lon) at 5 Hz
  while the aircraft is moving, and stops sending it entirely once
  stationary - a possible workaround for the "rubberband bug" where
  other clients see a frozen/rubberbanding position. When enabled, a
  master or standalone router that hasn't seen a fresh
  `Qs121` for more than 1 second re-sends the last cached value,
  alternating a physically-imperceptible ±0.0006° (one 1e-5 rad unit) bank wobble so each
  keepalive is a distinct value (some PSX main clients ignore an
  identical repeat). Only sent once the aircraft is confirmed on the
  ground (`Qi257` "OnGround" == 1) - the same trick applied to a
  momentarily-motionless-but-airborne aircraft (e.g frozen/paused)
  would not be safe, so an unknown or not-yet-cached `Qi257` inhibits
  the keepalive (with a warning, at most once a minute) rather than
  assuming it's safe. Set this to false to disable it if it causes
  problems for you.
- `irs_align_fix`: defaults to true. A possible workaround for IRS
  alignment not finishing correctly across the network: once all three
  IRSes' `Qs355` ("IrsAlignTime") values reach ≥60000 (fully aligned)
  and stay there for 5 seconds, the router broadcasts
  `Qs355=102000;102000;102000` to upstream and all clients. Set this to
  false to disable it if it causes problems for you.
- `parking_brake_fix`: defaults to false. If set to true, the router
  will automatically release the parking brake when the slave sim sends
  near-maximum brake pressure (>99%) while the parking brake is set.
  This works around badly calibrated brake pedals that prevent the
  parking brake from releasing when pressed. Only enable this if you
  actually experience the problem.
  Only applies to slave sim routers.
- `filter_from_other_sim` / `filter_to_other_sim`: both default to an
  empty list (no filtering). Lists of PSX keywords that should be
  dropped when received from - or not sent to - a frankenrouter
  belonging to a different simulator, in a shared-cockpit setup. This
  prevents one sim from inadvertently overwriting local state on
  another sim. A common use case is cockpit lighting, so each sim's own
  lighting switches don't drive the other sim's lights, e.g:
  `Qh6` LtStorm, `Qh7` LtOvhd, `Qh8` LtDome, `Qh9` LtGlrshPanel, `Qh10`
  LtGlrshFlood, `Qh11` LtAislePanel, `Qh12` LtAisleFlood.
- `gps_spoofing_egress`: defaults to false. Opt-in support for the PSX
  Instructor Station's GPS jamming/spoofing scenario: while active,
  adjusts outgoing `Qs121` messages sent specifically to the client
  named "PSX SimLink Bridge" (the psx_simlink_bridge addon, used to
  feed an external moving-map app), so it sees the same erroneous
  position the aircraft's own GPS/FMC would see rather than the real
  one. While spoofing, this tracks the FMC's resulting (possibly
  erroneous) lat/lon/altitude and sends that instead of the true
  position; while jamming (a jammed GPS gives the FMC no fix at all, so
  there's no erroneous position to compute), it sends a
  slowly-switching random mix of the true position and several decoys
  instead. Set this to true to enable it.
- `jettison_resync_fix`: defaults to true. PSX recomputes some ECON
  variables internally as a side effect of another one changing (e.g
  `Qh274` "JettSelSystem" when `Qi25` "CfgJettisonMlw" changes) without
  always broadcasting the recomputed value onto the network (see
  [Aerowinx forum
  topic](https://aerowinx.com/board/index.php/topic,7861.0.html)).
  When enabled, the router asks its own upstream to resend its current
  state via `bang` whenever it sees `Qi25` change, and only forwards
  whatever actually turns out to differ. This is somewhat intrusive (a
  full private state resend on our upstream connection can have side
  effects, e.g some addons react to a variable arriving even if its
  value is unchanged), so set this to false to disable it if that
  causes problems for you.
- `collision_damage_off`: defaults to true. PSX's Instructor > Human >
  Traffic > "Collision causes damage" (bit 1 of `TfcBits`, `Qi202`)
  breaks the aircraft when VATSIM traffic comes close, even on the
  ground (on 2026-11-03 it gave a cabin explosion, hydraulic leaks,
  engine FOD and compressor stalls at the gate). A master router turns
  it off whenever it finds it on (it's checked every 10 s with the other
  enforced settings), on the PSX main server and on all its clients.
  Set this to false only to test what collision damage does.
- `known_good_situ_enabled`: defaults to false. Opt-in safety net that
  resets the router's own cached variable state to a known-good baseline
  (the bundled `router/known-good.situ`) before any client is welcomed
  with it. Behavior depends on `[identity] type`:
    - `master`: once at startup, after this router's own upstream has
      sent its welcome, wait 5s, load the known-good situ into the
      cache **and replay it onto the real upstream PSX Main Server**
      (a genuine `load1`/`load2`/&lt;burst&gt;/`load3` sequence, matching
      what a real Instructor-triggered situ load looks like on the
      wire -- confirmed via a live capture of one), then wait another 5s
      before starting to accept any client connections -- so the live
      simulation itself, and the very first welcome every client ever
      gets, both start from it.
    - `slave`: before each attempt to (re)connect to this router's own
      upstream (including the first one), load the known-good situ into
      the cache and reset every already-connected client's welcome
      (`load1`/.../`load3`, same as the `/utils` &rarr; "Reset clients"
      button), then wait 5s before actually connecting. There is no real
      PSX Main Server on the other end of a slave's upstream link at that
      point (it hasn't connected yet), so nothing is sent upstream in
      this case -- only `master` touches the real simulation.
    - `standalone`: no effect -- neither case applies.

  Friendly names in the situ file that don't resolve to a known Q-code
  are logged as a warning and skipped; everything else still loads. Set
  this to true to enable it.

Example:

```text
[psx]
variables = 'C:\fs\PSX\Variables.txt
```

### `[[access]]`

This section can be listed several times in the file. Each access
section describes one rule that control who can connect to the router
and what access level (e.g full, read-only) they get.

Each client will be given access based on its IP address, whether it
provided a password, etc.

The rules are checked in the order they appear in the config file and
the client is given access based on the first rule that matches.

So e.g if you want to give read-only access to anyone in the IP
network 123.123.123.0/24 and full access to anyone using a password,
you should place the password rule first.

Each group will have a human-readable display name, which is
displayed in the status display.

- `display_name`: The human-readable name that will be displayed in
  the status display. This is limited to 24 characters.
- `access level`
    - If set to `blocked`, matching clients will be automatically
      disconnected.
    - If set to `full`, matching clients will have full read/write
      access to the PSX network.
    - If set to `observer`, the client will have read-only access to
      the PSX network (but can send the demand keyword).
- `match_ip`: If set, any client connecting from this list of IPv4 or
  IPv6 networks will match. Note: to allow just one IP and not a
  larger network, use the `/32` (IPv4) or `/128` (IPv6) prefix notation.
  To allow any IP to connect, set to `[ "ANY" ]`.
  The old key name `match_ipv4` still works but is deprecated.
- `match_password`: If set, the router requires that the client provides
  this password to be given access.

Note: if both `match_password` and `match_ip` are set, the client must
have both an approved IP address and provide the password.

Example:

```text
[[access]]
display_name = "Main sim PC"
match_ip = [ "127.0.0.1/32", "192.168.86.9/32" ]
level = "full"

[[access]]
display_name = "Remote CDU on iPad"
match_ip = [ "192.168.86.8/32" ]
level = "full"

[[access]]
display_name = "A board in my sim I/O network"
match_ip = [ "192.168.52.0/24" ]
level = "full"

# RemoteSim can only connect from this IPv6 address
[[access]]
display_name = "RemoteSim IPv6"
match_ip = [ "2001:db8::42/128" ]
level = "full"

# RemoteSim can only connect from this IP address and must provide a password
[[access]]
display_name = "RemoteSim"
match_ip = [ "123.123.123.123/32" ]
match_password = "some secret"
level = "full"

# RemoteSim2 can connect if a password is provided
[[access]]
display_name = "RemoteSim2"
match_password = "some other secret"
level = "full"

# Anyone can connect if they know the session password
# (set in the master sim router web interface)
[[access]]
display_name = "Sim using session password"
use_session_password = true
```

If you want any addon or router to be able to connect to your router
without a password (only use if there's a firewall between you and the
Internet):

```text
[[access]]
display_name = "Any client"
match_ip = [ "ANY" ]
level = "full"
```

### `[[check]]`

This is a list of checks that can be used to verify you have the
expected number of various addons connected to the sim.

This section can be listed (and usually will be) listed several times
in the file.

- `checktype`:
    - If set to `is_frankenrouter`, the number of connected
      frankenrouter clients are counted.
    - If set to `name_regexp`, the number of clients where the display
      name (whether given by the config file or by the client sending
      name=) will be counted.
- `limit_min`: if fewer than this many matching clients found, the
  router will show a warning in the status display.
- `limit_max`: if more than this many matching clients found, the
  router will show a warning in the status display.

For the `name_regexp` check:

- `regexp`: a regular expression that should match the clients we want
  to check.

Example:

```text
[[check]]
type = "name_regexp"
regexp = '.*PSX .*'
limit_min = 5
limit_max = 5
comment = "There should be exactly 5 PSX main clients connected"

[[access]]
type = "name_regexp"
regexp = '.*BACARS.*'
limit_min = 1
limit_max = 1
comment = "There should be exactly one BACARS"
```

### `[[egress_name_filter]]`

A per-client-name egress keyword filter: withholds specific keywords
(Q-codes) from any connected client whose display name matches a given
regular expression. This is a config-side workaround for clients that
cannot be relied on to request PSX's own `nolong` protection
themselves -- e.g. hardware boards connecting through a third-party
router that never sends `nolong` on their behalf, but that still can't
handle particular long or otherwise unwanted variables. It applies
regardless of the sending client's own `nolong` state, and regardless
of whether the keyword is tagged `NOLONG` in `Variables.txt`.

Applies everywhere a keyword could reach a matching client, not just
ordinary live traffic: also the initial welcome a client gets on
connect, and any later full resend to it (a bang reply, or "Reset
clients").

This section can be (and usually will be) listed several times in the
file -- one entry per group of clients/keywords to filter.

- `match_name`: a regular expression matched against the client's
  display name (the same name shown elsewhere in the router, e.g. in
  `[[check]]`/`[[access]]`).
- `keywords`: a non-empty list of keywords to withhold from matching
  clients. Besides literal Q-codes, the special name `ALLNOLONG` can be
  included as shorthand for every keyword the real `nolong` protection
  would withhold (i.e. every keyword tagged `NOLONG` in
  `Variables.txt`) -- useful for a client that would benefit from
  `nolong` but never sends it.
- `log`: if `true`, every dropped message is logged at `INFO` level
  (useful while setting this up); defaults to `false` (silent, logged
  at `DEBUG` only).

Example (withhold the BACARS/weather-printer text and two extra
keywords from any client whose name starts with "dumbclient"):

```text
[[egress_name_filter]]
match_name = '^dumbclient.*$'
keywords = ["Qs119", "Qs123", "Qs666", "ALLNOLONG"]
log = true
```

### `[sharedinfo]`

The `crew`, `airframes`, `portal_account`, `airline_icao` and
`checklist` settings are no longer used (the flight info page they fed
has been removed). Old config files that still set them load fine, but
the router logs a warning suggesting they be removed.

### `[crew_alertness]`

A crew alertness monitor in the master router, working like CMC-PSX's
(version 1.13; CMC-PSX alerts on its own sim's network, while this one
covers the whole shared cockpit). Only used by a router of type
`master`. Every `Qh` variable a client writes counts as crew input:
switches, knobs, levers, CDU keys, MCP, EFIS, EICAS panel, audio panel,
PTT. Only inputs that pass through a router count: controls used on the
PSX main server itself, or on a PSX instance connected straight to it
rather than to a router, don't (the router only sees PSX's own changes,
which it can't tell apart from crew input). With no crew input for a
while, the router puts `PILOT RESPONSE` on
the EICAS, first as an advisory, then a caution, then a warning (PSX's
free messages `FreeMsgA`, `FreeMsgC`, `FreeMsgW`; the caution and
warning come with PSX's master caution or warning and sound), and, if
set, broadcasts `sound` to all sims. The next crew input clears it.

It only runs at or above `min_altitude` (FL200), in flight, and (with
`stop_when_paused`) not while PSX is paused or in motion freeze;
descending below FL200, landing, pausing, or turning it off clears an
alert. In a climb no alert is raised (the timer keeps running, so it can
come at level-off); in a descent the shorter descent times apply. The
timer measures wall clock time, not PSX's clock, so time acceleration
doesn't make it come sooner. A message is only cleared if the slot
still shows our text, so it never removes someone else's message (the
router's own `(ROUTER)` warning shares the warning slot).

The Utils page of the master router, and of every slave router (from
the master's SHAREDINFO), shows whether the monitor is on, how long ago
the last crew input was, the phase and the times that apply, and which
alert is up; its button turns the master's monitor on or off until the
master router restarts. Its Test button shows `PILOT RESPONSE` as a
warning (with PSX's warning sound) and sends `sound`, until the next crew
input or for 30 seconds at most, so crews can hear what the alert is
like; it works whether the monitor is on or off.

```toml
[crew_alertness]
mode = "on"
sound = "addon=CABINT;;;;Help.mp3"
```

- `mode`: `"off"` (the default), `"on"` or `"debug"`: the state at
  startup. `"debug"` also logs every crew input that resets the timer at
  `INFO`; alerts shown and cleared are always logged at `INFO`.
- `cruise_minutes`: minutes without crew input before the advisory,
  caution and warning in cruise, default `[15, 20, 25]` (CMC-PSX's).
- `descent_minutes`: the same in a descent, default `[5, 6, 7]`.
- `message`: the EICAS text, at most 16 characters, default
  `"PILOT RESPONSE"` (CMC-PSX's).
- `min_altitude`: no alerts below this many feet, default `20000`.
- `ignore`: more variables that don't count as crew input, by name
  (`"SpdBrkLever"`) or Q-code (`"Qh388"`). `Tiller` and `ParkBrkLev` are
  always ignored: hardware sends them all the time without anyone
  touching anything.
- `stop_when_paused`: defaults to `true`: while PSX is paused or in
  motion freeze it counts as on the ground.
- `sound`: a whole message the router broadcasts to all sims when an
  alert goes up or steps up, e.g. PSX Sounds' `addon=CABINT;;;;Help.mp3`.
  Empty (the default) sends nothing.
- `sound_repeat`: send `sound` again every this many seconds while an
  alert is up; `0` (the default) sends it once per level.

### `[quarantine]`

The post-connect quarantine: for a while after a downstream connection
is made, the router drops that connection's writes of certain variables
and logs each one at `INFO` (`Quarantine: dropping ...`). PSX instances
and addons that have just connected, or a slave sim that has just joined
the master, send their own stale state for a while: a stale malfunction
failed all AC buses in the shared cockpit, a slave set the A/P disconnect
wailer, and slave sims sent their old weather up to two minutes after
joining. Every router type does this (on the master it catches slave
sims joining; on a slave, its own PSX instances restarting). Writes after
the quarantine, e.g. a malfunction set from a slave sim or manual
weather, pass. Upstream is never quarantined. A welcome reset ("Reset
clients", or the automatic one, see `client_auto_reset_delay`) restarts
the quarantine for that client, since a PSX main client writes the same
values after any welcome. When the router has a different value cached,
it also sends that back to the client whose write it dropped (logged as
`Quarantine: giving ... back`), at most 3 times per variable: the client
has already applied its own value, and PSX doesn't send it the right one
again. A PSX main client that keeps its own empty wind corridor
(`WxCorridorTxt`) shows a different wind, temperature and IAS.

A client can exempt itself by sending
`addon=FRANKENROUTER:1:NO_QUARANTINE` (logged as a `WARNING`). It's for
test tools that connect and load a situ at once; nothing in normal use
should send it.

The built-in table:

| Variables | Time | From |
|---|---|---|
| `Mf*` (every malfunction, e.g. `MfAcBus1`) | 30 s | all connections |
| `TkofRefNg` (TAKEOFF REF CG/TRIM and RWY/POS) | 5 s | all connections |
| `MaweaBits` (master warning bits, incl. the A/P disconnect wailer) | `default_seconds` | all connections |
| `FuelCtrL`, `FuelCtrR` (centre tank pump switches) | 10 s | all connections |
| `CfgPin3Prog` (aircraft model pin programming) | `default_seconds` | all connections |
| Weather: `WxAloft`, `WxBasic`, `Wx1`-`Wx7`, `WxMode1`-`WxMode7`, `WxClust`, `Metar1`-`Metar7`, `MetarsUp`, `Windshear`, `WxCorridorSel`, `WxCorridorTxt`, `WxSigmet`, `SigmetOn`, `WxAutoSet`, `WxBurst`, `WxSlowTransit`, `WxBits` | 120 s | all connections except frankenweather (it sets all of these when it starts) |

```toml
[quarantine]
default_seconds = 60

[quarantine.variables]
WxSigmet = 0      # don't quarantine WxSigmet
"Mf*" = 45        # a trailing * matches a prefix
CfgPin2Prog = 30  # add a variable (all connections)
```

- `default_seconds`: the time for built-in entries without their own,
  default `60`.
- `[quarantine.variables]`: variable name to seconds. Changes a built-in
  entry's time (`0` turns it off) or adds a variable, which then applies
  to all connections. An unknown name is a warning at startup.

### `[performance]`

Various limits that control when the router prints warning messages
regarding its performance. Note: all of these variables have defaults,
unless you find that you get lots of false warnings you should not
need to change any of these settings.

- `write_buffer_critical_limit`: if a connected client's write buffer has
  more than this many bytes queued, a critical error is raised and included
  in ROUTERINFO so the master sim can trigger a master caution.

- `received_messages_per_second_warning_limit`: if a connection receives
  more than this many messages in a second (30s trailing average), a
  warning is raised. Default: 140.

- `received_messages_per_second_critical_limit`: if a connection receives
  more than this many messages in a second (30s trailing average), a
  critical error is raised. Default: 175.

- `sent_messages_per_second_warning_limit`: if a connection sends more
  than this many messages in a second (30s trailing average), a warning
  is raised. Default: 140.

- `sent_messages_per_second_critical_limit`: if a connection sends more
  than this many messages in a second (30s trailing average), a critical
  error is raised. Default: 175.

- `queue_time_warning`: if a message sits for longer than this in the
  router's internal forwarding queue, a warning will be shown.

- `total_delay_warning`: if the total forwarding delay (queue time +
  forwarding time) for a message is longer than this, a warning will
  be shown.

- `monitor_delay_warning`: the router's internal monitoring coroutine
  sleeps for a certain amount of time between runs. If this sleep
  takes longer than expected, it is a sign that the router is
  overloaded. If the sleep is extended by more than this amount of
  time, a warning will be shown.

- `frdp_rtt_warning`: warn if the FRDP RTT is longer than this many
  seconds.

- `clock_skew_warning`: only checked by the master router. If another
  router's clock (as self-reported in its own FRDP ROUTERINFO, and
  corrected for network delay using the measured FRDP PING/PONG round
  trip time where available) differs from the master's own clock by
  more than this many seconds, a warning is shown on the router
  console and on every sim's `/efb` web page (Router errors and
  warnings), however large the difference. It never puts a message on
  the EICAS. Default: 30.0.

- `clock_skew_critical`: no longer used: a clock difference is only
  ever a warning (see `clock_skew_warning`). Still accepted, so
  existing configs keep loading.

- `clock_sync_script`: local path to `start_scripts/sync_clock.ps1` (or
  an equivalent script). Checked by every router (not just master): the
  first time after connecting to its own upstream that this router
  notices its clock differs from its upstream's by more than
  `clock_skew_warning`, it launches this script once (fire-and-forget)
  to force a Windows clock resync. Empty (default) disables the
  feature; only useful on Windows. See `start_scripts/README.md` for
  the script itself, which self-elevates via UAC and has its own
  `$ClockSyncEnabled` opt-out.

- `load_marker_pause_enabled` / `load_marker_pause_delay`: experimental,
  unproven mitigation for a PSX Main Client occasionally ending up with
  diverged internal state (wrong engine/gear/LNAV state, stuck
  attitude, ...) after a situ load or a fresh connect. When enabled,
  the router pauses for `load_marker_pause_delay` seconds, both right
  before and right after sending/forwarding each of
  `load1`/`load2`/`load3` to downstream clients, after first flushing
  any writes already batched for throughput (see
  `Frankenrouter._pause_for_load_marker()`). One theory is that the
  router's own write batching can deliver `load1` and the burst of new
  state right behind it with none of the small natural gap a live PSX
  Main Server would have, leaving the client no time to act on `load1`
  (pause the sim) before new data arrives -- A/B testing could not
  reliably reproduce the original problem even with the pause
  disabled, so treat this as likely to help but not proven. Only
  applied for non-frankenrouter connections (a real PSX Main Client, or
  a real PSX Main Server upstream) -- a frankenrouter child applies its
  own pause when it relays further downstream, so pausing for it here
  too would just stack latency across hops.

  This is a live, network-wide setting, not a fixed per-router value:
  these two config options are only ever read as the *initial*
  on-connect state of a `master` router; from then on the current
  enabled/delay is distributed to every connected router over FRDP
  SHAREDINFO, and can only be changed live from a `master` router's own
  `/utils` &rarr; "Load marker pause" web page. A `slave` router's copy
  of these two options is ignored -- it only ever learns the current
  state from an incoming SHAREDINFO message. It can only ever be
  enabled on a `master` or `slave` router; a `standalone` router has no
  other router to synchronize with and refuses to start if
  `load_marker_pause_enabled = true` is set in its config.
  Default: `load_marker_pause_enabled = false`,
  `load_marker_pause_delay = 0.1`.

Example:

```text
[performance]
# Shared cockpit with some guy on the other side of the world,
# so only warn if ping times are above 500 ms
frdp_rtt_warning = 0.5
```

### `[filtering]`

- `orchestration_names`: display names of the clients that draw PSX's
  CBs in another simulator or show them, default
  `["PSX.NET.Orchestration", "PSX.NET EFB For Windows"]` (Orchestration
  puts them into MSFS, the EFB shows them); `[]` turns this off. While frankenweather (with
  `--advanced-zones`) announces a delay in its `FRANKENWEATHER:WXMODES`
  messages, every router gives these clients each weather-zone write
  (`Wx1`-`Wx7`, `WxMode1`-`WxMode7`, `Metar1`-`Metar7`) that many seconds
  late, so a CB appears, moves and goes in MSFS when PSX's weather radar
  shows it; everyone else (PSX, its main clients, other addons) gets them
  at once. frankenweather also describes each drifting CB in those
  messages (position, drift, the bearing to hold), every 5 s and on any
  change, and every router with such clients works out the zone's
  `WxMode` itself (`frankenrouter/orchestration.py`), at the rate
  frankenweather announces (`--orchestration-rate`, 1-20 Hz, default 5),
  each with the `TimeEarth` it's for (PSX sends that only every ~3.5 s,
  and PSX's own doesn't reach them meanwhile), instead of
  frankenweather's 15 s writes, so the CB moves smoothly in MSFS. The
  messages themselves only go to frankenrouters. Without them for 90 s,
  no delay.
  These clients (and the other frankenrouters, nobody else) also get
  frankenweather's `FRANKENWEATHER:CBS` messages: every CB with its
  position, tops, drift and anvil (see
  `docs/developers/frankenweather-cb-messages.md` in the repo).

- `stale_traffic_dead_reckon_seconds`: a temporary workaround for frozen
  vPilot traffic. It's opt-in: default `0` (off); `60` is a good value.
  The cause of the frozen positions is still being investigated.
  vPilot sometimes repeats an
  aircraft's last position in its updates, for 20 s or for minutes,
  while that aircraft's altitude keeps changing. PSX works out each
  traffic target's speed (`TfcVel`) from successive positions, so on
  TCAS the target stops, often climbs or descends in place, then jumps
  ahead. With a value above 0, the router fixes the traffic (`TfcPos`)
  from the clients in `stale_traffic_client_names` as it arrives. It
  dead-reckons a repeated position along the target's last track and
  ground speed, so the target keeps moving smoothly, and removes a
  target frozen for longer than this many seconds until it moves again
  or disappears. Each change gets a WARNING on the router console, once
  when it starts for an aircraft and once when it stops (moving again,
  removed, or gone from the traffic data). The traffic log keeps
  vPilot's original line (`DATA FROM`) and shows what was sent on
  (`DATA TO`). It only works where the traffic is used: on a master or
  standalone router, or on a slave router whose sim is the traffic
  master. It can also be switched on and off, and the time changed, on
  the router's Utils page ("Stale traffic filter"), until the router
  restarts. That page also shows the 7 traffic slots and what the fix
  does with each, refreshed every 5 s, and the recent changes. See
  `frankenrouter/stale_traffic.py`.
- `stale_traffic_client_names`: the clients the stale traffic fix
  applies to, matched on the id or the display name they send with
  `name=`. Default `["VPLG"]`, the PSX.NET.vPilot plugin.

- `client_reset_whitelist`: display names of the clients the `/utils`
  "Reset clients" page pre-selects. That page is a slave-router-only
  feature: it re-sends `load1`/`load2`/`load3` and a full state refresh
  to the selected locally-connected clients, as a self-service recovery
  option when a sim has ended up in a bad state (see
  `Frankenrouter.resettable_clients()`/`reset_client_welcomes()`).
  List your PSX main clients here. Many addons misbehave on an
  unsolicited situ-load-like sequence (e.g. PSX Sound plays a sound on
  `Qi191`, some `PSX.NET.Router` versions jump into the air on `loadX`
  -- see `router/docs/NOTES.md`), so they're best left unselected. Each
  entry matches any display name that starts with it, ignoring case,
  since many clients put a version number in their name: `"PSX FO"`
  matches `PSX FO 10.195`. Empty by default, so nothing is pre-selected;
  you can always tick clients by hand on the page. Replaces
  `client_reset_blacklist`, which is now ignored with a warning. These
  clients also get the automatic reset, see `client_auto_reset_delay`.

- `client_auto_reset_delay`: defaults to `15` (seconds). Only applies to
  a router of type `slave`. That long after a PSX main client's first
  welcome, the router resets it once, as the "Reset clients" button
  does. A PSX main client is one on `client_reset_whitelist`, or one the
  router recognises by its behaviour: it writes `MfEvent` within 1 s of
  its first welcome (logged as `... looks like a PSX main client`). On
  2026-11-03 every PSX main client did and no other client did; its name
  doesn't tell, since other clients use `clientName=` too. Detected
  clients are also pre-selected on the "Reset clients" page. A PSX main
  client that has just started reacts to its first welcome as if it had
  loaded its own start situ, which overwrites part of the welcome inside
  the client. On 2026-11-03 this left one client or another with DRIVE
  DISC lights on, a wrong standby horizon or IAS, no wind corridor or no
  SIGMETs. It writes some of these values for about 8 s after its
  welcome; others never show on the network. A reset after that fixed
  every case. `0` turns this off.

- `master_drop_check_switches`: defaults to `true`. Only applies to a
  router of type `master`. MSROUTER, an MCP bridge in a slave sim, shows
  "CHECK SWITCHES" in PSX's free caution message (`Qs419`) when the
  physical MCP switches don't match PSX's, and clears it once they do.
  The slave sim's own router delivers the message to that sim; the master
  router drops `Qs419=CHECK SWITCHES` from its clients, so it doesn't
  reach PSX or the other sims, which may have identical MCPs. Each drop
  is logged at `INFO`. The clear (`Qs419=`) and any other `Qs419` text are
  forwarded as usual. Set to `false` to forward CHECK SWITCHES too.
- `slave_drop_printer_push`: defaults to `true`. Only applies to a router
  of type `slave`. It drops PrinterPush (`Qh415`, the printer's PPR ADV
  button: `0` pressed, `-1` released) coming from the upstream, i.e. from
  the master and the other sims. frankenprint feeds the real paper on a
  press, so another sim's press would feed this sim's paper too. This
  sim's own presses still reach its frankenprint and the master. Set to
  `false` to let other sims' presses through.

- `cdu_menu_tracking`: defaults to `false`. Set to `true` to keep track
  of the menu prompts addons put on a CDU's MENU page (`cduL`, `cduC`,
  `cduR`, e.g. BACARS's `<ACARS` or PSX.NET.Orchestration's `GND SV>`)
  and of which client registered each one. PSX keeps a prompt until
  something removes it, so it outlives an addon that crashed or a slave
  sim that left the network, and two addons can register the same
  position: the CDU shows the last one, but pressing the key activates
  both. With tracking on, the router raises a critical error while two
  addons have registered the same position, naming both and their sims.
  It removes a prompt `cdu_menu_stale_timeout` seconds after the client
  that registered it disconnected, unless that addon (same name)
  registered it again in the meantime, and logs that at `WARNING`. If
  another connected addon had also registered that position, its prompt
  is shown again instead; the same happens when the addon whose prompt is
  shown removes it. After the router reconnects upstream, it registers its
  clients' prompts again, since they may have been removed while it was
  away.

  A router only knows the prompts registered through it since it
  started. Turn it on in the master router and in the slave routers. A
  router reports the setting in its ROUTERINFO; when a slave router that
  doesn't track CDU menus disconnects, the router above it leaves that
  sim's prompts alone (that slave wouldn't register them again when it
  comes back), and logs that at `INFO`.

- `cdu_menu_stale_timeout`: defaults to `15` (seconds). How long after a
  client disconnected its CDU menu prompts are removed, with
  `cdu_menu_tracking` on. `0` never removes them.

- `notify_filtered_non_q_keywords`: non-Q-code keywords (exact match,
  case-sensitive, e.g. `"addon"` not `"Addon"`) withheld from any client
  that has sent `notify=` (the Simstack-Switch-style "only send me these
  Q-code variables" request), in addition to the Q-code restriction
  `notify=` already applies on its own. A client that asked to be
  restricted to a couple of Q-code variables (typically low-powered
  hardware, e.g. a lighting board) has no use for the `addon=` stream
  either (`FRANKENWEATHER`/`GROUND.HANDLING`/FRDP traffic etc.), which
  can otherwise still be a substantial share of what it receives. Default:
  `notify_filtered_non_q_keywords = ["addon"]`. Only applies to a client's
  ongoing live traffic, not the initial welcome it gets before it has had
  a chance to send `notify=` in the first place.

Example:

```text
[filtering]
client_reset_whitelist = ["PSX Captain", "PSX FO"]
client_auto_reset_delay = 15
notify_filtered_non_q_keywords = ["addon", "cduC"]
```

<!---
https://github.com/markdownlint/markdownlint
https://github.com/markdownlint/markdownlint/blob/main/docs/RULES.md

Live preview:

retext router/docs/Configuration.md &
press Ctrl-e
--->
