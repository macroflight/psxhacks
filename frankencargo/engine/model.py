"""Loads and plans as plain dicts (JSON in the database), and the presets.

A load: {"id", "desc", "uld" (PMC/PAG/PGA/AKE/BULK/OUT), "kg", "l", "w", "h" (inches; filled from the ULD type where
it has them), "code" (GEN/RMD/MACH/TEXT/...), "dg" (e.g. "UN3166 CL9", optional), "pin" (positions, e.g. "KR+LR",
optional), "dest" (multi-stop: the stop it comes off at, when not the last)}. A plan: {"loads": [...],
"fuel_remaining", "fuel_planned", "tiedown", "flight", "route" ("ESSA-PANC-RJAA": the origin, then each stop)}."""
import math
import random

MAX_LOADS = 60
CODES = ("GEN", "RMD", "MACH", "TEXT", "PER", "PES", "AVI", "VAL", "HEA", "DG", "MAIL", "COL")
# last on, first off (Mats): by a door, loaded after everything else -- perishables (PES: fish/seafood), mail, live
# animals, valuables
LATE_CODES = ("PER", "PES", "MAIL", "AVI", "VAL")

# (Mats) CONAIR's own special cargo: added one by one on a plan's page, or the "conair" preset
CONAIR_SPECIALS = {
    "fish": ("Frozen fish", {"uld": "PMC", "kg": 3800, "h": 96, "code": "PES", "dg": "UN1845 CL9",
                             "desc": "Frozen fish, CONAIR Fisheries (packed in dry ice)"}),
    "sarcophagus": ("Golden stone sarcophagus (VERY heavy)",
                    {"uld": "OUT", "kg": 16000, "l": 238, "w": 96, "h": 60, "code": "HEA",
                     "desc": "Golden stone sarcophagus, CONAIR -- 16 ft long, VERY HEAVY, on a 20 ft pallet"}),
}


def special(key, load_id):
    """A CONAIR special load (CONAIR_SPECIALS) with this id."""
    return dict(CONAIR_SPECIALS[key][1], id=load_id)


def late(ld):
    return ld.get("code") in LATE_CODES


MAX_STOPS = 5                       # the origin and up to four stops


def stops(route):
    """The airports of a route, origin first ("ESSA-PANC-RJAA" -> ["ESSA", "PANC", "RJAA"]); [] if it isn't one."""
    parts = [x.strip() for x in str(route or "").upper().replace(" ", "").split("-")]
    if len(parts) < 2 or not all(3 <= len(x) <= 4 and x.isalnum() for x in parts):
        return []
    return parts[:MAX_STOPS]


REMAIN = "REMAIN"                   # (a standalone Planned Flight's last "stop": cargo that stays on the aircraft)
MAX_FLIGHT_STOPS = 16               # (a Trip leg's stops: its own and the trip's later airports)
AIRLINES = {"GTI": "Atlas Air", "MPH": "Martinair", "CLX": "Cargolux", "BAN": "CONAIR"}     # (Mats, 2026-11-28)


def carry_through(prev_plan, prev_result, prev_leg, next_loads):
    """(Trips, planning) the next leg's loads with this leg's ULDs for later airports in them: each as cargo already
    aboard where this leg puts it ("aboard", "pin" = that position) -- or, if the next leg moved it (a preset: "through"
    without "aboard"), where it was moved to (it comes off at the stop and is loaded again) --, "dest" counted on (one
    stop less), "through" = {"leg": this leg, "pos": its position here}. The next leg's own loads follow (a clashing id
    renamed); earlier through/aboard ones are replaced. Returns (loads, through ids)."""
    rank = stop_rank(prev_plan)
    placed = (prev_result or {}).get("placed") or {}
    old = {ld["id"]: ld for ld in next_loads}
    through, ids = [], set()
    for ld in prev_plan["loads"]:
        k = rank.get(ld["id"], 1)
        if k < 2:
            continue
        pos = "+".join(placed[ld["id"]]["positions"]) if ld["id"] in placed else None
        x = {key: v for key, v in ld.items() if key not in ("pin", "aboard", "dest", "through")}
        if k - 1 >= 2:
            x["dest"] = k - 1
        prev = old.get(ld["id"])
        if prev is not None and prev.get("through") and not prev.get("aboard"):
            if prev.get("pin"):
                x["pin"] = prev["pin"]                  # (moved there on the next leg: reloaded)
        elif pos:
            x["pin"], x["aboard"] = pos, True            # (stays where it is)
        x["through"] = {"leg": prev_leg, "pos": pos}
        through.append(x)
        ids.add(ld["id"])
    rest = []
    for ld in next_loads:
        if ld.get("through") or ld.get("aboard"):
            continue
        ld = dict(ld)
        n = 2
        while ld.get("id") in ids or any(y.get("id") == ld.get("id") for y in rest):
            ld["id"] = "%s-%d" % (str(ld["id"])[:9], n)
            n += 1
        rest.append(ld)
    return through + rest, ids


