# frankencargo and Flight Centre

Flight Centre's own Cargo is retired (Mats, 2026-11-29). psxhacks owns
the cargo code: frankencargo's engine, data, Trip format and tests, and
all testing. Flight Centre gets a new Cargo page built on a copy of
frankencargo's code. That page plans Trips, simulates them on the
simulated aircraft, and sends them to a sim's frankencargo. Only
frankencargo's own page makes a Trip active or controls a loading or
unloading.

This page is the contract between the two: the module Flight Centre
copies, the Trip format, and the upload protocol.

## The module

Flight Centre's deploy script copies the `frankencargo/` package from a
local psxhacks checkout: `../psxhacks` by default, changeable with a
deploy-script option. The whole package goes, so that its imports
(`from frankencargo.engine import ...`) work unchanged:

| Path | What Flight Centre uses it for |
|---|---|
| `frankencargo/engine/` | The planner and the loading simulation: `aircraft`, `balance`, `fit`, `sequence`, `model`, `loading`, `virtual`, `climate` |
| `frankencargo/data/b744f.json` | The 747-400F's data (`engine.aircraft.load()` finds it by itself) |
| `frankencargo/trip.py` | The Trip format: make, check and convert Trips |
| `frankencargo/web/` | The planner page's script, styles and templates, to reuse as Flight Centre likes |

`loader.py`, `psxlink.py`, `cluster.py`, `webui.py` and `standby.py` are
frankencargo's own process: they come along but Flight Centre doesn't
need them. The engine depends only on the Python standard library.

Flight Centre never edits the copy. A change goes to psxhacks (tell
psxhacks), is tested there, and arrives with the next deploy.

## The Trip format

A Trip is one JSON object: what frankencargo saves (its "Save the Trip
to a file") and what Flight Centre sends.

- **Make one:** `trip.new_trip(route, airline="", description="",
  ac=None, airline_name_="")`.
  - `route`: two or more ICAO codes, e.g. `"KBOS-EGLL-EDDF"` or a list.
  - `airline`: any 3-letter ICAO airline code.
  - `ac`: `{"tail", "dow_kg", "mzfw_kg", "mtow_kg"}`, taken from Airframes
    or typed in.
- **Check one:** `trip.from_file_data(data)`. It raises `trip.TripError`
  with the reason for anything frankencargo would refuse, and returns the
  data as frankencargo will keep it. Run it before sending.
- **Plan a leg:** use the engine as frankencargo's page does.
  - `sequence.check_plan(aircraft.for_plan(plan), plan)` checks a plan.
  - `model.clean_plan(...)` cleans it first.
  - The plan lives in `data["flights"][n]["plan"]`, its result in
    `["result"]`, its status in `["status"]` (`draft` or `finished`).
- **Through cargo:** a ULD for a later stop appears in the next leg's
  plan as aboard. frankencargo's `Trip` class (`trip.Trip(data)`) keeps
  that in step; use its methods rather than editing legs by hand.
- `trip.FORMAT` is the format's version. A Trip from a newer format is
  refused with the reason.

## Simulating a Trip in Flight Centre

The engine's loading simulation is the same as frankencargo's.

- **Start, run and answer:** `loading.start`, `loading.tick` and
  `loading.decide`.
- **The aircraft:** `virtual` for the simulated aircraft's weights, doors,
  fuel and flight.
- **What to copy:** `frankencargo/loader.py` shows how frankencargo
  drives them (`Loader.start`, `_tick_live`, `act`), including the
  5-minute timeout with a safe answer (`loader.safe_choice`).

A simulation in Flight Centre is Flight Centre's own; nothing of it
reaches a sim.

## Sending a Trip to a sim: the standby slot

Any Flight Centre user may send any Trip to any connected sim that has a
frankencargo, whether or not they own the sim. frankencargo keeps it in
its standby slot until its crew makes it the active Trip or discards it.
A newer upload replaces the one waiting.

frankencargo takes the Trip as plans to load (`standby.fresh`): legs that
are done (or loading) become finished plans again, and every leg's
loading, log (`events`, `next_event`) and changes are cleared, as is the
simulated aircraft (`virtual`). A Trip simulated to completion in Flight
Centre can therefore be sent as it is. Made active, it loads PSX when
frankencargo is connected to PSX (the simulated aircraft otherwise), like
a new Trip.

**1. Flight Centre to frankenpush** (portal message):
`{"type": "cargo_trip_upload", "upload_id": "<unique>", "trip": {...},
"by": "<user name>", "title": "<optional note>"}`.

**2. frankenpush to the PSX network:**
`addon=FRANKENCARGO:<frankenpush's uuid>:UPLOAD:<blob>`.

- The blob is `{"id": upload_id, "trip", "by", "title"}`, as
  `cluster.encode` makes it: `j` + JSON, or `z` + base64(zlib(JSON)).
- frankenrouters pass it to the sim's frankencargos. Every one keeps it;
  only the one that runs the cargo (active or standalone) answers.

**3. frankencargo to the PSX network:**
`addon=FRANKENCARGO:<its uuid>:UPLOADED:<blob {"id", "ok", "error", "name"}>`.
When `ok` is false, `error` gives the reason, e.g. "not a usable Trip: ...".

**4. frankenpush to Flight Centre** (portal message back):
`{"type": "cargo_trip_uploaded", "upload_id", "ok", "error", "name"}`.
Without an answer within 20 s, frankenpush sends `ok: false, error: "no
frankencargo answered"`.

## Which sims can take a Trip

frankenpush's telemetry has `frankencargo`, built from the frankencargo
HELLOs it hears (at least one a minute):

- **Heard within 3 minutes:** `{"name", "role", "version"}` of the one
  that runs the cargo.
- **Otherwise:** `null`.

Offer "send to this sim" only where it isn't `null`.

## What Flight Centre no longer does

frankenpush no longer takes Flight Centre's cargo commands (`cargo_state`,
`flightcentre_warning`) and no longer sends the cargo telemetry. The
`--allow-cargo-loading` option is gone. Only frankencargo writes PSX's
ZFW, CG and cargo doors.
