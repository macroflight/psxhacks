# frankencargo: Flight Centre's plan for Planned Flights and Trips

Flight Centre's plan for its Cargo's Planned Flights and Trips (from
`~/.claude/plans/drifting-spinning-journal.md`, 2026-11-28), kept for
reference when psxhacks took the cargo code over (2026-11-29).
frankencargo's Trips follow it; Flight Centre's new Cargo page will plan
Trips in the same format. Kept as it was written:

```text
# Cargo: Planned Flights and Trips (replacing per-sim plans and stored plans)

## Context
Mats wants Cargo organised around **Planned Flights** (not tied to a user or simulator) and **Trips**: a multi-stop
journey for one aircraft, made of flights. Today each master sim has one "current plan" (`cargo_plans`, keyed by
`sim_id`) and there are separate "stored plans" (`cargo_templates`). Multi-stop lives inside one plan's route.

Decisions already made (2026-11-28):
- Creating a Trip **auto-creates one Planned Flight per leg**.
- **Trips replace in-plan multi-stop**: a flight's route is always DEP-ARR.
- **Flight pages**: `/cargo` lists flights/trips; each flight has its own page (today's planning page + Simulator).
  `/cargo/<sim>` goes to that sim's active flight.
- **Convert old data**: stored plans become Planned Flights without a simulator; sims' current plans become flights
  with that simulator, keeping their loading/unloading state.
- Standalone flight, ULD set to "remain on aircraft": it **just stays aboard**. It isn't unloaded, it's shown on the
  finished flight, and the next flight starts empty.

## Data model (`db/schema.sql`, `db/database.py` migrations, `db/cargo.py`)
- `cargo_plans` **is** the Planned Flight. New columns: `airline` (ICAO), `callsign`, `trip_id`, `leg` (1..n),
  `completed_at`. `sim_id` 0 means no simulator yet (SQLite can't drop NOT NULL). Flight number stays in the plan JSON
  (`flight`). The status CHECK is unchanged; "completed" is `completed_at`, not a status.
- New `cargo_trips`: `id` (the trip number: AUTOINCREMENT, starts at 1), `airline`, `description`, `route` (3+ ICAO,
  loops allowed), `created_by`, `created_at`, `completed_at`.
- `AIRLINES` constant (`cargo/model.py`): GTI Atlas Air, MPH Martinair, CLX Cargolux, BAN CONAIR.
- One-off migration (idempotent, marked in a settings row):
  - each `cargo_templates` row -> a `cargo_plans` row with `sim_id` 0, draft (its name goes into `flight` if that's
    empty);
  - per sim, the newest non-aborted plan stays live as that sim's flight, older `done` rows get `completed_at`;
  - the templates table is kept unread.

## Flight pages and the simulator (`web/routes_cargo.py`, `web/app_factory.py`)
- Routes `/cargo/flight/{pid}` plus every sub-route the page posts to today (`/plan`, `/preset`, `/status`,
  `/loading`, `/aircraft`, `/printer`, `/lir/..`, `/loadsheet/..`, `/log/..`, `/unload/..`, `/monitor`, `/state`).
- **One resolver** `_ctx(request) -> (entry or None, cur)` replaces each handler's `_entry` + `_current` pair:
  - `/cargo/flight/{pid}`: the row, and its simulator's entry (push entry, or a `VirtualEntry` for a negative id);
  - `/cargo/{sim_id}/...` (kept for the Cargo API, psxhacks' stack tests and old links): that sim's active flight.
    Active means loading, or done and not completed, else the newest draft/finished flight with that sim. If there is
    none, a new flight for that sim is created, as today.
- **`unusable()`**: "Choose a simulator first" when there's none. Nothing but the Simulator and Flight data fields is
  enabled until one is chosen.
- **Status action `simulator` {sim_id}**:
  - draft/finished: free;
  - loading: refused, unless the current sim is disconnected (then the lock is gone);
  - done: allowed with the warning "make sure the new simulator has the expected ZFW (x kg)".
  - The loader's live row/watch gets the new `sim_id`. Supersede rules stay: one loading per sim.
- **Simulator dropdown** (payload `simulators`):
  - connected master sims plus the user's own simulated aircraft;
  - each shows its tail number and type from Airframes, with a warning when the tail isn't in Airframes (reuse
    `airframe_of`);
  - another user's simulated aircraft only appears when it's the flight's current one (read-only, as today).
- **Lock**: a flight loading on sim X shows "locked to X" while X is connected.

## Flight fields (page and `model.clean_plan`)
- No plan name.
- Airline (dropdown).
- "Flight number" (hint: the airline's internal number, suggested for the Simfest Portal).
- Callsign (defaults to airline ICAO + flight number until edited; stored when edited).
- SUPRNMRY with the hint "non-crew (FAA: authorized persons): repositioning pilots, mechanics, loadmasters, CONAIR
  staff, couriers, penguin handlers ...; relief crew not included".
- Route DEP-ARR (read-only for a Trip leg).
- Fuel as now.

## ULD destination
- Internally a flight's plan gets a **stop list** that the existing multi-stop machinery uses unchanged (`stop_rank`,
  `fit(rank=)`, `find_order`, `stop_summary`, `start_unload(leg=)`):
  - Trip leg k: [DEP, ARR, then the trip's later airports];
  - standalone: [DEP, ARR, "remain"].
- Loads carry `dest` as a **stop index**, not an ICAO, because loops visit an airport twice (ESSA-EHAM-KMIA-EHAM-ESSA).
  `model.stops`/`dest`/`stop_rank` are adapted to indices; `MAX_STOPS` goes up (e.g. 12).
- ULD row dropdown:
  - Trip: "Offload at ARR" (default), then each later trip airport (labelled with its leg when repeated);
  - standalone: "Offload" (default) / "Remain on aircraft".
- Unloading at ARR takes off only that stop's loads, plus blockers rehandled (existing leg=1 logic). Through cargo stays
  aboard.

## Completion and Trips (`web/cargo_loader.py`)
- When the arrival watch reaches `unloaded`, the flight gets `completed_at`.
- For a Trip leg, the next leg's flight receives the through cargo as loads marked `aboard` (reuse
  `next_leg_plan`/`keep_aboard`), merged with its own loads. The same simulator is suggested.
- When the last leg completes, the Trip gets `completed_at`.
- Standalone "remain" ULDs are listed as "remained aboard" on the flight and its unloading report; nothing carries over.
- Trip creation (`/cargo/trip/new`): airline, description, route -> trip number, plus flights for each leg (airline
  set, callsign/flight number empty).
- Trip page `/cargo/trip/{n}`: route, legs with status and links, copy.

## List page `/cargo`
- Planned Flights (not completed), Trips grouped with their legs, each with simulator, route, status.
- New flight, New trip.
- "Show completed flights" / trips toggle. **Copy** on a completed flight (properties and loads, no simulator, no
  loading -> edit -> save as new) and on a Trip (new trip number with copies of every leg).
- The simulated-aircraft and stored-plan sections go: stored plans are now flights.

## Elsewhere
- `web/cargo_control.py`: active flights (not per-sim current plans).
- `routes_api.py`: the sim alias routes keep working; OpenAPI text updated; `~/flightcentre-api.md` note.
- `templates/cargo_list.html`, `cargo.html`, `static/js/cargo.js`: `CFG.base` becomes the flight's URL; Simulator
  dropdown, airline/callsign fields, destination dropdown; the template-mode code goes.
- Manual (Planned Flights, Trips, Simulator, completed/copy; changelog), technical page if affected,
  `docs/claude/cargo.md`, CLAUDE.md Cargo paragraph.

## Build order (a commit per step, full suite each)
1. DB: trips, columns, migration, `db/cargo.py` functions (+ tests).
2. Resolver + flight routes + simulator choice/lock/warning + aliases (existing route tests keep passing).
3. Fields (airline, flight number, callsign, SUPRNMRY hint) + stop-index destinations + remain-on-aircraft.
4. Trips: create, page, leg completion, through cargo to the next leg, trip completion.
5. List page, completed toggle, copy flight/trip.
6. CONAIR Load Control, API docs, manual, docs.

## Verification
- `make test` (grep `^OK$`) per step, with new tests for:
  - migration (templates -> flights, current plans kept);
  - simulator rules (free, refused while loading, disconnected unlock, ZFW warning after done);
  - a loop trip ESSA-EHAM-KMIA-EHAM-ESSA with a ULD ESSA->second EHAM staying aboard through KMIA;
  - completion of flight and trip;
  - copy.
- Headless browser on the simulated aircraft: create a trip, plan leg 1, load, fly to destination, unload, and see
  leg 2 with the through cargo aboard; completed toggle and copy.
```