def trip_route(route):
    """(Trips) a Trip's airports: three or more ICAO codes, an airport not twice in a row (a loop -- back to the start
    or via one airport twice -- is fine); raises LoadError otherwise."""
    parts = [x.strip() for x in str(route or "").upper().replace(" ", "").split("-") if x.strip()]
    if len(parts) < 3:
        raise LoadError("route: three or more airports (ESSA-EHAM-KMIA); one flight is a Planned Flight")
    if len(parts) > MAX_FLIGHT_STOPS:
        raise LoadError("route: at most %d airports" % MAX_FLIGHT_STOPS)
    if not all(3 <= len(x) <= 4 and x.isalnum() for x in parts):
        raise LoadError("route: ICAO codes separated by '-'")
    if any(a == b for a, b in zip(parts, parts[1:])):
        raise LoadError("route: the same airport twice in a row")
    return parts


def plan_stops(plan):
    """The stops the cargo machinery works with: a Planned Flight's own list (plan["stops"] -- [DEP, ARR, the trip's
    later airports] or [DEP, ARR, REMAIN]: loads' "dest" is an index into it, ARR the default) -- else an old multi-stop
    plan's route."""
    return list(plan.get("stops") or []) or stops(plan.get("route"))


def stop_label(plan, k):
    """A stop by its index, readable: "REMAINS ON THE AIRCRAFT"; an airport visited twice gets its leg ("EHAM (LEG 4)")."""
    st = plan_stops(plan)
    if not 0 <= k < len(st):
        return ""
    if st[k] == REMAIN:
        return "REMAINS ON THE AIRCRAFT"
    leg = (plan.get("leg_no") or 1) + k - 1            # (the Trip leg that ends there)
    return st[k] + (" (LEG %d)" % leg if st.count(st[k]) > 1 and k > 1 else "")


def dest(plan, ld):
    """The stop a load comes off at (multi-stop), else the destination; None without a route."""
    if plan.get("stops"):
        st = plan["stops"]
        k = ld.get("dest") if isinstance(ld.get("dest"), int) else 1
        return st[k] if 0 < k < len(st) else None
    st = stops(plan.get("route"))
    return ld.get("dest") or (st[-1] if st else None)


def stop_rank(plan):
    """{load id: the leg it comes off after, 1 = the first stop}; every load the last stop's without stops. A Planned
    Flight's: its "dest" index, 1 (ARR) by default."""
    if plan.get("stops"):
        n = len(plan["stops"])
        return {ld["id"]: (ld["dest"] if isinstance(ld.get("dest"), int) and 1 <= ld["dest"] < n else 1)
                for ld in plan["loads"]}
    st = stops(plan.get("route"))
    last = max(1, len(st) - 1)
    return {ld["id"]: (st.index(ld["dest"]) if ld.get("dest") in st[1:] else last) for ld in plan["loads"]}


class LoadError(ValueError):
    pass


def _num(v, lo, hi, what):
    if v is None or (isinstance(v, str) and not v.strip()):
        raise LoadError("%s: missing -- fill it in" % what)
    try:
        x = float(v)
    except (TypeError, ValueError):
        raise LoadError("%s: not a number" % what)
    if not math.isfinite(x) or x < lo or x > hi:
        raise LoadError("%s: must be %g-%g" % (what, lo, hi))
    return x


