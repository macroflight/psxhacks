"""The 747-400F's floor plan from frankencargo/data/b744f.json, as cells.

Main deck: rows A1 ... T, each with two lanes L and R (a single centreline position -- A1, A2, B1, T -- covers both
cells of its row). Lower deck: per hold, rows of one lane "C" (a pallet across the hold), the AKE row with L and R.
Bulk: one cell. A cell is (deck, row index, lane); deck is "main", "FWD", "AFT" or "BULK"."""
import json
import os

DATA = os.path.join(os.path.dirname(os.path.dirname(__file__)), "data", "b744f.json")


class Position:
    __slots__ = ("name", "deck", "row", "cells", "arm", "max_kg", "width", "height", "kind")

    def __init__(self, name, deck, row, cells, arm, max_kg, width, height, kind="pallet"):
        self.name, self.deck, self.row, self.cells = name, deck, row, cells
        self.arm, self.max_kg, self.width, self.height, self.kind = arm, max_kg, width, height, kind


class Aircraft:
    def __init__(self, data):
        self.data = data
        self.name = data["name"]
        self.dow_kg, self.dow_arm = data["dow_kg"], data["dow_arm"]
        self.mzfw, self.mtow, self.mtw = data["mzfw_kg"], data["mtow_kg"], data["mtw_kg"]
        self.mac, self.lemac = data["mac_in"], data["lemac_in"]
        self.nose_arm, self.main_arm = data["nose_gear_arm"], data["main_gear_arm"]
        self.min_nose_share, self.tiedown_max = data["min_nose_gear_share"], data["tiedown_max_kg"]
        self.envelope = data["envelope"]
        self.fwd_ground_pct = data.get("fwd_ground_pct", 8.0)
        self.max_nose_kg = data.get("max_nose_gear_kg", 36350)
        self.ulds = data["ulds"]
        self.positions = {}                     # name -> Position
        self.decks = {}                         # deck -> {"rows": [...], "door_row": i, ...}
        m = data["main"]
        rows = []
        for i, r in enumerate(m["rows"]):
            row = {"name": r["row"], "arm": r["arm"], "height": r["height"], "single": "single" in r}
            if row["single"]:
                s = r["single"]
                p = Position(s["pos"], "main", i, ((("main", i, "L")), ("main", i, "R")), r["arm"], s["max"],
                             s["width"], r["height"])
                self.positions[p.name] = p
                row["positions"] = {"C": p.name}
            else:
                row["positions"] = {}
                for lane in "LR":
                    p = Position(r["row"] + lane, "main", i, (("main", i, lane),), r["arm"], r["max"], m["lane_width"],
                                 r["height"])
                    self.positions[p.name] = p
                    row["positions"][lane] = p.name
            rows.append(row)
        names = [r["name"] for r in rows]
        self.decks["main"] = {"rows": rows, "row_len": m["row_len"], "door_row": names.index(m["side_door"]["row"]),
                              "door_lane": m["side_door"]["lane"], "lane_width": m["lane_width"],
                              "centre_width": m["centre_width"]}
        self.side_door, self.nose_door = m["side_door"], m["nose_door"]
        lo = data["lower"]
        self.lower = lo
        for h in lo["holds"]:
            rows = []
            for i, r in enumerate(h["rows"]):
                row = {"name": r["row"], "arm": r["arm"], "height": lo["height"], "positions": {}}
                if "ake" in r:
                    row["ake"] = True
                    for lane, a in zip("LR", r["ake"]):
                        p = Position(a["pos"], h["hold"], i, ((h["hold"], i, lane),), r["arm"], a["max"], 61,
                                     lo["height"], kind="ake")
                        self.positions[p.name] = p
                        row["positions"][lane] = p.name
                else:
                    p = Position(r["row"], h["hold"], i, ((h["hold"], i, "C"),), r["arm"], r["max"], lo["lane_width"],
                                 lo["height"])
                    self.positions[p.name] = p
                    row["positions"]["C"] = p.name
                rows.append(row)
            self.decks[h["hold"]] = {"rows": rows, "row_len": lo["row_len"],
                                     "door_row": [r["name"] for r in rows].index(h["door_row"])}
        b = data["bulk"]
        p = Position(b["pos"], "BULK", 0, (("BULK", 0, "C"),), b["arm"], b["max"], b["door"]["width"],
                     b["door"]["height"], kind="bulk")
        self.positions[p.name] = p
        self.decks["BULK"] = {"rows": [{"name": b["pos"], "arm": b["arm"], "positions": {"C": p.name}}],
                              "row_len": 0, "door_row": 0}
        self.bulk = b
        self.tanks = data["fuel"]["tanks"]
        self.fuel_order = data["fuel"]["order"]
        self.fuel_arms = {t["tank"]: t["arm"] for t in self.tanks}
        self.fuel_arms.update(data["fuel"].get("extra_arms", {}))
        sh = data["fuel"].get("psx_shift") or {}
        self.fuel_shift = {g: (tanks, sh[g]) for g, tanks in (sh.get("groups") or {}).items() if g in sh}
        self.cell_pos = {c: p.name for p in self.positions.values() for c in p.cells}

    def layout(self):
        """The floor plan for drawing it (JSON): decks with their rows and positions, doors, limits."""
        decks = {}
        for name, d in self.decks.items():
            decks[name] = {"door_row": d["door_row"], "rows": [
                {"name": r["name"], "arm": r["arm"], "height": r.get("height"), "single": r.get("single", False),
                 "ake": r.get("ake", False), "positions": r["positions"]} for r in d["rows"]]}
        return {"name": self.name, "decks": decks,
                "positions": {p.name: {"deck": p.deck, "row": p.row, "max_kg": p.max_kg, "arm": p.arm,
                                       "kind": p.kind, "height": p.height}
                              for p in self.positions.values()},
                "side_door": self.side_door, "nose_door": self.nose_door, "lower_door": self.lower["door"],
                "bulk_door": self.bulk["door"], "ulds": self.ulds, "dow_kg": self.dow_kg, "mzfw_kg": self.mzfw, "mtow_kg": self.mtow,
                "max_payload_kg": self.mzfw - self.dow_kg, "envelope": self.envelope,
                "lemac": self.lemac, "mac": self.mac}

    def pct_mac(self, arm):
        return (arm - self.lemac) / self.mac * 100.0

    def arm_of_pct(self, pct):
        return self.lemac + pct * self.mac / 100.0


