"""In which order the loads can go in: which door each uses, which must go before which (a ULD rolls along the deck
from its door, so nothing may stand in its way), and an order whose every step keeps the aircraft on its nose gear
(or within the nose tiedown) whatever the fuel then.

Fuelling: the fuel goes from `fuel_remaining` to `fuel_planned` at a moment we don't know, so every step is checked
with any fuel in between. There are no fuelling restrictions (Mats, 2026-11-25): within the ZFW limits every load
tried could be loaded with the fuel going in at any time; a load that couldn't is a plan problem."""
import time

from frankencargo.engine import balance, model

MAX_NODES = 4000
MAX_SECONDS = 3.0


def _rows(cells):
    return sorted({c[1] for c in cells})


def _lanes(cells):
    return {c[2] for c in cells}


def path(ac, item, door):
    """The cells a load passes through on its way in by this door (not its own)."""
    cells = item["cells"]
    if not cells:
        return set()
    deck = cells[0][0]
    rows = _rows(cells)
    a, b = rows[0], rows[-1]
    lanes = _lanes(cells)
    out = set()
    if deck == "main":
        if door == "nose":
            out = {("main", r, ln) for r in range(0, a) for ln in lanes}
        else:
            d = ac.decks["main"]["door_row"]
            rng = range(b + 1, d + 1) if b < d else (range(d, a) if a > d else range(0))
            out = {("main", r, ln) for r in rng for ln in lanes}
            out.add(("main", d, ac.decks["main"]["door_lane"]))
            if len(rows) >= 2:
                # (Mats: the sarcophagus turned through FISH ULDs) a load longer than a row comes in end first and
                # turns on the ball mat in the doorway, biased the way it's going: it sweeps the door row and the next
                # row that way, both lanes
                for r in (d, d - 1 if b < d else d + 1):
                    if 0 <= r < len(ac.decks["main"]["rows"]):
                        out |= {("main", r, ln) for ln in "LR"}          # (main deck cells are L/R, singles both)
    else:
        d = ac.decks[deck]["door_row"]
        rng = range(b + 1, d + 1) if b < d else (range(d, a) if a > d else range(0))
        for r in rng:
            for ln in ac.decks[deck]["rows"][r]["positions"]:
                out.add((deck, r, ln))
    return out - set(cells)


def _order_end(seconds):
    """An order search's end: its own limit, or check_plan's budget if that comes first (psxhacks' campaign, 5b: a
    preset ran past its budget in the order searches) -- but always a moment to find one."""
    from frankencargo.engine import fit
    t = time.monotonic() + seconds
    d = fit.deadline()
    return t if d is None else min(t, max(d, time.monotonic() + 0.5))


ABOARD_RANK = 99          # (plan_order) cargo already aboard counts as staying longest: it can't move for the loading


def choose_doors(ac, items):
    """{id: door} -- the side door where both would do, the nose door where only it does, and the nose door for a
    load that would otherwise have to pass a nose-door load (or a load that must). A load that can't avoid that
    gets door None. Multi-stop (items' "rank"): the nose door too for a load whose way to the side door is blocked by
    cargo staying aboard longer, and not by the nose."""
    doors = {}
    for it in items:
        ds = it["doors"]
        doors[it["id"]] = "side" if "side" in ds else ds[0]
        if doors[it["id"]] == "side" and "nose" in ds:
            later = [set(map(tuple, y["cells"])) for y in items if y.get("rank", 1) > it.get("rank", 1)]
            aboard = [c for y, c in zip([y for y in items if y.get("rank", 1) > it.get("rank", 1)], later)
                      if y.get("rank", 1) >= ABOARD_RANK]
            if later:
                ps, pn = path(ac, it, "side"), path(ac, it, "nose")
                if any(ps & c for c in later) and not any(pn & c for c in later):
                    doors[it["id"]] = "nose"
                elif any(ps & c for c in aboard) and not any(pn & c for c in aboard):
                    # (the next leg) cargo already aboard can't move for it: the nose door, even if cargo staying
                    # longer is in that way at its stop (a rehandling there beats not loading it at all)
                    doors[it["id"]] = "nose"
    changed = True
    while changed:
        changed = False
        for x in items:
            if doors[x["id"]] != "nose":
                continue
            px = path(ac, x, "nose")
            for y in items:
                if y is x or doors[y["id"]] != "side" or not (set(y["cells"]) & px):
                    continue
                if set(x["cells"]) & path(ac, y, "side"):        # each in the other's way
                    if "nose" in y["doors"]:
                        doors[y["id"]] = "nose"
                        changed = True
                    else:
                        doors[y["id"]] = None
    return doors


def precedence(ac, items, doors):
    """{id: set of ids that must be in before it}."""
    before = {it["id"]: set() for it in items}
    for i in items:
        d = doors[i["id"]]
        if d is None:
            continue
        p = path(ac, i, d)
        for j in items:
            if j is not i and p & set(j["cells"]):
                before[j["id"]].add(i["id"])        # i passes j's place: i goes first
    return before


