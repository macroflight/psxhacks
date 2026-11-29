# frankencargo and Flight Centre: who owns the cargo code

frankencargo started as a copy of Flight Centre's Cargo (the psccfc
repository) and was kept in step with it until 2026-11-29 (the last
engine change taken over: psccfc 47e2efa).

Since 2026-11-29 the direction is reversed (Mats): Flight Centre's own
Cargo is retired and **psxhacks owns the cargo code**:

| What | Where |
|---|---|
| The engine | `frankencargo/engine/` |
| The 747-400F data | `frankencargo/data/b744f.json` |
| The Trip format | `frankencargo/trip.py` |
| The engine's tests | `frankencargo/engine/tests/` (run by `make`) |
| Design notes | [frankencargo-engine-notes.md](frankencargo-engine-notes.md), [frankencargo-trips-plan.md](frankencargo-trips-plan.md) |

psxhacks does all the testing, including the fuzz campaign in
`~/frankencargo-campaign` (re-run it when the engine changes).

Flight Centre's new Cargo page uses a copy of the `frankencargo/`
package, made by its deploy script from a local psxhacks checkout. It
never edits that copy: changes are made here and reach Flight Centre
with its next deploy. The contract (module, Trip format, standby
protocol) is in
[frankencargo-flightcentre.md](frankencargo-flightcentre.md).