def clean_load(ac, d, i=0):
    """A load from a request/preset, checked; dimensions from its ULD type where that fixes them."""
    if not isinstance(d, dict):
        raise LoadError("load %d: not an object" % (i + 1))
    uld = str(d.get("uld") or "PMC").upper()
    if uld not in ac.ulds:
        raise LoadError("load %d: unknown ULD %s" % (i + 1, uld))
    t = ac.ulds[uld]
    out = {"id": str(d.get("id") or "L%d" % (i + 1))[:12], "uld": uld,
           "desc": str(d.get("desc") or t["desc"]).strip()[:60],
           "kg": round(_num(d.get("kg"), 1, 40000, "load %d weight" % (i + 1)))}
    if uld == "BULK":
        out.update(l=0, w=0, h=0)
    else:
        for k, top in (("l", 2400), ("w", 240), ("h", 130)):
            if k in t:
                out[k] = t[k]
            else:
                out[k] = round(_num(d.get(k), 10, top, "load %d (%s, %s) %s" % (
                    i + 1, out["id"], uld, {"l": "length", "w": "width", "h": "height"}[k])))
        if uld != "AKE":
            out["h"] = round(_num(d.get("h") or 64, 10, 130, "load %d height" % (i + 1)))
    code = str(d.get("code") or "GEN").upper()
    out["code"] = code if code in CODES else "GEN"
    dg = str(d.get("dg") or "").strip().upper()[:24]
    if dg:
        out["dg"] = dg
    if d.get("aboard"):
        out["aboard"] = True                # (multi-stop: through cargo from the last leg, already in place)
    th = d.get("through")
    if isinstance(th, dict) and isinstance(th.get("leg"), int):
        # (Trips) cargo from an earlier leg going on: that leg's number and where it is there ("pos", None: unplaced)
        out["through"] = {"leg": th["leg"], "pos": str(th["pos"])[:40] if th.get("pos") else None}
    pin = str(d.get("pin") or "").strip().upper()
    if pin:
        names = pin.replace(" ", "").split("+")
        if any(n not in ac.positions for n in names):
            raise LoadError("load %d: unknown position %s" % (i + 1, pin))
        out["pin"] = "+".join(names)
    return out


def clean_plan(ac, d):
    if not isinstance(d, dict):
        raise LoadError("plan: not an object")
    loads = d.get("loads") or []
    if not isinstance(loads, list) or len(loads) > MAX_LOADS:
        raise LoadError("plan: at most %d loads" % MAX_LOADS)
    out = [clean_load(ac, x, i) for i, x in enumerate(loads)]
    ids = [x["id"] for x in out]
    if len(set(ids)) != len(ids):
        raise LoadError("plan: two loads with the same id")
    route = str(d.get("route") or "").strip().upper()[:40]
    st = stops(route)
    extra = {}
    fstops = d.get("stops")
    if isinstance(fstops, list) and 2 <= len(fstops) <= MAX_FLIGHT_STOPS and all(
            isinstance(x, str) and (x == REMAIN or (3 <= len(x) <= 4 and x.isalnum())) for x in fstops):
        # (Planned Flights) the stops the server set for this flight; a load's "dest" is a later stop's index (ARR, 1,
        # is the default and isn't stored)
        extra["stops"] = [x.upper() for x in fstops]
        for x, raw in zip(out, loads):
            k = (raw or {}).get("dest")
            if isinstance(k, int) and not isinstance(k, bool) and 2 <= k < len(fstops):
                x["dest"] = k
    else:
        for x, raw in zip(out, loads):
            # (multi-stop) a load for an intermediate stop keeps it; the last stop is the default and isn't stored, and
            # a stop taken out of the route sends its loads to the last one
            want = str((raw or {}).get("dest") or "").strip().upper()
            if want and want in st[1:-1]:
                x["dest"] = want
    if d.get("dow_kg"):                     # (Mats) this aircraft's own empty weight; PSX doesn't tell
        from frankencargo.engine import aircraft as _aircraft
        lo, hi = _aircraft.DOW_RANGE
        extra["dow_kg"] = round(_num(d["dow_kg"], lo, hi, "empty weight"))
        if extra["dow_kg"] == _aircraft.load().dow_kg:
            del extra["dow_kg"]
    for key, rng_name, label in (("mzfw_kg", "MZFW_RANGE", "maximum zero fuel weight"),
                                 ("mtow_kg", "MTOW_RANGE", "maximum take-off weight")):
        if d.get(key):                      # (Mats) this aircraft's own maximum weights, if not the standard
            from frankencargo.engine import aircraft as _aircraft
            lo, hi = getattr(_aircraft, rng_name)
            extra[key] = round(_num(d[key], lo, hi, label))
            if extra[key] == getattr(_aircraft.load(), "mzfw" if key == "mzfw_kg" else "mtow"):
                del extra[key]
    fo = d.get("fuel_ok")
    if isinstance(fo, list) and len(fo) == 2 and all(isinstance(x, (int, float)) for x in fo):
        # (Mats) the crew continued anyway with this fuel (remaining, planned) over the MTOW or the take-off CG limits
        extra["fuel_ok"] = [round(fo[0]), round(fo[1])]
    if isinstance(d.get("leg_no"), int) and 1 <= d["leg_no"] <= MAX_FLIGHT_STOPS:
        extra["leg_no"] = d["leg_no"]       # (a Trip leg's number: stops are labelled by the trip's legs)
    if d.get("airframe"):                   # (Mats) the Airframes registration its weights came from
        extra["airframe"] = str(d["airframe"]).strip().upper()[:12]
    if d.get("units") in ("kg", "lb"):      # (Mats) shown in kg or lb; left out: PSX's own setting
        extra["units"] = d["units"]
    if d.get("rehandle_ok"):
        extra["rehandle_ok"] = True         # (Mats) cargo aboard may come off and go back on to make room (time)
    if d.get("late_policy") in ("door", "balance"):
        # (Mats) the crew's answer when the CG keeps last on/first off loads from their door: "door" -- keep them
        # there, near-limit CG accepted -- or "balance" -- moved for the CG, they may wait longer to come off
        extra["late_policy"] = d["late_policy"]
    if d.get("suprnmry"):                   # supernumeraries (SUPRNMRY) from the flight plan
        extra["suprnmry"] = int(_num(d["suprnmry"], 0, 20, "supernumeraries"))
        if not extra["suprnmry"]:
            del extra["suprnmry"]
    return dict({"loads": out,
            "fuel_remaining": round(_num(d.get("fuel_remaining") or 0, 0, 200000, "fuel remaining")),
            "fuel_planned": round(_num(d.get("fuel_planned") or 0, 0, 200000, "planned fuel")),
            "tiedown": bool(d.get("tiedown")),
            "flight": str(d.get("flight") or "").strip().upper()[:10],
            "route": route}, **extra)