def _fuels(ac, plan, mode, final):
    rem, pl = plan["fuel_remaining"], plan["fuel_planned"]
    every = balance.fuel_breakpoints(ac, rem, pl)
    if mode == "any":
        return every
    if mode == "after":
        return every if final else [rem]
    return [pl]                                         # before


STEER_PCT = 22.0          # the order keeps the CG near this as it goes, well inside the ground limits


def _check(ac, cargo, fuels, tiedown, jack=False):
    """(how far the CG strays from STEER_PCT, % MAC, at worst; problem or None) over these fuel loads."""
    worst, problem = 0.0, None
    for f in fuels:
        w, arm = balance.weigh(ac, cargo, f)
        worst = max(worst, abs(ac.pct_mac(arm) - STEER_PCT))
        p = balance.ground_check(ac, w, arm, tiedown, jack)
        if p and problem is None:
            problem = p
    return worst, problem


def find_order(ac, plan, items, before, mode, base=()):
    """(order or None, why not) -- a load order safe at every step in this fuelling mode; base: cargo already
    aboard [(kg, arm)] (re-planning during loading; before then only names loads among items)."""
    tiedown = plan["tiedown"]
    by = {it["id"]: it for it in items}
    base = list(base)
    before = {i: {j for j in b if j in by} for i, b in before.items()}
    if mode == "before":
        _, p = _check(ac, base, balance.fuel_breakpoints(ac, plan["fuel_remaining"], plan["fuel_planned"]), tiedown)
    else:
        _, p = _check(ac, base, _fuels(ac, plan, mode, False), tiedown)
    if p:
        return None, ("NOW: " if base else "EMPTY AIRCRAFT: ") + p
    _, p = _check(ac, base + [(it["kg"], it["arm"]) for it in items], _fuels(ac, plan, mode, True), tiedown)
    if p:
        return None, "FULLY LOADED: " + p                # (no order helps)
    t_end = _order_end(MAX_SECONDS)
    failed = set()
    nodes = [0]
    deepest = [None, -1]
    order = []

    def go(done, cargo):
        if len(done) == len(items):
            return True
        if done in failed or nodes[0] > MAX_NODES or time.monotonic() > t_end:
            return False
        nodes[0] += 1
        ready = [i for i in by if i not in done and before[i] <= done]
        scored = []
        for i in ready:
            c = cargo + [(by[i]["kg"], by[i]["arm"])]
            final = len(done) + 1 == len(items)
            margin, p = _check(ac, c, _fuels(ac, plan, mode, final), tiedown)
            if p:
                if len(done) > deepest[1]:
                    deepest[0], deepest[1] = "AFTER %d LOADS, LOADING %s: %s" % (len(done), i, p), len(done)
                continue
            scored.append((-by[i].get("rank", 1), by[i].get("late", False), round(margin, 1), by[i].get("seq_hint", 0),
                           i, c))
        # the through cargo (multi-stop: for later stops) first, last-on loads (perishables, mail, ...) after the rest;
        # then the one keeping the CG nearest the middle
        scored.sort()
        for _, _, _, _, i, c in scored:
            order.append(i)
            if go(done | {i}, c):
                return True
            order.pop()
        failed.add(done)
        return False

    if go(frozenset(), base):
        return list(order), None
    if not any(not before[i] for i in by):
        return None, "THE LOADS BLOCK EACH OTHER"
    return None, deepest[0] or ("NO ORDER FOUND (SEARCH LIMIT)" if nodes[0] > MAX_NODES else "THE LOADS BLOCK EACH OTHER")


REHANDLE_MIN = 12                   # (estimate) a ULD aboard off and back in, strapped down again