_CACHE = {}
SUPRNMRY_KG = 100                   # (Mats) a supernumerary (SUPRNMRY) with bags: a reasonable estimate
SUPRNMRY_ARM = 450                  # the upper deck seats behind the flight deck, above the forward main deck
DOW_RANGE = (150000, 185000)        # a plan's own empty weight (PSX doesn't tell; Mats): what's accepted
MZFW_RANGE = (240000, 300000)       # ... and its own maximum zero fuel / take-off weights (other certified options)
MTOW_RANGE = (330000, 420000)


LB_PER_KG = 2.20462


def unit_of(plan, state=None):
    """(Mats) the weight unit a plan is shown in: its own setting, else PSX's (frankenpush's weight_unit), else kg."""
    u = (plan or {}).get("units")
    if u in ("kg", "lb"):
        return u
    u = getattr(state, "weight_unit", None) if state is not None else None
    return u if u in ("kg", "lb") else "kg"


def in_unit(kg, unit):
    """A weight (kg) in the unit shown, rounded."""
    return int(round(kg * LB_PER_KG)) if unit == "lb" else int(round(kg))


def load(path=DATA):
    if path not in _CACHE:
        with open(path) as f:
            _CACHE[path] = Aircraft(json.load(f))
    return _CACHE[path]


def for_plan(plan):
    """The aircraft for this plan: its own empty weight ("dow_kg", PSX doesn't tell -- Mats; at the standard empty CG)
    and its supernumeraries ("suprnmry", SUPRNMRY_KG each at SUPRNMRY_ARM) in the basic weight, so every check, the
    ZFW and PSX's weights include them."""
    import copy
    base = load()
    dow = (plan or {}).get("dow_kg") or base.dow_kg
    n = int((plan or {}).get("suprnmry") or 0)
    mzfw = (plan or {}).get("mzfw_kg") or base.mzfw
    mtow = (plan or {}).get("mtow_kg") or base.mtow
    key = ("plan", dow, n, mzfw, mtow)
    if key not in _CACHE:
        if dow == base.dow_kg and n == 0 and mzfw == base.mzfw and mtow == base.mtow:
            a = base
        else:
            a = copy.copy(base)
            w = dow + n * SUPRNMRY_KG
            a.dow_arm = (dow * base.dow_arm + n * SUPRNMRY_KG * SUPRNMRY_ARM) / w
            a.dow_kg = w
            a.mzfw, a.mtow = mzfw, mtow             # (Mats: a plan's own maximum weights)
        _CACHE[key] = a
    a = _CACHE[key]
    return a
