# frankencargo

frankencargo plans and loads cargo on PSX's 747-400 Freighter. It is
Flight Centre's Cargo moved into psxhacks: the same load planner, loading
simulation, floor plan and paperwork, served on a local web page and
talking directly to PSX. Flight Centre and frankenpush aren't involved.

It plans a Trip (one aircraft, one or more legs), then loads each leg the
way a ground crew would: doors, loaders, ULDs rolling in one by one,
tie-down teams, the loadmaster's questions when something goes wrong
(a stuck pallet, a no-show, an extra pallet), the crew's cargo inspection,
fuelling and the final loadsheet. While it loads PSX, PSX's zero fuel
weight, CG and cargo doors follow every step. At the destination it
unloads by itself once the aircraft is parked.

**Status:** under development. Flight Centre's Cargo stays in place until
frankencargo is fully usable; until then the two are kept in step (see
[developers/frankencargo-sync.md](developers/frankencargo-sync.md)).

## Running it

```text
python frankencargo.py --psx-host 127.0.0.1 --psx-port 10747
```

and open <http://localhost:9758/>. Options:

| Option | Meaning |
|---|---|
| `--psx-host`, `--psx-port` | PSX or the sim's frankenrouter (default 127.0.0.1:10747). `--psx-port-override` as for the other addons. |
| `--no-psx` | No PSX connection: plan, and load the simulated aircraft only. |
| `--standalone` | This frankencargo always runs the cargo: no election (see *Shared cockpit*). |
| `--web-host`, `--web-port` | Where the web page listens (default 127.0.0.1:9758). `0.0.0.0` makes it reachable from other computers, e.g. an iPad: **there is no login**, anyone who reaches the port can change the Trip. |
| `--trip FILE` | The working copy of the Trip (default `~/.cache/frankencargo/trip.json`), kept up to date while frankencargo runs: a restart carries on where it was, a loading under way included. Beside it: `<file>.uuid` (this frankencargo's id) and `<file>.lock`. Two frankencargos can't share a Trip file: the second refuses to start, so two on one computer each need their own `--trip`. |
| `--name NAME` | This frankencargo's name, shown in the log, the changes and to the other instances. By default its sim's name, which its frankenrouter tells it (frankencargo is meant to run on each sim, connected to that sim's router); `CREW` until then, and without a frankenrouter. |
| `--log-dir`, `--debug` | Log files (`~/.cache/frankencargo/logs`, the last 10 kept) and debug logging. |

frankencargo needs `jinja2` for its web pages (in `requirements.txt` as
optional: a sim that doesn't run frankencargo doesn't need it).

## The Trip

A Trip is a route of two or more airports, a leg between each, flown by
one aircraft for one airline (chosen when the Trip is made: any airline's
3-letter ICAO code, with its name if you like). Each leg has
its own flight number and callsign (by default the airline's code plus the
flight number, e.g. MPH126). The **Trip page** (`/trip`) lists the legs with their flight number, callsign, status
and payload, saves the whole Trip to a file, loads one from a file, and
starts a new Trip. Only one Trip is loaded at a time; starting a new one or
loading one from a file replaces it. "Save the Trip to a file" names the
file after the route, how far the Trip got and the time (e.g.
`frankencargo-EHAM-VHHH-PANC-leg2-cargo-aboard-20261128T1612Z.json`), and
frankencargo keeps a copy of an unfinished Trip under that name in `saved/`
(beside the working copy) before replacing it. While a leg is loading or has
cargo aboard, the page warns and "Start anyway" (or "Load anyway") has to be
ticked: the loading stops, the cargo aboard is forgotten (the simulated
aircraft starts empty; PSX's weights stay as they are, the crew's). A Trip
loaded from a file with a loading under way comes back with that leg's plan
finished but not loaded.

The **aircraft** is part of the Trip: tail number, empty weight, maximum
zero fuel weight and maximum take-off weight, changed on the Trip page or
on any leg's page (Aircraft) while nothing is loading or aboard. Every plan
of the Trip is checked again with the new figures, and a changed weight
takes every planned leg not yet loaded back to draft (its log says so): the
crew checks its cargo can still be carried and finishes the plan again. There is no landing weight check: the
flight planner sees to that.

Each **leg's page** (`/leg/1`, `/leg/2` ...) is Flight Centre's Cargo page:
the floor plan with the CG, the flight data (flight number, callsign,
supernumeraries, fuel remaining and planned), the loads with presets and
CONAIR specials, the load order and CG chart, the loading panel, the LIR,
the loadsheet and the unloading report. frankencargo's own manual
(`/manual`, the yellow Help button at the top of every page) and the technical data page (`/technical`)
describe them.

**Cargo for a later airport** (a ULD whose "off at" is a later stop of the
Trip) goes into the next leg's plan by itself while planning: aboard, where
this leg puts it. A preset on the next leg goes around it, leaving out what
no longer fits, and may move it when that keeps more of the preset (it then
comes off at the stop and goes back on). After unloading at the stop, the
next leg gets the cargo as it really is aboard.

**Loading straight after unloading**: while a leg unloads, **Then load
leg N** in the top bar has the next leg loaded as soon as the unloading
is complete. If the next leg's plan is finished, the cargo doors its
loading uses stay open at the end of the unloading, loaders in place, and
its loading starts by itself, with the unloading's speed, tie-down teams,
team and cargo problems. The page moves on to the next leg. If its plan
isn't finished by then, or no longer checks out with the cargo still
aboard, the doors close as usual and the log says why.

## The simulated aircraft and PSX

A leg's **Aircraft** choice decides what is loaded: the **simulated
747-400F** (no PSX needed: ground power, APU, doors, a fuel truck, a
printer, a simulated flight, a ZFW set like BACARS) or **PSX**. It can be
changed while nothing is loading or aboard. A new Trip loads PSX when
frankencargo is connected to it (the simulated aircraft otherwise, and
with `--no-psx`). With PSX the page warns when
PSX's tail number isn't the Trip's aircraft, and loading needs PSX set to
the Freighter (or Freighter ER).

Loading PSX, frankencargo reads PSX's ZFW, CG, fuel per tank, cargo doors,
ground power (EXT PWR or APU GEN **AVAIL**: the cargo handling bus), weight
unit, parking brake, fuel control switches and beacon, and writes:

- **ZFW and CG** (`TrueZfw`, `TrueCg`) whenever the weights aboard change.
  PSX's `TrueCg` is the CG *with* the fuel aboard, so frankencargo writes
  the zero fuel CG plus PSX's shift for the fuel PSX has. A change of the
  CG alone is written at most once a minute. While loading, PSX's ZFW is
  put back within 5 seconds if something else changes it (a situation
  reload, BACARS). Once loading is done PSX's weights are the crew's.
- **The cargo doors** and **entry door 1L** (`DoorOpenBits`, with the door
  preset set to OFF so PSX keeps them): opened and closed as the ground
  crew works; L1 opens when loading starts and closes when the captain
  accepts the loadsheet. Cargo doors need the cargo handling bus powered;
  without it loading pauses ("NO POWER FOR THE DOORS").
- **PSX's printer** (`PrinterText`): loading started, complete, paused or
  aborted, the loadmaster's questions, last-minute changes, the cargo
  inspection, customs holds and damage, the loadsheet (once the captain
  has accepted it) and the tail tip.
  Each kind can be switched off on the leg page (Aircraft printer, in
  Settings). The browser remembers the choice and gives it to a new Trip;
  the Trip's choice, kept by the active frankencargo, is what's printed.
- **The tail tip**: if the loading would sit the aircraft on its tail,
  the page shows GAME OVER and frankencargo lifts PSX's nose to about 12
  degrees for a few seconds (PSX never tips by itself). There is no EICAS
  warning.

The loadsheet waits until the cargo inspection and the fuelling are done:
fuelling counts as done as soon as the planned fuel is aboard (give or
take 2 %, at least 500 kg), or once PSX's fuel has stopped rising for a
minute short of it. Once issued, a popup on the leg page
asks the captain to accept it; it stays until someone does (no timeout),
and only then is the loadsheet printed.

## Shared cockpit

In a shared cockpit every sim may run a frankencargo (default mode, no
`--standalone`), each with the sim's frankenrouter as its PSX connection.
One of them, the **active** one, runs the cargo: it loads and unloads, and
writes to PSX. The others are **passive**: their pages show the same Trip
and their buttons work, but what they do is carried out by the active one.

The start scripts (`start_scripts/`) start frankencargo on slave sims
only (`startsim_slave.ps1`), never on the master sim or a sim without a
router.

- **Election.** A frankencargo starts as "unknown": every one of its pages
  says that an election is in progress (done within a minute), and its log
  says so too, then how the election ended. Hearing an active one,
  it becomes passive. If no active one has been heard for a minute, the one
  with the lowest id among those heard becomes active. If two are active,
  the one with the higher id gives way. If a frankencargo hears another
  one using its own id (a copied cache folder), it logs an error and takes a
  new id.
- **The Trip on every sim.** While it hears another frankencargo, the
  active one sends it the whole Trip at once, then what changed as it
  happens (at most once a second), and the whole Trip again every 5
  minutes. The fuel on board alone isn't sent as a change. A frankencargo
  that hears no other one sends only its "I'm here" message once a minute
  (about 200 bytes), which is all frankenpush needs. Each
  frankencargo keeps the Trip and saves it to its own working file. The
  floor plan's pallets move smoothly on every page: a passive moves the
  loading's clock on by itself between updates.
- **Taking over.** When the active one goes (its sim or frankencargo
  stops), another becomes active a minute later and carries on from its
  copy of the Trip, a loading under way included. If a newly active one
  holds an older Trip than a passive one (say, a fresh install was
  elected), the passive one hands its Trip over and the active one carries
  on from that.
- A `--standalone` frankencargo always runs the cargo. It warns if it
  hears another frankencargo running the cargo on the same network: only
  one may load an aircraft.

The messages are `addon=FRANKENCARGO:<id>:<kind>:<payload>` (HELLO, STATE,
DELTA, ACTION, RESULT; `frankencargo/cluster.py` describes them).
frankenrouter passes them only to the other routers, to frankencargo and to
frankenpush.

## A Trip from Flight Centre (the standby slot)

Flight Centre's Cargo page can send a Trip to a sim's frankencargo: it
lands in the **standby slot**, beside the Trip in use, and the Trip page
shows it ("Waiting: a Trip from Flight Centre", who sent it and when).
**Make it the active Trip** replaces the current Trip, as a new Trip does
(a warning while a leg is loading or has cargo aboard, and a copy of the
old one in saved/); **Discard it** empties the slot. A newer upload
replaces the one waiting. It arrives as plans to load: legs simulated in
Flight Centre are back to finished plans, with nothing loaded or logged,
and made active it loads PSX when frankencargo is connected to it.
Flight Centre can't make it active or control
the loading: only frankencargo's own page does.

The way there: Flight Centre sends the Trip to frankenpush (its portal
connection), frankenpush passes it on the PSX network as an
`addon=FRANKENCARGO` UPLOAD message, every frankencargo keeps it (in
`<trip file>.standby.json`), and the one that runs the cargo answers
whether it was taken (an unusable Trip is refused with the reason).
The protocol is in
[developers/frankencargo-flightcentre.md](developers/frankencargo-flightcentre.md).

## Flight Centre's Cargo is retired

Since 2026-11-29 frankencargo is the only thing that loads PSX: Flight
Centre's own Cargo is gone, and frankenpush no longer writes PSX's
weights, CG or doors for it. psxhacks owns the cargo code (the engine,
the 747-400F data, the Trip format) and its tests; Flight Centre's new
Cargo page uses a copy of it to plan and simulate Trips and to send them
to a sim's standby slot (above).

## Differences from Flight Centre's old Cargo

- One Trip per frankencargo, in a file, instead of Flight Centre's
  database; no Planned Flights list, no CONAIR Load Control across sims,
  no Cargo API.
- The aircraft's weights are the Trip's, not Flight Centre's Airframes.
- No login: whoever reaches the page is the crew (`--name` names them).
- No red EICAS warning for a tail tip.