def plan_order(ac, plan, placed, rehandle=False):
    """The whole check for placed loads ({id: placement}, see fit): doors, order, the steps'
    weights and CGs, and the final ZFW/TOW limits. rehandle: cargo already aboard in a new load's way comes off first
    and goes back in as part of the order (result "rehandle": those ids)."""
    by = {ld["id"]: ld for ld in plan["loads"]}
    rank = model.stop_rank(plan)
    items = []
    for n, (i, c) in enumerate(sorted(placed.items(), key=lambda kv: kv[1]["arm"])):
        items.append({"id": i, "kg": by[i]["kg"], "arm": c["arm"], "cells": c["cells"], "doors": c["doors"],
                      "seq_hint": n, "late": model.late(by[i]),
                      # (cargo already aboard can't move: for the doors it counts as staying longest)
                      # (rehandling: it may come off for a new load, so the doors are chosen as for any cargo staying
                      # on -- psxhacks' campaign, seed 130: sent round to the nose door, two loads blocked each other)
                      "rank": ABOARD_RANK if by[i].get("aboard") and not rehandle else rank.get(i, 1)})
    doors = choose_doors(ac, items)
    problems = ["%s CAN'T REACH ITS POSITION THROUGH ANY DOOR" % i for i, d in doors.items() if d is None]
    # (the next leg) cargo already aboard is in place: the order is only for the rest, starting from it
    aboard = [it for it in items if by[it["id"]].get("aboard")]
    out = set()
    if rehandle:
        # what's in a new load's way comes off (and what's in its way, too), nearest the door first
        way = lambda it: path(ac, it, doors[it["id"]]) if doors[it["id"]] else set()  # noqa: E731
        todo = [it for it in items if not by[it["id"]].get("aboard")]
        while todo:
            it = todo.pop()
            for a in aboard:
                if a["id"] not in out and way(it) & {tuple(x) for x in a["cells"]}:
                    out.add(a["id"])
                    todo.append(a)
        aboard = [it for it in aboard if it["id"] not in out]
    aboard_cells = {tuple(x) for it in aboard for x in it["cells"]}
    for it in items:
        if not by[it["id"]].get("aboard") and doors[it["id"]] and \
                path(ac, it, doors[it["id"]]) & aboard_cells:
            problems.append("%s CAN'T GET PAST THE CARGO ALREADY ABOARD" % it["id"])
            doors[it["id"]] = None
    items = [it for it in items if not by[it["id"]].get("aboard") or it["id"] in out]
    base = [(it["kg"], it["arm"]) for it in aboard]
    before = precedence(ac, [it for it in items if doors[it["id"]]], doors)
    items_ok = [it for it in items if doors[it["id"]]]
    result = {"doors": doors, "order": [], "restriction": None, "problems": problems, "steps": []}
    if out:
        result["rehandle"] = sorted(out)
    order, why = find_order(ac, plan, items_ok, before, "any", base=base)
    if order is None:
        result["restriction"] = "impossible"            # (no safe order at every fuel: a plan problem)
        problems.append(why)
        return result
    result["order"] = order
    cargo = list(base)
    rem, pl = plan["fuel_remaining"], plan["fuel_planned"]
    for i in order:
        cargo.append((by[i]["kg"], placed[i]["arm"]))
        w0, a0 = balance.weigh(ac, cargo, rem)
        w1, a1 = balance.weigh(ac, cargo, pl)
        zw, za = balance.weigh(ac, cargo, 0)
        result["steps"].append({"id": i, "door": doors[i], "zfw_kg": round(zw), "zfw_pct": round(ac.pct_mac(za), 2),
                                "pct_remaining": round(ac.pct_mac(a0), 2), "pct_planned": round(ac.pct_mac(a1), 2),
                                "nose_kg_remaining": round(balance.nose_gear_kg(ac, w0, a0)),
                                "nose_kg_planned": round(balance.nose_gear_kg(ac, w1, a1)),
                                "aft_ground_pct": round(ac.pct_mac(balance.aft_ground_arm(ac, max(w0, w1),
                                                                                         plan["tiedown"])), 2)})
    zw, za = balance.weigh(ac, cargo, 0)
    tw, ta = balance.weigh_psx(ac, cargo, pl)        # (the take-off CG as PSX's FMC sees it)
    result["final"] = {"payload_kg": round(sum(k for k, _ in cargo)), "zfw_kg": round(zw),
                       "zfw_pct": round(ac.pct_mac(za), 2), "tow_kg": round(tw), "tow_pct": round(ac.pct_mac(ta), 2),
                       "zfw_limits": [round(x, 1) for x in balance.limits(ac, "zfw", zw)],
                       "tow_limits": [round(x, 1) for x in balance.limits(ac, "tow", tw)]}
    # the ZFW limits only: take-off weight, fuel and runways are the flight planner's (Mats, 2026-11-24)
    p = balance.envelope_check(ac, "zfw", zw, za)
    if p:
        problems.append(p)
    return result


LEFT_OUT = "NO ROOM: LEFT OUT (LATER IN THE LIST THAN WHAT FILLS THE AIRCRAFT)"


PRIORITY_NODES = 8000     # (psxhacks' campaign, finding 5) each _by_priority attempt is a whole fit: a smaller search


def _may_fit_on_top(ac, plan, f, ld):
    """Worth a whole fit to add this load to fit f's placement? Not if none of its places is free there (the fit could
    rearrange the rest, but that hardly ever makes room -- and each try costs seconds)."""
    from frankencargo.engine import fit
    by = {x["id"]: x for x in plan["loads"]}
    used = {tuple(x) for c in f["placed"].values() for x in c["cells"]}
    bulk = sum(by[i]["kg"] for i, c in f["placed"].items() if c["deck"] == "BULK")
    for c in fit.candidates(ac, ld):
        if c["deck"] == "BULK":
            if bulk + ld["kg"] <= ac.positions[ac.bulk["pos"]].max_kg:
                return True
        elif not any(tuple(x) in used for x in c["cells"]):
            return True
    return False


