# frankencargo changelog

## 0.4.0 (2026-12-10)

- **Load the next leg straight after unloading**: **Then load leg N** in
  the top bar while a leg unloads. If the next leg's plan is finished, the
  doors its loading uses stay open and its loading starts as soon as the
  unloading is complete; otherwise the doors close as usual.
- **The browser remembers which messages are printed** on PSX's printer
  and gives that choice to a new Trip, which used to print everything
  again.

- **Much less network traffic.** A frankencargo that hears no other
  frankencargo (the usual case: one per shared cockpit) sends only its
  "I'm here" message once a minute. It used to send the whole Trip every
  minute and the whole leg again every few seconds while the APU or the
  engines burnt fuel during a loading: about 2.2 MB in 100 minutes on
  MACRO (2026-12-05), more than any other client. With another
  frankencargo listening, the whole Trip goes out every 5 minutes instead
  of every minute, and the fuel on board alone is no longer sent as a
  change.
- **Fuelling is complete as soon as the planned fuel is aboard** (give or
  take 2 %, at least 500 kg), so a held loadsheet goes out at once; it
  used to wait for a minute without the fuel rising.

## 0.3.0 (2026-11-29)

- A preset on a leg with cargo already aboard keeps to its 35-second
  planning limit (it could take over a minute).
- **Questions pop up**: when the ground crew asks something that holds up
  the loading, or the cargo inspection finds something, a popup asks for
  an answer. With no answer in 5 minutes the loadmaster takes the safe
  one (never an abort; open findings go to the ground crew to fix).
- **The final loadsheet pops up for the captain** and stays until it's
  accepted; it's printed on PSX's printer only then.
- **A Trip from Flight Centre**: Flight Centre can send a Trip to a sim
  (through frankenpush). It waits on the Trip page until you make it the
  active Trip or discard it; Flight Centre can't start or control a
  loading.
- A leaner leg page: one top bar with the leg switcher (click the leg),
  Documents (LIR, loadsheet, unloading report), the speed list (with
  Pause) and Settings (printer, notifications, teams, crew, cargo
  problems); the status shows the latest loading message.
- **Download debug log** on the Help page holds the whole Trip, what PSX
  reports and frankencargo's own log, for bug reports.

## 0.2.0 (2026-11-29)

- **A new Trip loads PSX** when frankencargo is connected to it (the
  simulated aircraft otherwise, and with `--no-psx`).
- **Any airline**: a new Trip takes any 3-letter ICAO airline code, with
  its name if you like.
- **A paused loading says why on the whole page** (no power for the
  doors, the sim gone, ...), in red with what to do, and the status reads
  LOADING · PAUSED; before, only the monitor view said so.
- The loadsheet's take-off CG uses PSX's fuel tank by tank, so it matches
  PSX (it could be about 2 % MAC forward with the reserve tanks full).
- frankencargo says which PSX host and port it connects to, and warns
  while it can't (`--no-psx` silences it).
- In a shared cockpit a passive frankencargo waits up to 3 minutes for a
  planner button (a preset, Fill) instead of 15 s.
- Tested with a few thousand simulated Trips (random loads, hiccups and
  answers, fuelling, flights, stops with cargo staying aboard). The fixes
  from it, shared with Flight Centre's Cargo: no loading or unloading that
  waits for ever (questions during unloading can be answered, taking a
  ULD off finds an order that works, a jack or tiedown during loading
  when needed); no two ULDs crossing through different doors; a ULD
  found heavier than its position allows is asked about; leaving one
  behind is checked for the arrival too; planning keeps to about 15-35
  seconds; better rehandling offers on a Trip's later legs.

## 0.1.0 (2026-11-28)

- **New addon: frankencargo**, Flight Centre's 747-400F Cargo as a psxhacks
  addon. A Trip (one aircraft, one or more legs) is planned on a local web
  page and loaded on the simulated aircraft or on PSX, whose ZFW, CG,
  cargo doors and printer follow the loading directly (no frankenpush or
  Flight Centre). Trips are saved to and loaded from files. In a shared
  cockpit one frankencargo runs the cargo and the others follow it, and
  one takes over if it goes. See docs/frankencargo.md.
  Normally started on the slave sims; its name defaults to the sim's name
  from its frankenrouter, and with no PSX to connect to it still works on
  the simulated aircraft.
- The load list's order is its priority: when not everything fits, the
  loads at the end of the list are left out. **Fill with general cargo**
  fills the room left. Rehandling cargo aboard to make room is the crew's
  choice, with its time cost.
- Unloading picks a door order that keeps the CG safe, or orders a nose
  gear jack (CG forward) or tiedown (CG aft) and waits for it.
- A new Trip can always be started, even mid-loading (the loading is
  stopped), with a warning and a saved copy of the old Trip.
- The aircraft's empty weight, MZFW and MTOW can be changed on the Trip
  page; planned legs go back to planning.