# -- presets ------------------------------------------------------------------------------------------------------

_GOODS = [("GEN", "General cargo"), ("TEXT", "Textiles"), ("PER", "Perishables (fruit)"), ("MACH", "Machinery parts"),
          ("GEN", "Electronics"), ("GEN", "Auto parts"), ("GEN", "General cargo"), ("TEXT", "Garments"),
          ("GEN", "Spare parts"), ("GEN", "Consumer goods"), ("MAIL", "Mail"), ("PER", "Fresh fish")]


def _pmc(i, kg, code, desc, h=96):
    return {"id": "P%02d" % i, "uld": "PMC", "kg": kg, "h": h, "code": code, "desc": desc}


def general_fill(rng=None, main=32, lower=10):
    """(Mats, 2026-11-28) candidate general cargo PMCs for "Fill with general cargo": main deck first, then the holds
    (ids G01...; sequence.fill_general keeps what fits)."""
    rng = rng or random.Random()
    out = []
    for i in range(main + lower):
        c, d = rng.choice(_GOODS)
        ld = _pmc(i + 1, rng.randrange(1500, 4500, 10), c, d, h=96 if i < main else 63)
        ld["id"] = "G%02d" % (i + 1)
        out.append(ld)
    return out


def preset_names():
    return {"general": "General cargo (full main deck and holds)",
            "cars": "Supercars on PGAs plus general cargo",
            "engine": "Outsize: an engine through the nose door",
            "pipe": "Outsize: long pipes and a wide machine",
            "light": "Light load (a dozen pallets)",
            "conair": "CONAIR special charter (frozen fish and a golden stone sarcophagus)"}


RANDOM_SIZES = {"random_light": "Random: light load", "random_medium": "Random: medium load",
                "random_heavy": "Random: heavy load (close to MZFW)"}