def _by_priority(ac, plan, rank, tgt, late, f, r):
    """(fit, plan_order result) with the longest start of the load list that all places with a safe order (cargo
    aboard and pinned loads always in), then any later load that still fits on top, in list order; the rest unplaced
    (LEFT_OUT). The given (f, r) if nothing better is found."""
    from frankencargo.engine import fit
    fixed = [ld for ld in plan["loads"] if ld.get("aboard") or ld.get("pin")]
    free = [ld for ld in plan["loads"] if not (ld.get("aboard") or ld.get("pin"))]

    def attempt(sub):
        loads = [ld for ld in plan["loads"] if ld in fixed or ld in sub]       # (in the list's own order)
        f2 = fit.fit(ac, loads, rank, target_pct=tgt, late_policy=late, max_nodes=PRIORITY_NODES)
        if any(ld["id"] in f2["unplaced"] for ld in sub):
            return None
        r2 = plan_order(ac, plan, f2["placed"])
        return None if r2["restriction"] == "impossible" else (f2, r2)
    lo, hi, best = 0, len(free), None
    for k in range(len(free) - 1, max(-1, len(free) - 4), -1):      # (usually one or two too many: from the end first)
        got = attempt(free[:k])
        if got:
            lo, best = k, got
            break
        hi = k
    if best is None:
        best = attempt([])
        if best is None:
            return f, r
    while hi - lo > 1 and not fit.out_of_time():
        mid = (lo + hi) // 2
        got = attempt(free[:mid])
        if got:
            lo, best = mid, got
        else:
            hi = mid
    sub = free[:lo]
    for ld in free[lo + 1:]:                # (a later, smaller load may still fit on top)
        if fit.out_of_time():
            break
        if not _may_fit_on_top(ac, plan, best[0], ld):
            continue
        got = attempt(sub + [ld])
        if got:
            sub, best = sub + [ld], got
    f2, r2 = best
    if fit.out_of_time() and len(f2["placed"]) < len(f["placed"]):
        # (out of time, the search cut short: psxhacks' campaign, seed 252 -- only the cargo aboard was left, every new
        # load out) the given placement then, rather than one that leaves more out
        return f, r
    f2 = dict(f2, unplaced=dict(f2["unplaced"]))
    for ld in free:
        if ld not in sub:
            f2["unplaced"][ld["id"]] = f["unplaced"].get(ld["id"]) if f["unplaced"].get(ld["id"]) not in (
                None, "NO ROOM LEFT") else LEFT_OUT
    return f2, r2


PLAN_BUDGET_S = 15.0      # (psxhacks' campaign, finding 5b) check_plan's searches stop by then, keeping the best so far


def check_plan(ac, plan):
    """Fit and order a cleaned plan: {"placed": {id: placement}, "unplaced": {id: why}, ...plan_order's}."""
    from frankencargo.engine import fit
    t = time.monotonic() + PLAN_BUDGET_S
    old = fit.set_deadline(t if fit.deadline() is None else min(t, fit.deadline()))     # (a caller's budget holds)
    try:
        return _check_plan(ac, plan)
    finally:
        fit.set_deadline(old)


def _budgeted(seconds):
    """A decorator: the whole call (several check_plans) within this many seconds (psxhacks' campaign, 5b)."""
    def wrap(fn):
        def run(*a, **kw):
            from frankencargo.engine import fit
            t = time.monotonic() + seconds
            old = fit.set_deadline(t if fit.deadline() is None else min(t, fit.deadline()))
            try:
                return fn(*a, **kw)
            finally:
                fit.set_deadline(old)
        run.__name__, run.__doc__, run.__wrapped__ = fn.__name__, fn.__doc__, fn
        return run
    return wrap


PRESET_BUDGET_S = 35.0       # (preset_around, fill_general: several check_plans; each check_plan PLAN_BUDGET_S at most)


