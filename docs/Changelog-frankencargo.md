# frankencargo changelog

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
- Tested with a few thousand simulated Trips (random loads, hiccups and
  answers, fuelling, flights, stops with cargo staying aboard). The fixes
  from it, shared with Flight Centre's Cargo: no loading or unloading that
  waits for ever (questions during unloading can be answered, taking a
  ULD off finds an order that works, a jack or tiedown during loading
  when needed); no two ULDs crossing through different doors; a ULD
  found heavier than its position allows is asked about; leaving one
  behind is checked for the arrival too; planning keeps to about 15-35
  seconds; better rehandling offers on a Trip's later legs.