def _random(size, ac, rng):
    """(Mats) a random load of general goods in three sizes: light ~25-40 t, medium ~55-75 t, heavy near the MZFW."""
    top = (ac.mzfw - ac.dow_kg) if ac else 110000
    target, n_main, n_low, n_ake = {
        "random_light": (rng.uniform(25000, 40000), rng.randint(8, 12), rng.randint(0, 3), 1),
        "random_medium": (rng.uniform(55000, 75000), rng.randint(18, 22), rng.randint(4, 7), 2),
        "random_heavy": (top - rng.uniform(500, 2500), 28, 8, 2)}[size]
    loads = []
    for i in range(n_main):
        c, d = rng.choice(_GOODS)
        loads.append(dict(_pmc(i + 1, 1, c, d, h=96 if i < 12 else rng.choice((96, 118))), cap=6000))
    for i in range(n_low):
        c, d = rng.choice(_GOODS)
        loads.append(dict(_pmc(50 + i, 1, c, d, h=63), cap=4800))
    for i in range(n_ake):
        loads.append({"id": "AKE%d" % (i + 1), "uld": "AKE", "kg": 1, "code": rng.choice(("MAIL", "GEN")),
                      "desc": rng.choice(("Mail", "Courier", "Express parcels")), "cap": 1450})
    if size == "random_heavy":
        loads.append({"id": "BLK", "uld": "BULK", "kg": 1, "code": "GEN", "desc": "Loose cargo", "cap": 2800})
    # weights in proportion to random shares, each under its cap, adding up to the target
    share = {x["id"]: rng.uniform(0.6, 1.4) * x["cap"] for x in loads}
    left, free = target, list(loads)
    for _ in range(10):
        tot = sum(share[x["id"]] for x in free)
        over = [x for x in free if left * share[x["id"]] / tot > x["cap"]]
        if not over:
            break
        for x in over:
            x["kg"] = x["cap"]
            left -= x["cap"]
            free.remove(x)
    tot = sum(share[x["id"]] for x in free) or 1
    for x in free:
        x["kg"] = max(300, int(round(left * share[x["id"]] / tot / 10) * 10))
    for x in loads:
        x["kg"] = int(min(x["kg"], x.pop("cap")))
    return loads


def preset(name, rng=None, ac=None):
    """A plan's loads for a named preset ("random" too, and RANDOM_SIZES); rng for random choices."""
    rng = rng or random.Random()
    if name in RANDOM_SIZES:
        return _random(name, ac, rng)
    if name == "random":
        name = rng.choice(list(preset_names()))
    loads = []
    if name == "conair":
        for i in range(14):
            c, d = rng.choice(_GOODS)
            loads.append(_pmc(i + 1, rng.randrange(2200, 4600, 10), c, d))
        loads += [special("fish", "FISH%d" % (i + 1)) for i in range(6)]
        loads.append(special("sarcophagus", "SARC1"))
        loads.append({"id": "AKE1", "uld": "AKE", "kg": rng.randrange(500, 1200, 10), "code": "MAIL", "desc": "Mail"})
        return loads
    if name == "light":
        for i in range(12):
            c, d = rng.choice(_GOODS)
            loads.append(_pmc(i + 1, rng.randrange(1500, 4000, 10), c, d))
        return loads
    n_main = {"general": 28, "cars": 10, "engine": 18, "pipe": 16}[name]
    for i in range(n_main):
        c, d = rng.choice(_GOODS)
        loads.append(_pmc(i + 1, rng.randrange(2200, 5200, 10), c, d, h=96 if i < 12 else rng.choice((96, 118))))
    for i in range(8):
        c, d = rng.choice(_GOODS)
        loads.append(_pmc(50 + i, rng.randrange(2000, 3800, 10), c, d, h=63))
    loads += [{"id": "AKE1", "uld": "AKE", "kg": rng.randrange(500, 1500, 10), "code": "MAIL", "desc": "Mail"},
              {"id": "AKE2", "uld": "AKE", "kg": rng.randrange(500, 1500, 10), "code": "GEN", "desc": "Courier"},
              {"id": "BLK", "uld": "BULK", "kg": rng.randrange(300, 2500, 10), "code": "GEN", "desc": "Loose cargo"}]
    if name == "cars":
        for i in range(8):
            loads.append({"id": "CAR%d" % (i + 1), "uld": "PGA", "kg": rng.randrange(1600, 1950, 1), "h": 60,
                          "code": "RMD", "desc": "Ferrari V12 supersport", "dg": "UN3166 CL9"})
    elif name == "engine":
        loads.append({"id": "ENG1", "uld": "OUT", "kg": 9800, "l": 300, "w": 130, "h": 94, "code": "HEA",
                      "desc": "GE90 engine on its stand"})
    elif name == "pipe":
        loads += [{"id": "PIPE1", "uld": "OUT", "kg": 4200, "l": 470, "w": 40, "h": 40, "code": "HEA",
                   "desc": "Drill pipes 12 m"},
                  {"id": "MACH1", "uld": "OUT", "kg": 7800, "l": 230, "w": 130, "h": 90, "code": "MACH",
                   "desc": "Printing press (wide)"}]
    return _scale(loads, PAYLOAD_KG[name], rng)