def _check_plan(ac, plan):
    from frankencargo.engine import fit
    rank = model.stop_rank(plan)
    policy = plan.get("late_policy")
    for tgt in (None,) + FALLBACK_TARGETS:
        # (the CG aimed a little aft of mid; if no safe loading order exists that way -- heavy cars filling the main
        # deck front to back -- a target nearer the old one is tried)
        if tgt is not None and fit.out_of_time():
            break
        f = fit.fit(ac, plan["loads"], rank, target_pct=tgt, late_policy="door" if policy == "door" else "balance")
        r = plan_order(ac, plan, f["placed"])
        if not r["problems"] or f["unplaced"]:
            break
    if any(why == "NO ROOM LEFT" for why in f["unplaced"].values()):
        # (Mats, 2026-11-28) the list order is the priority: the last load added never squeezes out one placed before
        # (one ULD too many left the long through load out, and the layout flipped to one with no safe order) -- the
        # loads latest in the list are what's left out
        f, r = _by_priority(ac, plan, rank, tgt, "door" if policy == "door" else "balance", f, r)
    walled = [i for i, why in f["unplaced"].items() if why == "NO ROOM REACHABLE PAST THE CARGO ABOARD"]
    offer = None
    if walled:
        # (Mats, 2026-11-28) room only behind the cargo aboard: rehandling it (off and back on) costs loading time --
        # the crew's choice (plan "rehandle_ok"), offered with what comes off and the time it takes
        # (psxhacks' campaign, finding 7) the CG aimed at as the plan was, then elsewhere: the cargo aboard may leave
        # only aft room for the new loads balanced (aimed mid, the offer had the ZFW CG forward of its limit)
        def try_with(t2, keep, how=True):
            loads2 = [ld for ld in plan["loads"] if ld["id"] not in walled or ld["id"] in keep]
            f2 = fit.fit(ac, loads2, rank, target_pct=t2, late_policy="door" if policy == "door" else "balance",
                         rehandle=how)
            r2 = plan_order(ac, plan, f2["placed"], rehandle=True)
            more = [i for i in walled if i in f2["placed"]]
            return (f2, r2, more) if more and r2.get("rehandle") and not r2["problems"] else None

        got = None
        # the plan's own target first, strict then "loose" (seed 37: the strict tries at every target used up the
        # budget before the loose one that works), then the other targets the same way
        for how, t2 in [(h, t) for t in dict.fromkeys((tgt,) + FALLBACK_TARGETS + REHANDLE_TARGETS)
                        for h in (True, "loose")]:
            if (how, t2) != (True, tgt) and fit.out_of_time():
                break
            g = try_with(t2, walled, how)
            # (the most loads; then strict -- through cargo stays clear of the new loads' stops; then the least to
            # rehandle -- seed 6: the first that worked took five ULDs off, another target two)
            if g:
                g = g + (how,)
                key = lambda x: (-len(x[2]), x[3] == "loose", len(x[1]["rehandle"]))      # noqa: E731
                if got is None or key(g) < key(got):
                    got = g
        if not got and len(walled) > 1:
            # (over the MZFW or out of balance with all of them -- seeds 130, 10: fewer may do) in list order, each one
            # that still checks out with those before it
            keep = []
            for i in walled:
                if fit.out_of_time():
                    break
                g = try_with(tgt, keep + [i]) or try_with(tgt, keep + [i], "loose")
                if g:
                    keep, got = keep + [i], g + (None,)
        if got:
            f2, r2, more = got[:3]
            offer = {"loads": more, "aboard": r2["rehandle"], "minutes": REHANDLE_MIN * len(r2["rehandle"])}
            if plan.get("rehandle_ok"):
                left = [i for i in walled if i not in more]
                f, r = dict(f2, unplaced=dict(f2["unplaced"], **{i: f["unplaced"][i] for i in left})), r2
    r["placed"] = {i: {"positions": c["positions"], "deck": c["deck"], "arm": round(c["arm"], 1), "doors": c["doors"],
                       "per_pos_kg": round(c["per_pos_kg"]), "cells": [list(x) for x in c["cells"]]}
                   for i, c in f["placed"].items()}
    r["unplaced"] = f["unplaced"]
    r["stops"], r["warnings"] = stop_summary(ac, plan, r)
    if offer and plan.get("rehandle_ok"):
        r["warnings"].append("REHANDLING %s TO LOAD %s: ABOUT %d MIN MORE (THE CREW'S CHOICE)" % (
            " ".join(offer["aboard"]), " ".join(offer["loads"]), offer["minutes"]))
    elif offer:
        r["ask_rehandle"] = offer
        r["problems"].append("CREW: %s FIT ONLY IF %s COME%s OFF AND GO%s BACK ON (ABOUT %d MIN MORE) -- ALLOW "
                             "REHANDLING, OR LEAVE THEM OUT?" % (" ".join(offer["loads"]), " ".join(offer["aboard"]),
                                                                 "S" if len(offer["aboard"]) == 1 else "",
                                                                 "ES" if len(offer["aboard"]) == 1 else "",
                                                                 offer["minutes"]))
    r["warnings"] += cg_cautions(ac, plan, r)
    moved = f.get("late_moved") or []
    if moved and policy is None:
        # (Mats) by their door the CG would end up near a limit: the crew chooses -- that CG, or the loads moved (they
        # may wait longer to come off: perishables may perish)
        door = fit.fit(ac, plan["loads"], rank, target_pct=tgt, late_policy="door")
        cargo = [(next(ld["kg"] for ld in plan["loads"] if ld["id"] == i), c["arm"]) for i, c in door["placed"].items()]
        out = []
        for kind, fuel in (("zfw", 0), ("tow", plan.get("fuel_planned") or 0)):
            w, arm = balance.weigh_psx(ac, cargo, fuel)
            out.append({"kind": kind, "pct": round(ac.pct_mac(arm), 2), "limits": [round(x, 1) for x in balance.limits(ac, kind, w)],
                        "out": balance.envelope_check(ac, kind, w, arm) if kind == "zfw" else None})
        if door["unplaced"] or out[0]["out"]:
            r["warnings"].append("LAST ON/FIRST OFF LOADS MOVED AWAY FROM THE DOOR (%s): BY IT THE ZFW CG WOULD BE OUT "
                                 "OF LIMITS" % " ".join(moved))
        else:
            r["ask_late"] = {"moved": moved, "door": out}
            r["problems"].append("CREW: KEEP %s BY THE DOOR (ZFW CG %.1f %%, TOW CG %.1f %%) OR MOVE THEM FOR A MID CG "
                                 "(THEY MAY WAIT LONGER TO COME OFF)?" % (" ".join(moved), out[0]["pct"], out[1]["pct"]))
    elif moved:
        r["warnings"].append("LAST ON/FIRST OFF LOADS MOVED AWAY FROM THE DOOR FOR THE CG (CREW'S CHOICE): " + " ".join(moved))
    fuel_question(ac, plan, r)
    from frankencargo.engine import climate
    r["climate"] = climate.requirements(plan, r)
    for c, x in r["climate"]["compartments"].items():
        if x["conflict"]:
            r["problems"].append("%s: LIVE ANIMALS AND PERISHABLES NEED DIFFERENT TEMPERATURES" % c)
    r["ok"] = not f["unplaced"] and not r["problems"] and r["restriction"] != "impossible"
    return r


