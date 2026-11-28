"""Cargo: a 747-400F load planner and loading simulation (flight simulation only).

Copied from Flight Centre (psccfc/cargo, psccfc commit 8d0a34b, 2026-11-28; kept in step since: docs/developers/frankencargo-sync.md) for frankencargo; the only
change is the package name in the imports. Pure Python: `aircraft` (the floor plan, doors, fuel tanks from
frankencargo/data/b744f.json), `balance` (weights, CG, envelope, tail tip), `model` (loads, plans, presets),
`fit` (positions for the loads), `sequence` (a load order that never tips the aircraft or leaves the limits,
and when fuelling may happen), `loading` (the real-time loading with its hiccups), `virtual` (the simulated
aircraft), `climate` (compartment temperatures).

Excluded from psxhacks' lint like psx.py (a copy kept close to Flight Centre's while both exist); its tests
in engine/tests run in make unittests.
"""