MATCH_MIN_KG, MATCH_AVG_KG = 600, 3800
MATCH_MAX_KG = {"main": 6000, "FWD": 4500, "AFT": 4500}       # (a little under the positions' limits)


def match(ac, zfw_kg, zfw_pct, rng=None):
    """A made-up load for an aircraft already flying (Mats): pallets on fixed positions whose weights give this ZFW
    and ZFW CG. (loads, why-not or None): the closest it gets when the CG can't be reached."""
    rng = rng or random.Random()
    from frankencargo.engine import balance
    payload = min(zfw_kg, ac.mzfw) - ac.dow_kg
    if payload < MATCH_MIN_KG:
        return [], None if payload <= 0 else "PAYLOAD UNDER %d KG: NO LOAD MADE UP" % MATCH_MIN_KG
    fwd, aft = balance.limits(ac, "zfw", payload + ac.dow_kg)
    asked, zfw_pct = zfw_pct, min(aft - 0.1, max(fwd + 0.1, zfw_pct))     # (a plan must be within the limits)
    moment = ac.arm_of_pct(zfw_pct) * (payload + ac.dow_kg) - ac.dow_kg * ac.dow_arm
    arm = moment / payload
    cands = [p for p in ac.positions.values() if p.kind == "pallet" and p.deck in MATCH_MAX_KG]
    best = None
    n0 = max(1, min(len(cands), int(-(-payload // MATCH_AVG_KG))))
    for n in range(n0, len(cands) + 1):
        # the n positions nearest the cargo's CG arm, weights spread linearly about their mean arm
        pos = sorted(cands, key=lambda p: (abs(p.arm - arm), p.name))[:n]
        hi = {p.name: min(p.max_kg, MATCH_MAX_KG[p.deck]) for p in pos}
        if sum(hi.values()) < payload:
            continue
        w = _solve(pos, hi, payload, moment)
        err = abs(sum(w[p.name] * p.arm for p in pos) - moment) / (payload + ac.dow_kg) / ac.mac * 100
        if best is None or err < best[0]:
            best = (err, pos, w, hi)
        if err < 0.05:
            break
    if best is None:
        return [], "PAYLOAD TOO HEAVY TO MAKE UP"
    err, pos, w, hi = best
    loads, room = [], {}
    for k, p in enumerate(sorted(pos, key=lambda p: (p.deck != "main", p.arm))):
        c, d = rng.choice(_GOODS)
        main = p.deck == "main"
        kg = int(w[p.name] // 10 * 10)                  # (rounded down: never over its position's limit)
        loads.append({"id": ("P%02d" if main else "L%02d") % (k + 1), "uld": "PMC", "kg": kg,
                      "h": 96 if main else 63, "code": c, "desc": d, "pin": p.name})
        room[loads[-1]["id"]] = hi[p.name] - kg
    rest = int(round(payload - sum(x["kg"] for x in loads)))   # (the rounding: on the one with most room)
    best = max(loads, key=lambda x: room[x["id"]])
    best["kg"] += rest
    why = None
    if zfw_kg > ac.mzfw:
        why = "ZFW OVER THE MAXIMUM: MADE UP TO %s KG" % "{:,}".format(ac.mzfw)
    elif asked != zfw_pct:
        why = "ZFW CG %.1f %% MAC OUTSIDE THE LIMITS: MADE UP AT %.1f %% MAC" % (asked, zfw_pct)
    elif err >= 0.05:
        why = "CG %.1f %% MAC CAN'T BE REACHED WITH PALLETS: %.1f %% MAC OFF" % (zfw_pct, err)
    return loads, why


def _solve(pos, hi, payload, moment):
    """Weights within [MATCH_MIN_KG, hi] summing to payload with this moment, as evenly as it goes: w = c + k (arm -
    mean), clamped ones fixed and the rest solved again."""
    w, free = {}, list(pos)
    for _ in range(len(pos) + 1):
        fixed = [p for p in pos if p.name in w]
        rest_kg = payload - sum(w[p.name] for p in fixed)
        rest_m = moment - sum(w[p.name] * p.arm for p in fixed)
        if not free:
            break
        mean = sum(p.arm for p in free) / len(free)
        c = rest_kg / len(free)
        var = sum((p.arm - mean) ** 2 for p in free)
        k = (rest_m - rest_kg * mean) / var if var > 0 else 0.0
        trial = {p.name: c + k * (p.arm - mean) for p in free}
        over = [p for p in free if trial[p.name] > hi[p.name] or trial[p.name] < MATCH_MIN_KG]
        if not over:
            w.update(trial)
            break
        # the worst offender is clamped, the rest solved again
        p = max(over, key=lambda p: max(trial[p.name] - hi[p.name], MATCH_MIN_KG - trial[p.name]))
        w[p.name] = min(hi[p.name], max(MATCH_MIN_KG, trial[p.name]))
        free.remove(p)
    for p in free:
        w.setdefault(p.name, min(hi[p.name], max(MATCH_MIN_KG, rest_kg / max(1, len(free)))))
    return w


PAYLOAD_KG = {"general": 100000, "cars": 85000, "engine": 90000, "pipe": 85000}


def _scale(loads, target, rng):
    """Scale the pallets' weights (not cars, outsize, ULD-limited ones) so the payload is about target."""
    fixed = sum(x["kg"] for x in loads if x["uld"] not in ("PMC",))
    free = [x for x in loads if x["uld"] == "PMC"]
    have = sum(x["kg"] for x in free)
    if have <= 0:
        return loads
    f = max(0.3, (target * rng.uniform(0.93, 1.05) - fixed) / have)
    for x in free:
        x["kg"] = int(round(min(4800, x["kg"] * f) / 10) * 10)     # (Boeing: 4,808 kg forward and aft of the wing)
    return loads


_FIELDS = (("uld", "ULD"), ("desc", "description"), ("code", "code"), ("kg", "kg"), ("l", "length"), ("w", "width"),
           ("h", "height"), ("dg", "DG"), ("pin", "position"), ("dest", "destination"))


def diff(old, new):
    """What changed between two cleaned plans, as short texts for the changelog."""
    out = []
    old = old or {"loads": []}
    for k, label in (("flight", "flight"), ("route", "route"), ("fuel_remaining", "fuel remaining"),
                     ("fuel_planned", "planned fuel")):
        if old.get(k) != new.get(k):
            out.append("%s %s -> %s" % (label, old.get(k) or "-", new.get(k) or "-"))
    if old.get("late_policy") != new.get("late_policy"):
        out.append({"door": "perishables etc. kept by the door (CG near a limit accepted)",
                    "balance": "perishables etc. moved for the CG", None: "perishables etc.: the crew's choice cleared"}
                   [new.get("late_policy")])
    if bool(old.get("rehandle_ok")) != bool(new.get("rehandle_ok")):
        out.append("rehandling of cargo aboard " + ("allowed" if new.get("rehandle_ok") else "not allowed"))
    if bool(old.get("tiedown")) != bool(new.get("tiedown")):
        out.append("nose wheel tiedown " + ("available" if new.get("tiedown") else "not available"))
    a = {x["id"]: x for x in old["loads"]}
    b = {x["id"]: x for x in new["loads"]}
    added, removed = [i for i in b if i not in a], [i for i in a if i not in b]
    if len(added) > 5:
        out.append("%d loads added (%s ...)" % (len(added), ", ".join(added[:5])))
    else:
        out += ["added %s (%s, %s kg)" % (i, b[i]["uld"], b[i]["kg"]) for i in added]
    if len(removed) > 5:
        out.append("%d loads removed (%s ...)" % (len(removed), ", ".join(removed[:5])))
    else:
        out += ["removed %s" % i for i in removed]
    for i in b:
        if i in a:
            ch = ["%s %s -> %s" % (label, a[i].get(k) or "-", b[i].get(k) or "-") for k, label in _FIELDS
                  if a[i].get(k) != b[i].get(k)]
            if ch:
                out.append("%s: %s" % (i, ", ".join(ch)))
    return out