FALLBACK_TARGETS = (22.0, 20.0, 26.0)
REHANDLE_TARGETS = (28.0, 30.0)       # (a rehandling offer may need the new cargo further aft)


@_budgeted(PRESET_BUDGET_S)
def fill_general(ac, plan, fill_loads):
    """(Mats, 2026-11-28) "Fill with general cargo": every load already in the plan stays (the crew's own, cargo
    aboard); as many of fill_loads (in their order) are added as fit -- placed, within the MZFW, and no problem the plan
    didn't have already. An id clash is renamed. Returns (plan, check_plan's result, the ids added)."""
    ids = {ld["id"] for ld in plan["loads"]}
    extra = []
    for ld in fill_loads:
        ld = dict(ld)
        n = 2
        while ld["id"] in ids or any(y["id"] == ld["id"] for y in extra):
            ld["id"] = "%s-%d" % (str(ld["id"])[:9], n)
            n += 1
        extra.append(ld)
    extra = extra[:max(0, model.MAX_LOADS - len(plan["loads"]))]
    base = model.clean_plan(ac, dict(plan))
    r0 = check_plan(ac, base)
    had = set(r0["problems"])

    def attempt(k):
        p = model.clean_plan(ac, dict(plan, loads=list(plan["loads"]) + extra[:k]))
        r = check_plan(ac, p)
        good = not any(i in r["unplaced"] for i in (x["id"] for x in extra[:k])) and set(r["problems"]) <= had \
            and all(i not in r["unplaced"] for i in ids if i not in r0["unplaced"])
        return good, p, r
    # what places at all, within the MZFW (in their order)
    _, _, r_all = attempt(len(extra))
    room = ac.mzfw - ac.dow_kg - sum(ld["kg"] for ld in base["loads"])
    keep = []
    for ld in extra:
        if ld["id"] not in r_all["unplaced"] and ld["kg"] <= room:
            keep.append(ld)
            room -= ld["kg"]
    extra = keep
    lo, hi, best = 0, len(extra), (base, r0)
    good, p, r = attempt(hi)
    if good:
        lo, best = hi, (p, r)
    while hi - lo > 1:                  # (the most that still checks out: what fits is found by halving)
        mid = (lo + hi) // 2
        good, p, r = attempt(mid)
        if good:
            lo, best = mid, (p, r)
        else:
            hi = mid
    return best[0], best[1], [x["id"] for x in extra[:lo]]


@_budgeted(PRESET_BUDGET_S)
def preset_around(ac, plan, preset_loads):
    """(Mats) a preset on a leg with cargo already aboard (Trips: "aboard"/"through" loads): those stay; the preset's
    loads are added around them (an id clash renamed), dropping those that no longer fit (unplaced, then the heaviest
    while over the MZFW). Tried with the onboard cargo where it is and with it free to move (taken off at the stop and
    loaded again: "through" kept, "aboard" and "pin" dropped); the one keeping more of the preset wins, ties to staying.
    Returns (plan, check_plan's result, dropped preset ids)."""
    keep = [ld for ld in plan["loads"] if ld.get("aboard") or ld.get("through")]
    ids = {ld["id"] for ld in keep}
    extra = []
    for ld in preset_loads:
        ld = dict(ld)
        n = 2
        while ld["id"] in ids or any(y["id"] == ld["id"] for y in extra):
            ld["id"] = "%s-%d" % (str(ld["id"])[:9], n)
            n += 1
        extra.append(ld)

    def attempt(base):
        dropped = []
        p = model.clean_plan(ac, dict(plan, loads=base + extra))
        loads = p["loads"]
        r = check_plan(ac, p)
        out = [i for i in r["unplaced"] if i not in ids]
        if out:
            dropped += out
            loads = [ld for ld in loads if ld["id"] not in out]
        top = ac.mzfw - ac.dow_kg - sum(ld["kg"] for ld in loads if ld["id"] in ids)
        mine = sorted((ld for ld in loads if ld["id"] not in ids), key=lambda ld: -ld["kg"])
        while mine and sum(ld["kg"] for ld in mine) > top:
            dropped.append(mine.pop(0)["id"])
        loads = [ld for ld in loads if ld["id"] not in dropped]
        if dropped:
            p = model.clean_plan(ac, dict(plan, loads=loads))
            r = check_plan(ac, p)
        return p, r, dropped
    best = attempt(keep)
    movable = [ld for ld in keep if ld.get("through") and ld.get("aboard")]
    if movable and (best[2] or not best[1]["ok"]):
        free = [{k: v for k, v in ld.items() if k not in ("aboard", "pin")} if ld in movable else ld for ld in keep]
        other = attempt(free)
        kept = lambda t: (t[1]["ok"], sum(ld["kg"] for ld in t[0]["loads"] if ld["id"] not in ids))
        if kept(other) > kept(best):
            best = other
    return best


