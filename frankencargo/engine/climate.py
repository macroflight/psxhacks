"""Temperatures the cargo needs, per compartment (Mats): the main deck's forward and aft zones, the lower forward
hold, the lower aft hold with the bulk -- and the aft cargo heat switch. From the loads' codes: live animals want it
warm, perishables and the cool chain cool, the rest normal; both in one compartment is a conflict."""
from frankencargo.engine import model

COMPARTMENTS = ("MAIN DECK FWD", "MAIN DECK AFT", "LOWER FWD HOLD", "LOWER AFT HOLD")
MAIN_SPLIT_ARM = 1300           # the main deck's two temperature zones: forward of about the wing's middle, and aft
WARM = ("AVI",)
COOL = ("PER", "PES", "COL")
NAMES = {"AVI": "LIVE ANIMALS", "PER": "PERISHABLES", "PES": "FISH/SEAFOOD", "COL": "COOL CHAIN"}


def compartment(placement):
    deck = placement["deck"]
    if deck == "main":
        return "MAIN DECK FWD" if placement["arm"] < MAIN_SPLIT_ARM else "MAIN DECK AFT"
    return "LOWER FWD HOLD" if deck == "FWD" else "LOWER AFT HOLD"


def requirements(plan, result):
    """{"compartments": {name: {"temp": LOW|NORMAL|HIGH, "why": [...], "conflict": bool}}, "aft_cargo_heat": ON|OFF|
    AS REQUIRED, "lines": [printer/loadsheet lines]}."""
    by = {ld["id"]: ld for ld in plan["loads"]}
    found = {c: {"warm": [], "cool": []} for c in COMPARTMENTS}
    for i, c in (result.get("placed") or {}).items():
        code = by[i]["code"] if i in by else None
        if code in WARM:
            found[compartment(c)]["warm"].append(i)
        elif code in COOL:
            found[compartment(c)]["cool"].append(i)
    out, lines = {}, []
    for c in COMPARTMENTS:
        w, k = found[c]["warm"], found[c]["cool"]
        temp = "HIGH" if w else ("LOW" if k else "NORMAL")
        why = ([NAMES["AVI"] + " " + " ".join(w)] if w else []) + \
              (["%s %s" % ("PERISHABLES/COOL CHAIN", " ".join(k))] if k else [])
        out[c] = {"temp": temp, "why": why, "conflict": bool(w and k)}
        if temp != "NORMAL" or w and k:
            lines.append("%s TEMP %s (%s)%s" % (c, temp, "; ".join(why), " -- CONFLICT" if w and k else ""))
    aft = found["LOWER AFT HOLD"]
    heat = "ON" if aft["warm"] else ("OFF" if aft["cool"] else "AS REQUIRED")
    lines.append("AFT CARGO HEAT %s" % heat)
    return {"compartments": out, "aft_cargo_heat": heat, "lines": lines}