def fuel_issues(ac, plan, r):
    """(Mats) what the planned fuel does wrong with this load: over the MTOW, the take-off CG (PSX's) out of limits."""
    f = r.get("final") or {}
    if not f or r.get("unplaced"):
        return []
    out = []
    if f["tow_kg"] > ac.mtow:
        out.append("TAKE-OFF WEIGHT %s KG OVER THE MTOW %s KG" % (format(f["tow_kg"], ","), format(ac.mtow, ",")))
    cargo = [(next(ld["kg"] for ld in plan["loads"] if ld["id"] == i), c["arm"]) for i, c in r.get("placed", {}).items()]
    w, arm = balance.weigh_psx(ac, cargo, plan.get("fuel_planned") or 0)
    pct, (fwd, aft) = ac.pct_mac(arm), balance.limits(ac, "tow", w)
    if pct < fwd - 1e-9 or pct > aft + 1e-9:
        out.append("TAKE-OFF CG %.1f %% MAC %s OF THE LIMIT %.1f (ESTIMATED LIMITS)" % (
            pct, "FORWARD" if pct < fwd else "AFT", fwd if pct < fwd else aft))
    return out


def fuel_question(ac, plan, r):
    """(Mats) the fuel puts the aircraft over the MTOW or the take-off CG out of limits: the crew chooses -- change the
    load, change the fuel, or continue anyway (plan "fuel_ok": that fuel, accepted) -- and the plan can't be finished
    until then. Too little/much fuel for a safe loading order on the ground is a plan problem already (no 'anyway')."""
    issues = fuel_issues(ac, plan, r)
    if not issues:
        return
    fuel = [plan.get("fuel_remaining") or 0, plan.get("fuel_planned") or 0]
    if plan.get("fuel_ok") == fuel:
        r["warnings"].extend(x + " -- CREW CONTINUED ANYWAY" for x in issues)
        return
    r["ask_fuel"] = {"issues": issues, "fuel": fuel}
    r["problems"].append("CREW: " + "; ".join(issues) + " -- CHANGE THE LOAD OR THE FUEL, OR CONTINUE ANYWAY?")


def cg_cautions(ac, plan, r):
    """(Mats) the planned ZFW and take-off CGs near a limit of the envelope (take-off: estimated limits)."""
    out = []
    cargo = [(next(ld["kg"] for ld in plan["loads"] if ld["id"] == i), c["arm"]) for i, c in r.get("placed", {}).items()]
    if not cargo:
        return out
    for kind, fuel in (("zfw", 0), ("tow", plan.get("fuel_planned") or 0)):
        w, arm = balance.weigh_psx(ac, cargo, fuel)
        c = balance.near_limit(ac, kind, w, arm)
        if c:
            out.append(c + (" (ESTIMATED LIMITS)" if kind == "tow" else "") +
                       " -- AN OVERWEIGHT ULD COULD TAKE IT OUT OF LIMITS")
    return out


def stop_summary(ac, plan, r):
    """(Multi-stop) per intermediate stop: what comes off there, the through cargo in its way (rehandled: off and back
    on), and the aircraft left with only the through cargo. ([{stop, off, kg, rehandle, zfw_kg, zfw_pct, limits}],
    warnings)."""
    st = model.plan_stops(plan)
    if len(st) < 3:
        return [], []
    by = {ld["id"]: ld for ld in plan["loads"]}
    rank = model.stop_rank(plan)
    placed = r.get("placed") or {}
    doors = r.get("doors") or {}
    out, warn = [], []
    for k in range(1, len(st) - 1):
        # (through cargo already aboard -- not in the order -- that comes off here too)
        order = [i for i in r.get("order") or [] if i in placed]
        off = [i for i in [x for x in placed if x not in order] + order if rank[i] == k]
        stay = [i for i in placed if rank[i] > k]
        rehandle = set()
        for i in off:
            # by whichever of its doors has the least through cargo in the way
            best = None
            for d in placed[i].get("doors") or [doors.get(i)]:
                if d not in ("nose", "side", "FWD", "AFT"):
                    continue
                p = path(ac, {"cells": [tuple(x) for x in placed[i]["cells"]]}, d)
                ws = {j for j in stay if p & {tuple(x) for x in placed[j]["cells"]}}
                if best is None or len(ws) < len(best):
                    best = ws
            rehandle.update(best or ())
        w, arm = balance.weigh(ac, [(by[i]["kg"], placed[i]["arm"]) for i in stay], 0)
        lim = [round(x, 1) for x in balance.limits(ac, "zfw", w)]
        x = {"stop": st[k], "off": off, "kg": round(sum(by[i]["kg"] for i in off)), "rehandle": sorted(rehandle),
             "through": stay, "zfw_kg": round(w), "zfw_pct": round(ac.pct_mac(arm), 2), "limits": lim}
        out.append(x)
        if rehandle:
            warn.append("REHANDLING AT %s: %s IN THE WAY (OFF AND BACK ON)" % (st[k], " ".join(x["rehandle"])))
        if stay and balance.envelope_check(ac, "zfw", w, arm):
            warn.append("AFTER UNLOADING AT %s THE THROUGH CARGO ALONE GIVES ZFW CG %.1f %% MAC (LIMITS %.1f-%.1f): "
                        "THE NEXT LEG'S LOAD MUST BALANCE IT" % (st[k], x["zfw_pct"], lim[0], lim[1]))
    return out, warn


def find_unload_order(ac, plan, items, fuels, tiedown, base=(), jack=False):
    """(order or None, why not) -- an order to take these loads off ([{id, kg, arm, cells, door, late}]) in which
    nothing still aboard stands between a load and its door, and the aircraft stays safe on the ground at every step
    with these fuel loads (unloading the forward holds first is how a 747F sits on its tail). Last-on loads (perishables,
    mail, ...) first, safety permitting. base: cargo staying aboard throughout [(kg, arm)] (multi-stop)."""
    base = list(base)
    by = {it["id"]: it for it in items}
    before = {i: set() for i in by}                 # what must be off before it
    for i, it in by.items():
        p = path(ac, it, it["door"])
        for j, jt in by.items():
            if j != i and p & set(jt["cells"]):
                before[i].add(j)
    _, p = _check(ac, base + [(it["kg"], it["arm"]) for it in items], fuels, tiedown, jack)
    if p:
        return None, "AS IT STANDS: " + p
    t_end = _order_end(MAX_SECONDS)
    failed, nodes, order, deepest = set(), [0], [], [None, -1]

    def go(gone):
        if len(gone) == len(items):
            return True
        if gone in failed or nodes[0] > MAX_NODES or time.monotonic() > t_end:
            return False
        nodes[0] += 1
        rest = [x for x in by if x not in gone]
        scored = []
        for i in rest:
            if not before[i] <= gone:
                continue
            cargo = base + [(by[x]["kg"], by[x]["arm"]) for x in rest if x != i]
            margin, p = _check(ac, cargo, fuels, tiedown, jack)
            if p:
                if len(gone) > deepest[1]:
                    deepest[0], deepest[1] = "AFTER %d OFF, TAKING %s OFF: %s" % (len(gone), i, p), len(gone)
                continue
            scored.append((not by[i].get("late", False), round(margin, 1), i))
        scored.sort()
        for _, _, i in scored:
            order.append(i)
            if go(gone | {i}):
                return True
            order.pop()
        failed.add(gone)
        return False

    if go(frozenset()):
        return list(order), None
    return None, deepest[0] or "THE LOADS BLOCK EACH OTHER"


REARRANGE_S = 20.0                  # the most a rearrangement may search
REARRANGE_MODES = ("fwd", "aft")


def rearrange(ac, plan, mode, budget_s=REARRANGE_S):
    """(Mats) the same loads placed for a very forward ("fwd") or very aft ("aft") ZFW CG -- as near the limit as still
    checks out, safe on the ground all through loading. Every load is pinned where it ends up (cargo already aboard
    stays where it is). (plan, result) or (None, why not)."""
    from frankencargo.engine import fit
    t_end = time.monotonic() + budget_s
    free = [{k: v for k, v in ld.items() if k != "pin"} if not ld.get("aboard") else ld for ld in plan["loads"]]
    w = ac.dow_kg + sum(ld["kg"] for ld in plan["loads"])
    lo, hi = balance.limits(ac, "zfw", min(w, ac.mzfw))
    steps = (0.3, 0.6, 1.0, 1.5, 2.5, 3.5, 5.0, 6.5, 8.0)
    targets = [lo + s for s in steps] if mode == "fwd" else [hi - s for s in steps]
    rank = model.stop_rank(plan)
    tried = set()
    last_why = "NO ARRANGEMENT FOUND"
    for t in targets:
        if time.monotonic() > t_end:
            last_why = "NO ARRANGEMENT FOUND IN TIME"
            break
        f = fit.fit(ac, free, rank, target_pct=t)
        if f["unplaced"]:
            continue
        pinned = [dict(ld, pin="+".join(f["placed"][ld["id"]]["positions"])) for ld in free]
        sig = tuple(sorted((ld["id"], ld["pin"]) for ld in pinned))
        if sig in tried:
            continue
        tried.add(sig)
        p2 = dict(plan, loads=pinned)
        r = check_plan(ac, p2)
        if r["ok"]:
            return p2, r
        last_why = (r["problems"] or ["DOESN'T CHECK OUT"])[0]
    return None, last_why
