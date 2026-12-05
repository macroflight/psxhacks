// frankencargo: the 747-400F load planner (frankencargo's Cargo page script, frankencargo/web.py serves it). The plan is shared by every page of the sim: changes are
// saved with the version this page has (409: someone else changed it -- reloaded), and the page re-fetches every 3 s.
(function () {
  "use strict";
  var CFG = JSON.parse(document.getElementById("cg-config").textContent);
  var S = CFG.state, L = null, draft = null, selected = null, saveTimer = null, saving = false, dirty = false;
  var COLORS = {GEN: "#cfd8e3", RMD: "#f3c5c0", MACH: "#c9daf2", TEXT: "#f6dfb0", PER: "#cdeccd", AVI: "#e6d3f1",
                VAL: "#f7e98f", HEA: "#b9c9e8", DG: "#f2b8b8", MAIL: "#d8eef0", COL: "#d4f0f7", PES: "#bcdcf2"};
  var $ = function (id) { return document.getElementById(id); };
  var NS = "http://www.w3.org/2000/svg";

  function el(tag, attrs, text) {
    var e = document.createElementNS(NS, tag);
    for (var k in attrs) e.setAttribute(k, attrs[k]);
    if (text != null) e.textContent = text;
    return e;
  }
  function h(tag, attrs, text) {
    var e = document.createElement(tag);
    for (var k in attrs || {}) {
      if (k === "class") e.className = attrs[k]; else e.setAttribute(k, attrs[k]);
    }
    if (text != null) e.textContent = text;
    return e;
  }
  function editable() { return S.sim.usable && !S.sim.readonly && S.status === "draft"; }
  function clone(x) { return JSON.parse(JSON.stringify(x)); }
  function fmt(n) { return n == null ? "" : Math.round(n).toLocaleString("en-US"); }
  // (Mats) weights shown in kg or lb: the plan's own setting, else PSX's (the server works it out: S.unit); kept in kg
  var LB = 2.20462;
  function UNIT() { return (S && S.unit) || "kg"; }
  function wv(kg) { return UNIT() === "lb" ? kg * LB : kg; }
  function Wn(kg) { return fmt(wv(kg)); }
  function W(kg) { return Wn(kg) + " " + UNIT(); }
  function msg(text) { var m = $("cg-msg"); m.textContent = text || ""; m.hidden = !text; }

  function request(method, path, body) {
    return fetch(CFG.base + path, {method: method, credentials: "same-origin",
      headers: body ? {"Content-Type": "application/json"} : {}, body: body ? JSON.stringify(body) : undefined})
      .then(function (r) {
        if (r.ok) return r.json();
        if (r.status === 503) location.reload();          // (frankencargo: an election: this page shows it)
        return r.text().then(function (t) { var e = new Error(t || r.statusText); e.status = r.status; throw e; });
      });
  }

  // -- floor plan ------------------------------------------------------------------------------------------------
  var X0 = 120, SC = 0.6;
  function sx(arm) { return 30 + (arm - X0) * SC; }
  function posRects() {
    var r = {};
    var main = L.decks.main;
    main.rows.forEach(function (row, k) {
      // (rows closer together than a pallet's length -- A1/A2 -- get half the gap to each neighbour, not 63 in: A1 hid
      // the start of A2's id)
      var prev = main.rows[k - 1], next = main.rows[k + 1];
      var a = Math.min(63, prev ? (row.arm - prev.arm) / 2 : 63), b = Math.min(63, next ? (next.arm - row.arm) / 2 : 63);
      var x = sx(row.arm - a), w = (a + b) * SC - 3;
      if (row.single) r[row.positions.C] = {x: x, y: 40, w: w, h: 150};
      else { r[row.positions.R] = {x: x, y: 40, w: w, h: 73}; r[row.positions.L] = {x: x, y: 117, w: w, h: 73}; }
    });
    ["FWD", "AFT"].forEach(function (hold) {
      L.decks[hold].rows.forEach(function (row) {
        var len = row.ake ? 61 : 96, x = sx(row.arm - len / 2), w = len * SC - 3;   // (an LD-1/AKE row: 60.4 in long)
        if (row.ake) { r[row.positions.R] = {x: x, y: 250, w: w, h: 34}; r[row.positions.L] = {x: x, y: 288, w: w, h: 34}; }
        else r[row.positions.C] = {x: x, y: 250, w: w, h: 72};
      });
    });
    // the bulk hold from just aft of the aft hold's last row, about its centroid (its door, STA 2007, at its forward end:
    // Boeing's cargo door arrangement)
    var b = L.decks.BULK.rows[0], aft = L.decks.AFT.rows[L.decks.AFT.rows.length - 1],
        b0 = aft.arm + (aft.ake ? 61 : 96) / 2 + 2;
    r[b.positions.C] = {x: sx(b0), y: 250, w: 2 * (b.arm - b0) * SC, h: 72};
    return r;
  }

  // multi-stop: the route's airports, origin first ("ESSA-PANC-RJAA"), and each load's stop (where it comes off)
  var STOP_COLORS = ["#e8590c", "#1971c2", "#2f9e44", "#ae3ec9"];
  function stops() {
    if (draft && draft.stops) return draft.stops.slice();       // (a Planned Flight's: [DEP, ARR, later stops / REMAIN])
    var parts = String(draft.route || "").toUpperCase().replace(/\s/g, "").split("-");
    if (parts.length < 2 || !parts.every(function (x) { return /^[A-Z0-9]{3,4}$/.test(x); })) return [];
    return parts.slice(0, 5);
  }
  // (Planned Flights) a load's destination is a stop's index (ARR, 1, the default); an airport visited twice gets its leg
  function destIdx(ld) { return typeof ld.dest === "number" ? ld.dest : 1; }
  function stopLabel(k) {
    var st = stops();
    if (st[k] === "REMAIN") return "REMAINS ON THE AIRCRAFT";
    var leg = (draft.leg_no || 1) + k - 1;                      // (the Trip leg that ends there)
    return (st[k] || "") + (k > 1 && st.filter(function (x) { return x === st[k]; }).length > 1 ? " (LEG " + leg + ")" : "");
  }
  function destOf(ld) {
    var st = stops();
    if (draft && draft.stops) return stopLabel(destIdx(ld));
    return ld.dest && st.indexOf(ld.dest) > 0 ? ld.dest : (st[st.length - 1] || "");
  }
  function multiStop() {
    // bands, legend and the Off at column: an old multi-stop route, or a flight with cargo going on beyond ARR
    return draft && draft.stops ? draft.loads.some(function (ld) { return destIdx(ld) > 1; }) : stops().length > 2;
  }
  function stopIndexOf(ld) { return draft && draft.stops ? destIdx(ld) : stops().indexOf(destOf(ld)); }

  // -- moving ULDs (Mats): where each one on a loader is now, between refreshes ------------------------------------
  // each moving ULD keeps where it's shown between refreshes (shown: job key -> fraction), so a refresh -- whose figure
  // is from the loader's last step, often a little behind -- never moves it back; it only sets the pace to arrive
  // when the loader says
  var ANIM = {items: [], shown: {}};
  window.CG_ANIM = ANIM;                          // (for tests)
  function lerp(a, b, f) { return a + (b - a) * Math.max(0, Math.min(1, f)); }
  function animPose(it, f) {
    // f: 0 outside the aircraft ... 1 in its position (out: the other way round); the centre, size and rotation
    var T = it.T, cx = T.x + T.w / 2, cy = T.y + T.h / 2;
    if (it.door === "side") {
      // through the main deck cargo door (LH, the plan's lower edge): a load no longer than the door is wide comes in
      // sideways as it will lie (a 125 in pallet lengthwise) and rolls along its lane -- no turning; a longer one
      // (a 20 ft PGA) comes in end first and is turned in the middle of the doorway, the widest place
      var sd = L.decks.main.rows[L.decks.main.door_row], dx = sx(sd.arm - 63) + 63 * SC;
      if (!it.turns) {
        if (f < 0.25) return {x: dx, y: lerp(193 + T.h / 2 + 2, 193 - T.h / 2 - 1, f / 0.25), rot: 0, w: T.w, h: T.h};
        if (f < 0.4) return {x: dx, y: lerp(193 - T.h / 2 - 1, cy, (f - 0.25) / 0.15), rot: 0, w: T.w, h: T.h};
        return {x: lerp(dx, cx, (f - 0.4) / 0.6), y: cy, rot: 0, w: T.w, h: T.h};
      }
      var yin = Math.max(115, 193 - T.w / 2 - 1);
      if (f < 0.25) return {x: dx, y: lerp(193 + T.w / 2 + 2, yin, f / 0.25), rot: 90, w: T.w, h: T.h};
      // (turned biased the way it's going: the door row and the next row that way -- sequence.path's sweep; Mats:
      // it mustn't be drawn through the row behind it) at every angle its trailing edge stays on the door row's edge
      var sgn = cx < dx ? -1 : 1, edge = 63 * SC - 1;
      function turnX(rot) {
        var a = rot * Math.PI / 180, hx = T.w / 2 * Math.abs(Math.cos(a)) + T.h / 2 * Math.abs(Math.sin(a));
        return sgn < 0 ? Math.min(dx, dx + edge - hx) : Math.max(dx, dx - edge + hx);
      }
      var tx = turnX(0);
      if (f < 0.4) { var rr = lerp(90, 0, (f - 0.25) / 0.15);
                     return {x: turnX(rr), y: lerp(yin, 115, (f - 0.25) / 0.15), rot: rr, w: T.w, h: T.h}; }
      if (f < 0.55) return {x: tx, y: lerp(115, cy, (f - 0.4) / 0.15), rot: 0, w: T.w, h: T.h};
      return {x: lerp(tx, cx, (f - 0.55) / 0.45), y: cy, rot: 0, w: T.w, h: T.h};
    }
    if (it.door === "nose") return {x: lerp(14 - T.w / 2, cx, f), y: cy, rot: 0, w: T.w, h: T.h};
    var deck = L.decks[it.door], row = deck.rows[deck.door_row];
    var hx = sx(row.arm);                         // (the door's middle, at its row)
    if (f < 0.35) return {x: hx, y: lerp(246 - 26, cy, f / 0.35), rot: 0, w: T.w, h: T.h};
    return {x: lerp(hx, cx, (f - 0.35) / 0.65), y: cy, rot: 0, w: T.w, h: T.h};
  }
  // (Mats) what the ULD on a door's job and that door's loader are doing, by how far the move has got -- the same stages
  // as the moving outline (animPose): {uld, loader}
  function movePhase(d, x, pl) {
    if (x.stage === "untie") return null;
    var sh = ANIM.shown[d + ":" + x.job + ":" + x.dir];
    var f = sh ? sh.f : x.job_frac;
    if (f == null) return null;
    var to = pl ? pl.positions[0] + (pl.positions.length > 1 ? "+" : "") : "?";
    var inside = d === "side" ? 0.25 : (d === "nose" ? 0.2 : 0.35);
    var it = ANIM.items.filter(function (a) { return a.key === d + ":" + x.job + ":" + x.dir; })[0];
    var turn = d === "side" && it && it.turns ? 0.4 : inside;              // (only a load longer than the door turns)
    if (x.next && x.dir === "in" && f >= inside) return {uld: f < turn ? "TURNING" : "INSIDE \u2192 " + to,
                                                         loader: "LOADER UP, NEXT READY"};
    if (x.dir === "out") {
      if (f < 1 - turn) return {uld: "TO THE DOOR", loader: "LOADER UP AT THE DOOR"};
      if (f < 1 - inside) return {uld: "TURNING", loader: "LOADER UP AT THE DOOR"};
      return {uld: "ON THE LOADER", loader: "LOADER LOWERING"};
    }
    if (f < inside) return {uld: "ON THE LOADER", loader: "LOADER RAISING"};
    if (f < turn) return {uld: "TURNING", loader: "LOADER LOWERING"};
    return {uld: "INSIDE \u2192 " + to, loader: "LOADER LOWERING"};
  }

  function animate() {
    drawAnim();
    window.requestAnimationFrame(animate);
  }
  function drawAnim() {
    var g = document.getElementById("cg-anim");
    if (g && ANIM.items.length) {
      var now = Date.now();
      g.innerHTML = "";
      ANIM.items.forEach(function (it) {
        var f = Math.min(1, it.f0 + it.r * (now - it.t0));
        ANIM.shown[it.key] = {f: f, r: it.r, t: now};
        var p = animPose(it, it.dir === "out" ? 1 - f : f);
        var r = el("rect", {x: p.x - p.w / 2, y: p.y - p.h / 2, width: p.w, height: p.h, rx: 3, "class": "moving",
                            transform: "rotate(" + p.rot.toFixed(1) + " " + p.x.toFixed(1) + " " + p.y.toFixed(1) + ")"});
        g.appendChild(r);
        g.appendChild(el("text", {x: p.x, y: p.y + 4, "text-anchor": "middle", "class": "moving-label"}, it.id));
      });
    } else if (g && g.firstChild) g.innerHTML = "";
  }
  window.requestAnimationFrame(animate);

  // (Mats) a ULD's own size at the plan's scale (SC px per inch both ways), centred in its place (box), turned the way it
  // fits: lengthwise on the main deck, across in the lower holds; bulk cargo has no size: its place's
  function footprint(ld, box) {
    if (!ld.l || !ld.w) return box;
    var a = ld.l * SC, b = ld.w * SC;
    var along = (box.w >= box.h) === (a >= b);          // (its long side the way its place's is long)
    var w = along ? a : b, hh = along ? b : a;
    return {x: box.x + (box.w - w) / 2, y: box.y + (box.h - hh) / 2, w: w, h: hh};
  }

  function drawPlan() {
    var R = posRects(), svg = el("svg", {viewBox: "0 0 1380 345"});
    svg.appendChild(el("text", {x: 30, y: 20, "class": "deck-title"}, "MAIN DECK · 30 POSITIONS"));
    svg.appendChild(el("text", {x: 30, y: 240, "class": "deck-title"}, "LOWER DECK · FWD HOLD, AFT HOLD, BULK"));
    Object.keys(R).forEach(function (name) {
      var p = R[name], g = el("rect", {x: p.x, y: p.y, width: p.w, height: p.h, "class": "pos"});
      g.addEventListener("click", function () { clickPosition(name); });
      g.appendChild(el("title", {}, name + " · max " + W(L.positions[name].max_kg) + " · height " +
                                     L.positions[name].height + " in"));
      svg.appendChild(g);
      svg.appendChild(el("text", {x: p.x + 3, y: p.y + 12, "class": "pos-label"}, name));
    });
    // doors: nose (left), side (main deck aft LH), lower deck doors and bulk on the right side (above)
    svg.appendChild(el("path", {d: "M 26 45 Q 6 115 26 185", "class": "door", "data-door": "nose"}));
    svg.appendChild(el("text", {x: 2, y: 205, "class": "door-label", "data-door-label": "nose"}, "NOSE DOOR"));
    var sd = L.decks.main.rows[L.decks.main.door_row], sdx = sx(sd.arm - 63);
    svg.appendChild(el("line", {x1: sdx, y1: 193, x2: sdx + 126 * SC, y2: 193, "class": "door", "data-door": "side"}));
    svg.appendChild(el("text", {x: sdx, y: 205, "class": "door-label", "data-door-label": "side"}, "MAIN DECK CARGO DOOR · LH"));
    // (Mats) entry door L1: the crew's and loadmaster's way in, main deck forward LH (position approximate, ~42 in wide)
    var l1x = sx(L1_ARM - 21), l1 = el("line", {x1: l1x, y1: 193, x2: l1x + 42 * SC, y2: 193, "class": "door", "data-door": "L1"});
    l1.appendChild(el("title", {}, "Entry door L1 (crew, loadmaster) -- position approximate"));
    svg.appendChild(l1);
    svg.appendChild(el("text", {x: l1x, y: 216, "class": "door-label", "data-door-label": "L1"}, "ENTRY L1"));
    // (Mats's photos) the steep ladder to the upper deck just aft of L1: its foot close to the LH fuselage side (room
    // for the largest ULDs beside it), running straight up inboard (not fore or aft) to the hatch, at about STA 490 (the STA 500 placard beside it) -- in plan a slanted
    // strip; raised -- folded up out of the way -- while main deck ULDs must pass it, drawn dashed then
    var lad = (S.live && S.live.ladder) || "down", lg = el("g", {"class": "ladder ladder-" + lad});
    var fx = sx(LADDER_FOOT), fy = 186, tx = sx(LADDER_TOP), ty = 146, dx = tx - fx, dy = ty - fy,
        n = Math.sqrt(dx * dx + dy * dy), px = -dy / n * 8, py = dx / n * 8;   // (~26 in wide)
    lg.appendChild(el("polygon", {points: [fx + px, fy + py, tx + px, ty + py, tx - px, ty - py, fx - px, fy - py].join(" "),
                                  "class": "ladder-rails"}));
    for (var k = 1; k < 6; k++) {
      var cx = fx + dx * k / 6, cy = fy + dy * k / 6;
      lg.appendChild(el("line", {x1: cx + px, y1: cy + py, x2: cx - px, y2: cy - py, "class": "ladder-rung"}));
    }
    lg.appendChild(el("title", {}, lad === "up" ? "Upper deck ladder RAISED: ULDs must pass it -- nobody between " +
      "the upper and main decks" : "Upper deck ladder DOWN: access between the flight deck and the main deck"));
    svg.appendChild(lg);
    // (below the deck, beside the door labels: on the plan it covered CL's id)
    svg.appendChild(el("text", {x: fx, y: 203, "text-anchor": "middle", "class": "ladder-label ladder-" + lad},
                       lad === "up" ? "LADDER UP" : "LADDER"));
    [["FWD", "FWD CARGO DOOR · RH"], ["AFT", "AFT CARGO DOOR · RH"], ["BULK", "BULK · RH"]].forEach(function (d) {
      var deck = L.decks[d[0]], row = deck.rows[deck.door_row],
          half = d[0] === "BULK" ? ((L.bulk_door || {}).width || 48) / 2 : ((L.lower_door || {}).width || 104) / 2;
      var x = sx((d[0] === "BULK" && (L.bulk_door || {}).arm ? L.bulk_door.arm : row.arm) - half);
      svg.appendChild(el("line", {x1: x, y1: 246, x2: x + 2 * half * SC, y2: 246, "class": "door", "data-door": d[0]}));
      // (the aft door is just forward of the bulk door: its label runs forward from the door's aft end, not over BULK's)
      svg.appendChild(el("text", d[0] === "AFT" ? {x: x + 2 * half * SC, y: 342, "text-anchor": "end", "class": "door-label", "data-door-label": d[0]}
                                                : {x: x, y: 342, "class": "door-label", "data-door-label": d[0]}, d[1]));
    });
    // loads (while loading: each one's state -- to come, in transit, securing, secured, offloading, missing)
    var placed = (S.result && S.result.placed) || {};
    var live = S.live, stateOf = {}, label = {waiting: "", transit: " ▸ IN TRANSIT", securing: " · SECURING",
                                              secured: "", offloading: " ◂ OFF", missing: " ✕"};
    if (live && live.unload) {
      // unloading: aboard (solid), untying (amber outline), coming off (red), off (gone: dashed)
      Object.keys(placed).forEach(function (id) { stateOf[id] = "missing"; });
      live.aboard.forEach(function (id) { stateOf[id] = "secured"; });
      (live.untying || []).forEach(function (id) { stateOf[id] = "securing"; });
      Object.keys(live.doors).forEach(function (d) { if (live.doors[d].job) stateOf[live.doors[d].job] = "offloading"; });
      label = {secured: "", securing: " · UNTYING", offloading: " ◂ OFF", missing: " · OFF"};
    } else if (live) {
      Object.keys(placed).forEach(function (id) { stateOf[id] = "waiting"; });
      live.aboard.forEach(function (id) { stateOf[id] = "secured"; });
      live.missing.concat(live.offloaded).forEach(function (id) { stateOf[id] = "missing"; });
      Object.keys(live.securing || {}).forEach(function (id) { stateOf[id] = "securing"; });
      Object.keys(live.doors).forEach(function (d) {
        var x = live.doors[d];
        if (x.job) stateOf[x.job] = x.dir === "out" ? "offloading" : "transit";
      });
    }
    lastStateOf = stateOf;
    var byId = {};
    draft.loads.forEach(function (ld) { byId[ld.id] = ld; });
    Object.keys(placed).forEach(function (id) {
      var ld = byId[id];
      if (!ld) return;
      var ps = placed[id].positions.map(function (n) { return R[n]; }).filter(Boolean);
      if (!ps.length) return;
      var x1 = Math.min.apply(null, ps.map(function (p) { return p.x; })),
          y1 = Math.min.apply(null, ps.map(function (p) { return p.y; })),
          x2 = Math.max.apply(null, ps.map(function (p) { return p.x + p.w; })),
          y2 = Math.max.apply(null, ps.map(function (p) { return p.y + p.h; }));
      var ls = stateOf[id] || "";
      var half = y2 - y1 < 50;           // (the AKE row's 43L/43R: the load covers the whole cell, two lines in it)
      var r = el("rect", {x: x1 + 2, y: half ? y1 + 1 : y1 + 14, width: x2 - x1 - 4, height: half ? y2 - y1 - 2 : y2 - y1 - 16, rx: 3,
                          fill: COLORS[ld.code] || COLORS.GEN, "class": "load " + ls + (selected === id ? " sel" : "")});
      var multi = multiStop(), dst = destOf(ld);
      r.appendChild(el("title", {}, id + " · " + ld.desc + " · " + W(ld.kg) + " · " +
                                   placed[id].positions.join("+") + (ld.dg ? " · " + ld.dg : "") +
                                   (multi ? " · OFF AT " + dst : "")));
      // (Mats) a click opens the ULD's card (where it is, what's in it, what can be done); while one is being moved
      // to another position, a click on another load picks that one instead
      r.addEventListener("click", function (ev) { ev.stopPropagation(); if (selected && editable()) select(id); else openUld(id); });
      svg.appendChild(r);
      if (ld.l && ld.w && ls !== "missing") {
        // (Mats) a faint outline of the ULD's own size where it stands
        var fp = footprint(ld, {x: x1 + 2, y: y1 + 2, w: x2 - x1 - 4, h: y2 - y1 - 4});
        svg.appendChild(el("rect", {x: fp.x, y: fp.y, width: fp.w, height: fp.h, rx: 2, "class": "footprint"}));
      }
      if (multi) {
        // (multi-stop) a band in the colour of the stop it comes off at
        var band = el("rect", {x: x1 + 2, y: half ? y1 + 1 : y1 + 14, width: x2 - x1 - 4, height: 5,
                               fill: STOP_COLORS[(stopIndexOf(ld) - 1) % STOP_COLORS.length], "class": "stopband"});
        band.appendChild(el("title", {}, id + " OFF AT " + dst));
        svg.appendChild(band);
      }
      var tag = id + (ld.dg ? " ⚠" : "") + (x2 - x1 < 90 ? (label[ls] || "").split(" ").slice(0, 2).join(" ") : (label[ls] || "")) +
        (ld.aboard && !live ? " ·A" : "");
      if (half) {
        svg.appendChild(el("text", {x: x1 + 5, y: y1 + 14, "class": "load-label"}, id + (ld.dg ? " ⚠" : "")));
        svg.appendChild(el("text", {x: x1 + 5, y: y2 - 5, "class": "load-kg"}, Wn(ld.kg)));
      } else {
        svg.appendChild(el("text", {x: x1 + 5, y: y1 + 28, "class": "load-label"}, tag));
        svg.appendChild(el("text", {x: x1 + 5, y: y2 - 6, "class": "load-kg"}, Wn(ld.kg)));
      }
      if (live) {
        // (Mats) a tie-down team at work here -- strapping down, or (unloading) taking the straps off -- or waiting for one
        var sec = (live.securing || {})[id], unt = (live.untying || []).indexOf(id) >= 0;
        // (Mats) the ground crew back to fix a finding of the crew's inspection: shown while they're at it
        var fixing = ((live.inspection || {}).findings || []).some(function (f) {
          return f.id === id && f.state === "fixing" && (f.since == null || f.since <= live.t); });
        if (fixing) { sec = "working"; }
        if (sec || unt) {
          var busy = unt || sec === "working", g = el("g", {"class": "team" + (busy ? "" : " wait")});
          g.appendChild(el("circle", {cx: x2 - 12, cy: (half ? y1 : y1 + 14) + 11, r: 9}));
          g.appendChild(el("text", {x: x2 - 12, y: (half ? y1 : y1 + 14) + 15, "text-anchor": "middle"}, "⚒"));
          g.appendChild(el("title", {}, busy ? (fixing ? "GROUND CREW FIXING " : unt ? "TIE-DOWN TEAM TAKING THE STRAPS OFF " :
                                                "TIE-DOWN TEAM STRAPPING DOWN ") + id :
                                               id + " WAITS FOR A TIE-DOWN TEAM"));
          svg.appendChild(g);
        }
      }
    });
    var legendEnd = 0;                 // (the state legend's right end, on the row between the decks)
    if (live && live.ground) {
      // (Mats) a gauge above the main deck: the CG range allowed on the ground at this weight as a bar, the CG now
      // (with the fuel on board) as a pointer on it
      var gr = live.ground, yb = 31, rows = L.decks.main.rows;
      var x0 = sx(rows[0].arm - 63), x9 = sx(rows[rows.length - 1].arm + 63);
      svg.appendChild(el("line", {x1: x0, y1: yb, x2: x9, y2: yb, "class": "cg-track"}));
      var xf = Math.max(x0, sx(gr.fwd_arm)), xa = gr.strut ? x9 : Math.min(x9, sx(gr.aft_arm));
      svg.appendChild(el("line", {x1: xf, y1: yb, x2: xa, y2: yb, "class": "cg-range"}));
      svg.appendChild(el("text", {x: xf - 3, y: yb + 3, "text-anchor": "end", "class": "cg-limit-label"}, "FWD " + gr.fwd_pct + "%"));
      svg.appendChild(el("text", {x: xa + 3, y: yb + 3, "class": "cg-limit-label"}, gr.strut ? "AFT (STRUT FITTED)" : "AFT " + gr.aft_pct + "%"));
      var cx = Math.max(x0, Math.min(x9, sx(gr.arm))), ok = gr.arm >= gr.fwd_arm && (gr.strut || gr.arm <= gr.aft_arm);
      svg.appendChild(el("path", {d: "M" + (cx - 7) + " " + (yb - 12) + " L" + (cx + 7) + " " + (yb - 12) + " L" + cx + " " + (yb - 1) + " Z",
                                  "class": "cg-now-mark" + (ok ? "" : " bad")}));
      svg.appendChild(el("text", {x: cx, y: yb - 15, "text-anchor": "middle", "class": "cg-now-label" + (ok ? "" : " bad")},
                         "CG " + gr.pct + "%"));
      // (Mats) the weights now beside it: gross, zero fuel, fuel on board
      svg.appendChild(el("text", {x: x9, y: yb - 15, "text-anchor": "end", "class": "cg-weights-label"},
                         "GW " + W(gr.weight).toUpperCase() + " · ZFW " + W(gr.weight - gr.fuel).toUpperCase() +
                         " · FUEL " + W(gr.fuel).toUpperCase()));
    }
    // (Mats) every ULD on its way in or out: a dashed outline moving along its path (animate())
    ANIM.items = [];
    var now = Date.now(), keep = {};
    if (live && live.phase !== "done") {
      Object.keys(live.doors).forEach(function (d) {
        var x = live.doors[d];
        if (!x.job || x.job_frac == null || !placed[x.job]) return;
        var ps = placed[x.job].positions.map(function (n) { return R[n]; }).filter(Boolean);
        if (!ps.length) return;
        var x1 = Math.min.apply(null, ps.map(function (p) { return p.x; })),
            y1 = Math.min.apply(null, ps.map(function (p) { return p.y; })),
            x2 = Math.max.apply(null, ps.map(function (p) { return p.x + p.w; })),
            y2 = Math.max.apply(null, ps.map(function (p) { return p.y + p.h; }));
        var key = d + ":" + x.job + ":" + x.dir, was = ANIM.shown[key];
        keep[key] = true;
        // (Mats: the long roll forward wasn't smooth) the pace eases towards the loader's -- whose figure is up to a
        // second old at every refresh -- instead of jumping to it; and it never goes back
        var fNow = was ? Math.min(1, was.f + was.r * (now - was.t)) : x.job_frac;
        var f0 = Math.max(fNow, x.job_frac), left = Math.max(0.2, x.job_left_s || 0) * 1000;
        var target = (1 - f0) / left, rate = was ? was.r + (target - was.r) * 0.25 : target;
        // (Mats) the ULD's own size, at the plan's scale (SC px per inch both ways), turned the way it fits its place:
        // lengthwise on the main deck, across in the lower holds; bulk cargo has none: its place's
        var T = footprint(byId[x.job] || {}, {x: x1 + 2, y: y1 + 2, w: x2 - x1 - 4, h: y2 - y1 - 4});
        ANIM.items.push({id: x.job, dir: x.dir, door: d, key: key, T: T,
                         turns: d === "side" && T.w > ((L.side_door || {}).width || 134) * SC + 1,
                         f0: f0, t0: now, r: x.broken_s != null ? 0 : rate});
      });
    }
    Object.keys(ANIM.shown).forEach(function (k) { if (!keep[k]) delete ANIM.shown[k]; });
    svg.appendChild(el("g", {id: "cg-anim"}));
    if (live && live.phase !== "done") {
      // the ramp: what's on each door's loader and what waits beside the aircraft for its turn, in order
      var doorsUsed = ["nose", "side", "FWD", "AFT", "BULK"].filter(function (d) { return live.doors[d]; });
      var y0 = 362;
      svg.appendChild(el("text", {x: 30, y: y0, "class": "deck-title"}, live.unload ?
        "ON THE RAMP · LOADERS AND WHAT COMES OFF NEXT" : "ON THE RAMP · LOADERS AND ULDS WAITING THEIR TURN"));
      doorsUsed.forEach(function (d, k) {
        var x = live.doors[d], y = y0 + 12 + k * 40;
        var ph = x.job ? movePhase(d, x, placed[x.job]) : null;
        svg.appendChild(el("text", {x: 30, y: y + 15, "class": "pos-label"}, DOORS[d]));
        svg.appendChild(el("text", {x: 30, y: y + 28, "class": "pos-label"},
          x.state === "open" ? (ph && ph.loader ? ph.loader : (x.loader ? "LOADER IN POSITION" : "LOADER DRIVING UP")) :
          "DOOR " + x.state.toUpperCase()));
        var cx = 190;
        function box(id, cls, note) {
          var ld = byId[id] || {};
          svg.appendChild(el("rect", {x: cx, y: y, width: 70, height: 32, rx: 3, fill: COLORS[ld.code] || COLORS.GEN,
                                      "class": "load " + cls}));
          svg.appendChild(el("text", {x: cx + 4, y: y + 13, "class": "load-label"}, id + (ld.dg ? " ⚠" : "")));
          svg.appendChild(el("text", {x: cx + 4, y: y + 27, "class": "load-kg"}, note || Wn(ld.kg)));
          cx += 76;
        }
        if (x.job) {
          box(x.job, x.dir === "out" ? "offloading" : "transit",
              x.dir === "out" && x.stage === "untie" ? "UNTYING" : (ph ? ph.uld : (x.dir === "out" ? "COMING OFF" : "ON THE LOADER")));
          cx += 14;
        }
        if (x.next) {
          // (Mats) the loader has brought the next one up already: it waits at the door until the one before is in place
          box(x.next, "transit", "ON THE LOADER");
          cx += 14;
        }
        var q = x.queue.filter(function (i) { return live.offloaded.indexOf(i) < 0; });
        var seenQ = {};
        q.slice(0, 12).forEach(function (i) {
          var rh = (live.rehandle || []).indexOf(i) >= 0, again = seenQ[i];
          seenQ[i] = true;
          if (live.unload) box(i, "", (live.holds || []).indexOf(i) >= 0 ? "CUSTOMS HOLD" :
              (rh && (again || live.aboard.indexOf(i) < 0) ? "GOES BACK IN" : ((live.untying || []).indexOf(i) >= 0 ? "UNTYING" :
              (rh ? "IN THE WAY" : "TO COME OFF"))));
          else box(i, live.late.indexOf(i) >= 0 ? "waiting" : "", live.late.indexOf(i) >= 0 ? "LATE, ON ITS WAY" :
              (live.aboard.indexOf(i) >= 0 ? "BACK IN LATER" : null));
        });
        if (q.length > 12) svg.appendChild(el("text", {x: cx + 4, y: y + 20, "class": "pos-label"}, "+" + (q.length - 12) + " MORE"));
        if (!x.job && !q.length) svg.appendChild(el("text", {x: cx, y: y + 20, "class": "pos-label"}, "NOTHING LEFT FOR THIS DOOR"));
      });
      svg.setAttribute("viewBox", "0 0 1380 " + (y0 + 20 + doorsUsed.length * 40));
      // a legend
      (live.unload ? [["secured", "ABOARD"], ["securing", "UNTYING"], ["offloading", "COMING OFF"], ["missing", "OFF"]] :
       [["waiting", "TO COME"], ["transit", "IN TRANSIT"], ["securing", "SECURING"], ["secured", "IN PLACE, SECURED"],
       ["offloading", "OFFLOADING"], ["missing", "NOT LOADED"]]).filter(function (lg) {
        // only the states actually on the plan now (Mats: an "OFFLOADING" key with nothing offloading misled people)
        return Object.keys(stateOf).some(function (id) { return stateOf[id] === lg[0]; });
      }).forEach(function (lg, i) {
        var x = 560 + i * 135;
        legendEnd = x + 135;
        svg.appendChild(el("rect", {x: x, y: 226, width: 18, height: 12, fill: COLORS.GEN, "class": "load " + lg[0]}));
        svg.appendChild(el("text", {x: x + 22, y: 236, "class": "pos-label"}, lg[1]));
      });
    }
    if (multiStop()) {
      // which colour is which stop -- on the legend row between the decks, after the state legend (at the top it sat
      // on the weights line while loading; Flight Centre 9647f5b)
      var offs = stops().slice(1), lx = Math.max(20, Math.min(Math.max(1010, legendEnd), 1380 - 50 - 60 * offs.length));
      var step = Math.max(60, Math.min(80, (1380 - lx - 50) / Math.max(1, offs.length)));
      svg.appendChild(el("text", {x: lx, y: 236, "class": "pos-label"}, "OFF AT"));
      offs.forEach(function (s, k) {
        var x = lx + 50 + k * step;
        svg.appendChild(el("rect", {x: x, y: 227, width: 16, height: 10, fill: STOP_COLORS[k % STOP_COLORS.length]}));
        svg.appendChild(el("text", {x: x + 20, y: 236, "class": "pos-label"}, s === "REMAIN" ? "STAYS" : s));
      });
    }
    // every door by its state: the loading's while loading, else the aircraft's own (simulated, or PSX's)
    var ds = doorStates();
    Object.keys(ds).forEach(function (d) {
      var st = ds[d], cls = "door-" + (st === "open" ? "open" : (st === "closed" ? "closed" : "moving"));
      svg.querySelectorAll("[data-door='" + d + "']").forEach(function (n) { n.setAttribute("class", "door " + cls); });
      svg.querySelectorAll("[data-door-label='" + d + "']").forEach(function (n) {
        n.setAttribute("class", "door-label " + cls);
        n.textContent = n.textContent.split(" -- ")[0] + " -- " + st.toUpperCase();
      });
    });
    svg.querySelectorAll(".ladder, .ladder-label").forEach(function (n) { svg.appendChild(n); });   // (on top of the ULDs)
    var box = $("cg-plan");
    box.innerHTML = "";
    box.appendChild(svg);
    drawAnim();                                   // (at once: no blank frame after each refresh)
  }

  var PSX_DOOR = {nose: "nose", side: "side", lower_fwd: "FWD", lower_aft: "AFT", bulk: "BULK", entry_1l: "L1"};
  var L1_ARM = 455;                                   // (door 1L's centre: its aft edge right at the ladder's forward edge -- Mats's photos; B.A. = STA)
  var LADDER_FOOT = 490, LADDER_TOP = 490;            // (the upper deck ladder at ~STA 490: straight across, foot by the LH side, top inboard at the hatch)
  function doorStates() {
    var out = {};
    var actual = (S.virtual && S.virtual.doors) || (S.psx && S.psx.doors) || null;
    if (S.live && S.live.phase !== "done") {
      Object.keys(S.live.doors).forEach(function (d) { out[d] = S.live.doors[d].state; });
      // L1 isn't a cargo door: the aircraft's own state if it tells, else what the loading wants
      var l1 = (actual && actual.entry_1l) || S.live.entry_1l;
      if (l1) out.L1 = l1;
      return out;
    }
    if (actual) Object.keys(actual).forEach(function (d) { if (PSX_DOOR[d]) out[PSX_DOOR[d]] = actual[d]; });
    return out;
  }

  // (Mats) the floor plan's hint: moving loads only while the plan can be edited
  function hint() {
    $("cg-hint").textContent = selected && editable() ? "Now click the position for " + selected +
      " (it covers that position; type several, e.g. KR+LR, in its Position field)" :
      "Nose left · RH above LH" + (editable() ? " · click a load, then a position, to put it there" :
      S.live && !S.live.unload && S.live.phase !== "done" ? " · loading under way" :
      S.live && S.live.unload ? " · unloading under way" : "");
  }

  function select(id) {
    selected = selected === id ? null : id;
    hint();
    drawPlan();
    renderRows();
  }

  function clickPosition(name) {
    if (!selected || !editable()) return;
    var ld = draft.loads.filter(function (x) { return x.id === selected; })[0];
    if (!ld || ld.aboard) return;                // (through cargo aboard stays where it is)
    remember();
    ld.pin = name;
    selected = null;
    changed(true);
  }

  // -- loads table -----------------------------------------------------------------------------------------------
  var FIXED = {PMC: ["l", "w"], PAG: ["l", "w"], PGA: ["l", "w"], AKE: ["l", "w", "h"], BULK: ["l", "w", "h"]};

  function renderRows() {
    var tb = $("cg-rows"), ed = editable(), placed = (S.result && S.result.placed) || {},
        unplaced = (S.result && S.result.unplaced) || {};
    tb.innerHTML = "";
    draft.loads.forEach(function (ld, i) {
      var tr = h("tr", {"class": selected === ld.id ? "sel" : ""});
      function cell(key, type, opts) {
        var td = h("td"), inp;
        if (opts) {
          inp = h("select");
          opts.forEach(function (o) { var op = h("option", {value: o}, o); if (o === ld[key]) op.selected = true; inp.appendChild(op); });
        } else {
          inp = h("input", {type: type || "text"});
          if (type === "number") inp.className = "n";
          inp.value = ld[key] == null ? "" : (key === "kg" ? Math.round(wv(ld[key])) : ld[key]);
        }
        var fixed = (FIXED[ld.uld] || []).indexOf(key) >= 0;
        inp.disabled = !ed || fixed || !!ld.aboard || !!ld.through;  // (through cargo: as the earlier leg has it)
        inp.addEventListener("change", function () {
          remember();
          var was = {uld: ld.uld, l: ld.l, w: ld.w, h: ld.h};
          ld[key] = type === "number" ? Number(inp.value) : inp.value;
          if (key === "kg" && UNIT() === "lb") ld.kg = Math.round(ld.kg / LB);        // (typed in lb, kept in kg)
          if (key === "uld") {
            // a type with a fixed size takes its own; one without keeps the size it had (the old type's) to start from
            var fx = FIXED[ld.uld] || [], old = L.ulds[was.uld] || {};
            ["l", "w", "h"].forEach(function (k) {
              if (fx.indexOf(k) >= 0) delete ld[k];
              else if (!ld[k]) { var v = was[k] || old[k]; if (v) ld[k] = v; else delete ld[k]; }
            });
          }
          changed(key === "uld");
        });
        td.appendChild(inp);
        tr.appendChild(td);
      }
      cell("id"); cell("uld", null, Object.keys(L.ulds)); cell("desc"); cell("code", null, CFG.codes);
      (function () {
        // (multi-stop) the stop it comes off at; the last stop is the default
        var td = h("td"), st = stops();
        if (draft.stops) {
          // (Planned Flights) offload at ARR (the default), or a later stop of the Trip / remain on the aircraft
          var fsel = h("select");
          st.forEach(function (s, k) {
            if (k < 1) return;
            var label = k === 1 ? (st.length === 3 && st[2] === "REMAIN" ? "Offload" : "Offload at " + s) :
              (s === "REMAIN" ? "Remain on aircraft" : "To " + stopLabel(k));
            var op = h("option", {value: String(k)}, label);
            if (k === destIdx(ld)) op.selected = true;
            fsel.appendChild(op);
          });
          fsel.disabled = !ed || !!ld.aboard || !!ld.through;
          fsel.addEventListener("change", function () {
            remember();
            var k = Number(fsel.value);
            if (k <= 1) delete ld.dest; else ld.dest = k;
            changed(true);
          });
          td.appendChild(fsel);
        } else if (st.length > 2) {
          var sel = h("select");
          st.slice(1).forEach(function (s) { var op = h("option", {value: s}, s); if (s === destOf(ld)) op.selected = true; sel.appendChild(op); });
          sel.disabled = !ed || !!ld.aboard;
          sel.addEventListener("change", function () {
            remember();
            if (sel.value === st[st.length - 1]) delete ld.dest; else ld.dest = sel.value;
            changed(true);
          });
          td.appendChild(sel);
        } else td.textContent = st[st.length - 1] || "";
        tr.appendChild(td);
      })();
      cell("kg", "number"); cell("l", "number"); cell("w", "number"); cell("h", "number"); cell("dg"); cell("pin");
      var td = h("td");
      if (placed[ld.id]) td.textContent = placed[ld.id].positions.join("+") + (ld.aboard ? " (ABOARD)" : "") +
        (ld.through ? (ld.aboard ? " from leg " + ld.through.leg : " (from leg " + ld.through.leg + ": off at the stop and back on)") : "");
      else if (unplaced[ld.id]) { td.textContent = unplaced[ld.id]; td.className = "unplaced"; }
      tr.appendChild(td);
      td = h("td");
      if (ed && !ld.aboard && !ld.through) {
        var x = h("button", {"class": "x", title: "Remove"}, "✕");
        x.addEventListener("click", function () { remember(); draft.loads.splice(i, 1); changed(true); });
        td.appendChild(x);
      }
      tr.appendChild(td);
      tr.addEventListener("click", function (ev) { if (ev.target.tagName === "TD") select(ld.id); });
      tb.appendChild(tr);
    });
  }

  // -- result, order, chart --------------------------------------------------------------------------------------
  function renderResult() {
    var r = S.result || {}, box = $("cg-result"), f = r.final || {};
    box.innerHTML = "";
    function line(label, val) { var p = h("div", {"class": "cg-result-line"}); p.appendChild(h("b", {}, label + ": ")); p.appendChild(document.createTextNode(val)); box.appendChild(p); }
    line("Loads", draft.loads.length + " (" + W(draft.loads.reduce(function (a, x) { return a + (x.kg || 0); }, 0)) + ")");
    if (f.zfw_kg) {
      line("ZFW", W(f.zfw_kg) + " (max " + Wn(draft.mzfw_kg || L.mzfw_kg) + ")");
      line("ZFW CG", f.zfw_pct + " % MAC (limits " + f.zfw_limits[0] + "–" + f.zfw_limits[1] + ")");
      line("TOW / CG", W(f.tow_kg) + " / " + f.tow_pct + " % MAC");
    }
    if (r.climate) {
      var cl = Object.keys(r.climate.compartments).filter(function (c) { return r.climate.compartments[c].temp !== "NORMAL"; })
        .map(function (c) { var x = r.climate.compartments[c]; return c + ": " + x.temp + " (" + x.why.join("; ") + ")"; });
      line("Temperatures", (cl.length ? cl.join(" · ") + " · " : "all compartments normal · ") + "aft cargo heat " +
           r.climate.aft_cargo_heat);
    }
    (r.stops || []).forEach(function (x) {
      line("At " + x.stop, x.off.length + " ULD off (" + W(x.kg) + ")" + (x.through.length ? ", " + x.through.length +
           " stay aboard: ZFW " + W(x.zfw_kg) + ", CG " + x.zfw_pct + " % MAC" : ", nothing stays aboard") +
           (x.rehandle.length ? " -- rehandling " + x.rehandle.join(" ") : ""));
    });
    (r.problems || []).forEach(function (p) { box.appendChild(h("div", {"class": "cg-problem"}, p)); });
    if (r.ask_late && editable()) {
      // (Mats) the CG keeps last on/first off loads from their door: the crew chooses
      var ask = h("div", {"class": "cg-ask"});
      [["door", "Keep them by the door (CG near the limit)"], ["balance", "Move them for a mid CG"]].forEach(function (o) {
        var b = h("button", {"type": "button"}, o[1]);
        b.addEventListener("click", function () { remember(); draft.late_policy = o[0]; changed(true); });
        ask.appendChild(b);
      });
      box.appendChild(ask);
    }
    if (r.ask_rehandle && editable()) {
      // (Mats) room only behind the cargo aboard: rehandling it costs loading time -- the crew chooses
      var askr = h("div", {"class": "cg-ask"});
      var allow = h("button", {"type": "button"}, "Allow rehandling (about " + r.ask_rehandle.minutes + " min more)");
      allow.addEventListener("click", function () { remember(); draft.rehandle_ok = true; changed(true); });
      var drop = h("button", {"type": "button"}, "Leave " + r.ask_rehandle.loads.join(" ") + " out");
      drop.addEventListener("click", function () {
        remember();
        draft.loads = draft.loads.filter(function (ld) { return r.ask_rehandle.loads.indexOf(ld.id) < 0; });
        changed(true);
      });
      askr.appendChild(allow);
      askr.appendChild(drop);
      box.appendChild(askr);
    }
    if (draft.rehandle_ok && editable()) {
      var norh = h("button", {"type": "button", "class": "cg-link"}, "don't rehandle the cargo aboard");
      norh.addEventListener("click", function () { remember(); delete draft.rehandle_ok; changed(true); });
      box.appendChild(h("div", {}, norh));
    }
    if (r.ask_fuel && editable()) {
      // (Mats) the fuel puts it over the MTOW or the take-off CG out of limits: change the load, the fuel, or go on
      var askf = h("div", {"class": "cg-ask"});
      [["Change the load", function () { var t = document.querySelector("#cg-rows input, #cg-rows select"); if (t) t.focus(); }],
       ["Change the fuel", function () { $("f-plan").focus(); $("f-plan").select(); }],
       ["Continue anyway", function () { remember(); draft.fuel_ok = r.ask_fuel.fuel.slice(); changed(true); }]].forEach(function (o) {
        var b = h("button", {"type": "button"}, o[0]);
        b.addEventListener("click", o[1]);
        askf.appendChild(b);
      });
      box.appendChild(askf);
    }
    if (draft.late_policy && editable()) {
      var again = h("button", {"type": "button", "class": "cg-link"}, "ask again about perishables by the door");
      again.addEventListener("click", function () { remember(); delete draft.late_policy; changed(true); });
      box.appendChild(h("div", {}, again));
    }
    (r.warnings || []).forEach(function (p) { box.appendChild(h("div", {"class": "cg-warn"}, p)); });
    Object.keys(r.unplaced || {}).forEach(function (id) { box.appendChild(h("div", {"class": "cg-problem"}, id + ": " + r.unplaced[id])); });
    var st = $("cg-status");
    st.className = "cg-pill " + (S.status === "draft" ? (r.ok ? "ok" : "bad") : "done");
    $("cg-statusword").textContent = S.status === "draft" ? (r.ok ? "PLAN OK" : (draft.loads.length ? "NOT LOADABLE YET" : "NO LOADS")) :
      S.status.toUpperCase();
    $("b-finish").hidden = S.status !== "draft";
    $("b-finish").disabled = !editable() || !r.ok;
    $("b-reopen").hidden = S.status !== "finished";
    $("b-reopen").disabled = !S.sim.usable;
    var lir = $("b-lir");
    lir.hidden = !(r.ok && S.plan_id);
    lir.href = CFG.base + "/lir/" + S.plan_id;
    $("b-docs").hidden = ["b-lir", "b-sheet", "b-unrep"].every(function (id) { return $(id).hidden; });

    $("b-new").disabled = !S.sim.usable;
    $("b-go").hidden = CFG.mode === "template" || S.status !== "finished";
    $("b-go").disabled = !S.sim.usable || S.sim.chosen === false;
    $("b-go").title = S.sim.chosen === false ? "Choose the simulator that flies this flight first (Flight data)" : "";
    if ($("b-undo")) $("b-undo").disabled = !editable() || !undo.length;
    if (CFG.mode === "template") {
      ["b-finish", "b-reopen", "b-lir", "b-new"].forEach(function (id) { $(id).hidden = true; });
      if (document.activeElement !== $("f-name")) $("f-name").value = S.template ? S.template.name : "";
      $("cg-title").textContent = S.template ? S.template.name : "";
    }
    ["b-preset", "b-fill", "b-add", "b-clear", "p-name", "p-special", "b-special"].forEach(function (id) { if ($(id)) $(id).disabled = !editable(); });
    ["b-fwdcg", "b-aftcg"].forEach(function (id) { $(id).hidden = CFG.mode === "template"; $(id).disabled = !editable() || !draft.loads.length; });
    ["f-flight", "f-route", "f-rem", "f-plan", "f-tiedown", "f-sup", "f-units", "f-callsign"].forEach(function (id) { if ($(id)) $(id).disabled = !editable(); });
    // (Mats) the fuel until loading starts
    ["f-rem", "f-plan"].forEach(function (id) {
      $(id).disabled = !(S.sim.usable && !S.sim.readonly && (S.status === "draft" || S.status === "finished"));
    });
    // (Mats) the planned fuel during loading too: the rest of the loading order is checked again for it
    var lv = S.live;
    if (S.status === "loading" && lv && !lv.unload && lv.phase !== "done" && S.sim.usable && !S.sim.readonly) $("f-plan").disabled = false;
    renderWhy();
  }

  // the status bar's brief status and warnings (also on every live refresh: a pause shows on every screen)
  function renderWhy() {
    var why = $("cg-why");
    var ul = S.live && S.live.unload;
    var r = S.result || {};
    why.textContent = S.sim.why || (ul ? (S.live.phase === "done" ? "Unloading complete. New plan starts the next leg." :
      "Unloading in progress.") : "") || ({finished: S.sim.chosen === false ? "Plan finished: choose the simulator that flies it (Flight data), then clear the ground crew to load." : "Plan finished: clear the ground crew to load, or Change plan to edit it.",
      draft: CFG.mode === "template" ? "Stored plan" : (r.ok ? "Planning: the plan checks out -- Finish it when ready" +
        (S.sim.chosen === false ? " (choose the simulator before loading)." : ".") :
        (draft.loads.length ? "Planning: not loadable yet (see Result)." : "Planning: add loads or a preset.")),
      loading: "Loading in progress.", done: "Loading complete. Offloading is still possible; New plan starts the next one."}[S.status] || "");
    var sup = S.live && S.live.support;
    if (sup && !sup.ready && !S.sim.why)
      why.textContent = "No safe unloading order as it stands: the ground crew is arranging " +
        (sup.kind === "jack" ? "a nose gear jack under the nose axle" : "a temporary nose wheel tiedown") +
        " first (about " + Math.max(1, Math.round((sup.left_s || 0) / 60)) + " min more); unloading then goes on.";
    // (Mats 2026-11-29) while loading or unloading: the newest message, as much as fits
    if (S.live && S.live.phase !== "done" && lastLine && !S.sim.why) why.textContent = lastLine;
    var paused = S.live && S.live.paused_why && S.live.phase !== "done" && !S.sim.why;
    if (paused)                         // (psxhacks, Mats: the full page said only "Loading in progress")
      why.textContent = S.live.paused_why +         // (the status word already says LOADING · PAUSED)
        (/NO POWER/.test(S.live.paused_why) ? (S.virtual ? " -- plug in ground power or start the APU (Simulated aircraft, below)."
                                                         : " -- ground power or the APU on in PSX.") : ".");
    if (S.live && S.live.hold && S.live.phase !== "done" && !S.sim.why)
      why.textContent = (ul ? "Unloading" : "Loading") + " paused by " + (S.live.hold.by || "?") +
        ": the ground crew finishes what's under way, then waits. Choose a speed to carry on.";
    why.className = "cg-why" + (S.sim.why || paused ? " bad" : "");
    if (S.status === "loading" || S.status === "done") {
      $("cg-statusword").textContent = S.status.toUpperCase() + (paused ? " · PAUSED" : "");
      $("cg-status").className = "cg-pill " + (paused ? "bad" : "done");
    }
    // (Mats) the warnings in brief in the status bar: problems, warnings, cautions (the Result lists them)
    var nP = (r.problems || []).length + Object.keys(r.unplaced || {}).length, nW = (r.warnings || []).length;
    var sw = $("cg-swarn");
    sw.hidden = !(nP || nW) || S.status === "done";
    sw.className = "cg-swarn" + (nP ? " bad" : "");
    sw.textContent = "⚠ " + [nP ? nP + " problem" + (nP > 1 ? "s" : "") : "", nW ? nW + " warning" + (nW > 1 ? "s" : "") : ""]
      .filter(Boolean).join(" · ");
    sw.title = (r.problems || []).concat(Object.keys(r.unplaced || {}).map(function (id) { return id + ": " + r.unplaced[id]; }),
                                         r.warnings || []).join("\n");
  }

  function renderOrder() {
    var r = S.result || {}, tb = $("cg-order"), placed = r.placed || {};
    tb.innerHTML = "";
    (r.steps || []).forEach(function (s, i) {
      var tr = h("tr");
      var min = s.nose_kg_remaining < s.nose_kg_planned ? s.nose_kg_remaining : s.nose_kg_planned;
      [i + 1, s.id, placed[s.id] ? placed[s.id].positions.join("+") : "", (s.door || "").toUpperCase(), Wn(s.zfw_kg),
       s.zfw_pct, s.pct_remaining, s.pct_planned, fmt(min)].forEach(function (v) { tr.appendChild(h("td", {}, v)); });
      tb.appendChild(tr);
    });
    drawChart(r.steps || [], r.final);
  }

  function drawChart(steps, fin) {
    var box = $("cg-chart");
    box.innerHTML = "";
    if (!steps.length) return;
    var CW = 1000, H = 220, pl = 46, pr = 150, pt = 12, pb = 26;
    var vals = [];
    steps.forEach(function (s) { vals.push(s.pct_remaining, s.pct_planned, s.aft_ground_pct); });
    if (fin) vals.push(fin.zfw_limits[0], fin.zfw_limits[1]);
    var lo = Math.floor(Math.min.apply(null, vals) - 2), hi = Math.ceil(Math.max.apply(null, vals) + 2);
    function X(i) { return pl + (CW - pl - pr) * (steps.length < 2 ? 0.5 : i / (steps.length - 1)); }
    function Y(v) { return pt + (H - pt - pb) * (hi - v) / (hi - lo); }
    var svg = el("svg", {viewBox: "0 0 " + CW + " " + H, preserveAspectRatio: "none"});
    for (var v = lo; v <= hi; v += Math.max(1, Math.round((hi - lo) / 6))) {
      svg.appendChild(el("line", {x1: pl, x2: CW - pr, y1: Y(v), y2: Y(v), "class": "grid"}));
      svg.appendChild(el("text", {x: 4, y: Y(v) + 3, "class": "axis"}, v + "%"));
    }
    function path(key) { return steps.map(function (s, i) { return (i ? "L" : "M") + X(i) + " " + Y(s[key]); }).join(" "); }
    svg.appendChild(el("path", {d: path("aft_ground_pct"), "class": "l-tip"}));
    if (fin) [0, 1].forEach(function (k) {
      svg.appendChild(el("line", {x1: pl, x2: CW - pr, y1: Y(fin.zfw_limits[k]), y2: Y(fin.zfw_limits[k]), "class": "l-env"}));
    });
    svg.appendChild(el("path", {d: path("pct_remaining"), "class": "l-rem"}));
    svg.appendChild(el("path", {d: path("pct_planned"), "class": "l-plan"}));
    [["l-rem", "CG, fuel remaining"], ["l-plan", "CG, planned fuel"], ["l-tip", "Aft limit on the ground"],
     ["l-env", "ZFW CG limits"]].forEach(function (lg, i) {
      var y = pt + 10 + i * 18;
      svg.appendChild(el("line", {x1: CW - pr + 10, x2: CW - pr + 30, y1: y, y2: y, "class": lg[0]}));
      svg.appendChild(el("text", {x: CW - pr + 34, y: y + 4, "class": "legend"}, lg[1]));
    });
    svg.appendChild(el("text", {x: pl, y: H - 6, "class": "axis"}, "LOAD 1"));
    svg.appendChild(el("text", {x: CW - pr - 40, y: H - 6, "class": "axis"}, "LOAD " + steps.length));
    box.appendChild(svg);
  }

  // (Mats) the aircraft -- type and weights from frankencargo's Airframes, by PSX's tail number; not changeable here.
  // The simulated aircraft: a choice of the Airframes Cargo supports, or the generic 747-400F
  // (frankencargo) the Trip's aircraft: tail number and weights, one for every leg, changed while nothing is loading
  // or aboard (the server says: S.aircraft_locked)
  function renderAircraft() {
    var a = S.aircraft || {}, lock = !!S.aircraft_locked || !!S.sim.readonly;
    [["f-tail", "tail"], ["f-dow", "dow_kg"], ["f-mzfw", "mzfw_kg"], ["f-mtow", "mtow_kg"]].forEach(function (f) {
      var e = $(f[0]);
      if (document.activeElement !== e) e.value = f[1] === "tail" ? (a.tail || "") : Math.round(wv(a[f[1]] || 0));
      e.disabled = lock;
    });
    $("f-acinfo").textContent = lock ? "Can't change while loading or with cargo aboard." : "";
  }
  function saveAircraft() {
    var kg = function (id) { return Math.round(Number($(id).value) / (UNIT() === "lb" ? LB : 1)); };
    request("POST", "/aircraft_data", {tail: $("f-tail").value, dow_kg: kg("f-dow"), mzfw_kg: kg("f-mzfw"),
                                       mtow_kg: kg("f-mtow")})
      .then(function (resp) { msg(""); apply(resp, true); }).catch(function (e) { msg(e.message); renderAircraft(); });
  }

  // -- a ULD's card (Mats) ------------------------------------------------------------------------------------------
  var lastStateOf = {}, uldOpen = null;
  var DOOR_NAMES = {nose: "nose door", side: "main deck cargo door", FWD: "forward cargo door", AFT: "aft cargo door",
                    BULK: "bulk door"};
  function uldWhere(id) {
    var live = S.live, st = lastStateOf[id], pl = ((S.result || {}).placed || {})[id];
    var pos = pl ? pl.positions.join("+") : "?";
    if (!live) return S.status === "done" ? "Aboard at " + pos + " (loading complete)" : "Planned for " + pos;
    var dname = function (d) { return DOOR_NAMES[d] || d; };
    var doorOf = null, x = null;
    Object.keys(live.doors).forEach(function (d) {
      var y = live.doors[d];
      if (y.job === id || y.next === id || (y.queue || []).indexOf(id) >= 0) { doorOf = d; x = y; }
    });
    if (live.unload) {
      if (st === "missing") return "Off the aircraft";
      if (st === "offloading" && x) { var mp = movePhase(doorOf, x, pl); return "Coming off through the " + dname(doorOf) + (mp ? ": " + mp.uld.toLowerCase() : ""); }
      if (st === "securing") return "Aboard at " + pos + ": the tie-down team is taking the straps off";
      return "Aboard at " + pos + ", strapped down";
    }
    if (st === "secured") return "Aboard at " + pos + ", in position and locked/strapped down";
    if (st === "securing") return "In position at " + pos + ": " + ((live.securing || {})[id] === "waiting" ? "waiting for a tie-down team" : "being locked and strapped down");
    if (st === "missing") return (live.offloaded || []).indexOf(id) >= 0 ? "Offloaded" : "Not loaded (left behind)";
    if (st === "transit" && x) { var p = movePhase(doorOf, x, pl); return "Going in through the " + dname(doorOf) + ": " + (p ? p.uld.toLowerCase() : "on the loader"); }
    if (st === "offloading" && x) { var q = movePhase(doorOf, x, pl); return "Coming off through the " + dname(doorOf) + (q ? ": " + q.uld.toLowerCase() : ""); }
    if (x && x.next === id) return "On the loader at the " + dname(doorOf) + ", next to go in (to " + pos + ")";
    if (x) { var n = (x.queue || []).indexOf(id); return "On the ramp, waiting for the " + dname(doorOf) + (n >= 0 ? " (" + (n + 1) + " in line)" : "") + "; planned for " + pos; }
    return "Planned for " + pos;
  }
  function openUld(id) {
    var ld = draft.loads.filter(function (x) { return x.id === id; })[0];
    if (!ld) return;
    uldOpen = id;
    var body = $("cg-uldbody"), live = S.live, st = lastStateOf[id], pl = ((S.result || {}).placed || {})[id];
    body.innerHTML = "";
    body.appendChild(h("h2", {}, id + " · " + ld.uld + (ld.code ? " · " + ld.code : "")));
    var dl = h("dl", {"class": "cg-ulddl"});
    var row = function (k, v) { if (v === "" || v == null) return; dl.appendChild(h("dt", {}, k)); dl.appendChild(h("dd", {}, v)); };
    row("Where", uldWhere(id));
    row("Contents", ld.desc || "");
    var kg = live && live.kg && live.kg[id] != null ? live.kg[id] : ld.kg;
    row("Weight", W(kg) + (kg !== ld.kg ? " (declared " + W(ld.kg) + ")" : ""));
    if (ld.l || ld.w || ld.h) row("Size", [ld.l, ld.w, ld.h].map(function (v) { return v || "?"; }).join(" × ") + " in");
    if (pl) row("Position", pl.positions.join("+") + " · " + (pl.deck === "main" ? "main deck" : "lower deck") +
                (pl.doors ? " · via the " + pl.doors.map(function (d) { return DOOR_NAMES[d] || d; }).join(" or ") : ""));
    if (ld.dg) row("Dangerous goods", ld.dg);
    if (multiStop() || draft.stops) row("Off at", draft.stops && destIdx(ld) === 1 ? "Offload at " + stops()[1] : destOf(ld));
    if (ld.pin) row("Pinned", "to " + ld.pin);
    body.appendChild(dl);
    // what can be done with it now
    var acts = h("div", {"class": "cg-uldacts"});
    var add = function (text, fn, cls) { var b = h("button", {type: "button", "class": cls || ""}, text); b.addEventListener("click", fn); acts.appendChild(b); };
    if (editable()) {
      add("Move to another position", function () { closeUld(); selected = null; select(id); });
      if (ld.pin) add("Unpin (let the planner place it)", function () { closeUld(); remember(); delete ld.pin; changed(true); });
      add("Remove from the plan", function () { if (!confirm("Remove " + id + " from the plan?")) return; closeUld(); remember();
        draft.loads = draft.loads.filter(function (x) { return x.id !== id; }); changed(true); }, "cg-quiet");
    } else if (S.status === "finished" && S.sim.usable && !S.sim.readonly) {
      add("Change plan to move or remove it", function () { closeUld(); $("b-reopen").click(); }, "cg-quiet");
    } else if (live && !live.unload && S.sim.usable && !S.sim.readonly && live.phase !== "done" || S.status === "done" && !(live && live.unload) && S.sim.usable && !S.sim.readonly) {
      if (st === "waiting") add("Leave it behind", function () { if (confirm("Leave " + id + " behind (not loaded, an LMC)?")) { closeUld(); loadAct("offload", [id]); } });
      if (st === "secured" || st === "securing" || (!live && S.status === "done")) add("Offload", function () {
        if (confirm("Offload " + id + "? What stands between it and its door comes off first and goes back in afterwards.")) { closeUld(); loadAct("offload", [id]); } });
    }
    if (!acts.children.length) acts.appendChild(h("span", {"class": "cg-hint"}, "Nothing to do with it now."));
    body.appendChild(acts);
    $("cg-uld").hidden = false;
  }
  function closeUld() { $("cg-uld").hidden = true; uldOpen = null; }

  // (Mats) the simulator that flies the flight: connected sims and your simulated aircraft, each with its tail and type
  function renderSim() {
    var sel = $("f-sim"), f = S.flight || {}, list = S.simulators || [];
    if (!sel || CFG.mode === "template") { if ($("l-sim")) $("l-sim").hidden = true; return; }
    var want = String(f.sim_id || 0);
    var key = want + "|" + list.map(function (x) { return x.id + x.tail + x.type + x.connected + x.warning; }).join(",");
    if (sel.dataset.k !== key) {
      sel.innerHTML = "";
      if (!f.sim_id) sel.appendChild(h("option", {value: "0"}, "-- choose the simulator --"));
      list.forEach(function (x) {
        sel.appendChild(h("option", {value: String(x.id)}, x.name + " · " + (x.tail || "no tail number") + " · " +
          (x.type || "not in Airframes") + (x.connected ? "" : " (not connected)")));
      });
      sel.value = want; sel.dataset.k = key;
    }
    var cur = list.filter(function (x) { return String(x.id) === want; })[0];
    // (Mats 2026-11-29) which aircraft the floor plan shows, at its lower right
    if ($("cg-acnote")) $("cg-acnote").textContent = !cur ? "No aircraft chosen" :
      (String(cur.id) === "1" ? "Simulated B744F" : cur.name + " · " + (cur.tail || "no tail number"));
    var locked = S.status === "loading" && cur && cur.connected;
    sel.disabled = locked || !!f.completed_at || S.status === "aborted";
    sel.title = locked ? "Locked to " + cur.name + " while loading and it's connected" : "";
    var w = $("f-simwarn");
    w.hidden = !(cur && cur.warning);
    w.textContent = cur && cur.warning ? cur.warning : "";
    $("cg-title").textContent = f.title || $("cg-title").textContent;
    // (Mats) delete: not a Trip's leg (the trip is deleted), not while loading or with the cargo aboard
    $("b-delflight").hidden = !f.id || !!f.trip_id || !(f.completed_at || ["draft", "finished", "aborted"].indexOf(S.status) >= 0);
    var tr = $("f-trip");
    tr.hidden = !f.trip_id;
    if (f.trip_id && tr.dataset.k !== f.trip_id + ":" + f.leg) {
      tr.innerHTML = "";
      tr.appendChild(document.createTextNode("Leg " + f.leg + " of "));
      tr.appendChild(h("a", {href: CFG.list + "/trip/" + f.trip_id}, "Trip " + f.trip_id));
      tr.dataset.k = f.trip_id + ":" + f.leg;
    }
    if (f.completed_at) $("cg-why").textContent = "This flight was completed " + f.completed_at + "Z.";
  }

  function renderFields() {
    renderSim();
    // (Mats) airline, flight number and callsign (the airline's code + the flight number unless changed)
    var al = $("f-airline");
    if (al && !al.options.length) {
      al.appendChild(h("option", {value: ""}, "--"));
      Object.keys(CFG.airlines || {}).forEach(function (k) { al.appendChild(h("option", {value: k}, CFG.airlines[k] + " (" + k + ")")); });
    }
    if (al && document.activeElement !== al) al.value = draft.airline || "";
    if (al) { al.disabled = true; al.title = "The Trip's airline, chosen when the Trip was made"; }   // (frankencargo)
    var cs = $("f-callsign");
    if (cs && document.activeElement !== cs) {
      cs.value = draft.callsign || "";
      cs.placeholder = (draft.airline || "") + (draft.flight || "");
    }
    $("f-route").readOnly = !!(S.flight && S.flight.trip_id);
    $("f-route").title = S.flight && S.flight.trip_id ? "This leg's route comes from its Trip" : "Departure and destination (a flight with several stops is a Trip)";
    $("f-flight").value = draft.flight || "";
    $("f-route").value = draft.route || "";
    if (document.activeElement !== $("f-sup")) $("f-sup").value = draft.suprnmry || "";
    renderAircraft();
    if (document.activeElement !== $("f-rem")) $("f-rem").value = Math.round(wv(draft.fuel_remaining || 0));
    if (document.activeElement !== $("f-plan")) $("f-plan").value = Math.round(wv(draft.fuel_planned || 0));
    // (Mats) kg or lb: this plan's own choice, or PSX's setting
    if (document.activeElement !== $("f-units")) $("f-units").value = draft.units || "";
    $("f-units").options[0].textContent = "as PSX (" + (S.psx_unit || "not reported yet: kg") + ")";
    document.querySelectorAll(".wu").forEach(function (x) { x.textContent = UNIT(); });
    $("f-tiedown").checked = !!draft.tiedown;
  }

  // (frankencargo) the plan to edit: the server's, with the leg's airline and callsign (kept on the leg, not in
  // the plan: without them a save emptied the callsign box, leaving only the airline + flight number placeholder)
  function fromServer() {
    var d = clone(S.plan || {loads: []});
    if (S.flight) { d.airline = S.flight.airline || ""; d.callsign = S.flight.callsign_set ? S.flight.callsign : ""; }
    return d;
  }

  function renderAll() {
    hint();
    if (!S.plan || !draft || (S.plan_id !== lastPlanId)) undo = [];
    lastPlanId = S.plan_id;
    draft = fromServer();
    renderFields(); renderRows(); renderResult(); renderOrder(); drawPlan(); renderPrinter();
  }

  // (Mats) which Cargo messages go to this sim's printer, by kind: the sim's owner or an admin sets it. (Mats 2026-12-05)
  // the browser remembers it and gives it to a Trip that has none yet (a new one); the Trip's, on the active
  // frankencargo, is what's printed
  var PRINTER_KEY = "frankencargo-printer-off", printerGiven = false;
  function storedPrinterOff() {
    try { var v = JSON.parse(localStorage.getItem(PRINTER_KEY)); return Array.isArray(v) ? v : null; }
    catch (e) { return null; }
  }
  function setPrinter(off) {
    try { localStorage.setItem(PRINTER_KEY, JSON.stringify(off)); } catch (e) { /* (private mode) */ }
    return request("POST", "/printer", {off: off}).then(function (resp) { msg(""); S.printer = resp; renderPrinter(); })
      .catch(function (e) { msg(e.message); renderPrinter(); });
  }
  function renderPrinter() {
    var box = $("cg-printer"), p = S.printer;
    if (!box) return;
    var mine = storedPrinterOff();
    if (p && !p.set && mine && !printerGiven && CFG.may_set_printer && !S.sim.readonly && CFG.mode !== "template") {
      printerGiven = true;
      var known = p.kinds.map(function (k) { return k[0]; });
      setPrinter(mine.filter(function (k) { return known.indexOf(k) >= 0; }));
    }
    box.hidden = !p || CFG.mode === "template" || !!CFG.monitor || S.sim.chosen === false;
    if (box.hidden) return;
    var list = $("pr-list"), may = !!CFG.may_set_printer && !S.sim.readonly;
    list.innerHTML = "";
    p.kinds.forEach(function (k) {
      var cb = h("input", {type: "checkbox"});
      cb.checked = p.off.indexOf(k[0]) < 0;
      cb.disabled = !may;
      cb.addEventListener("change", function () {
        var off = [];
        list.querySelectorAll("input").forEach(function (x, i) { if (!x.checked) off.push(p.kinds[i][0]); });
        setPrinter(off);
      });
      var lab = h("label", {"class": "cg-pr-kind"});
      lab.appendChild(cb); lab.appendChild(document.createTextNode(" " + k[1]));
      list.appendChild(lab);
    });
    var n = p.kinds.length - p.off.length;
    $("pr-sum").textContent = n === p.kinds.length ? "every Cargo message is printed" :
      (n ? n + " of " + p.kinds.length + " kinds of Cargo message printed" : "nothing is printed");
    $("pr-who").textContent = (may ? "" : "Only the sim's owner or an admin can change this. ") +
      "The crew sees every message on this page whatever is printed. This browser remembers it for new Trips.";
  }

  // -- saving -----------------------------------------------------------------------------------------------------
  var undo = [], lastPlanId = null;
  function remember() {
    undo.push(clone(draft));
    if (undo.length > 50) undo.shift();
    $("b-undo").disabled = !editable() || !undo.length;
  }
  function doUndo() {
    if (!undo.length || !editable()) return;
    draft = undo.pop();
    renderFields();
    dirty = true; renderRows(); clearTimeout(saveTimer); saveTimer = setTimeout(save, 0);
    $("b-undo").disabled = !undo.length;
  }

  function changed(now) {
    dirty = true;
    renderRows();
    clearTimeout(saveTimer);
    saveTimer = setTimeout(save, now ? 0 : 700);
  }

  function apply(resp, full) {
    if (CFG.flight_id && resp.flight && resp.flight.id !== CFG.flight_id) {
      // (Planned Flights) a new flight was made from this page: go to its own page
      location.href = CFG.list + "/flight/" + resp.flight.id;
      return;
    }
    if (S && resp.plan_id !== S.plan_id) { lastEvent = 0; $("cg-log").innerHTML = ""; }   // (a new plan: its own log)
    S = resp;
    if (full) renderAll();
    else { renderResult(); renderOrder(); drawPlan(); renderRows(); }
  }

  function save() {
    if (saving) { saveTimer = setTimeout(save, 300); return; }
    saving = true; dirty = false;
    var body = {version: S.version, plan: draft};
    if (CFG.mode === "template") body.name = $("f-name").value;
    request("POST", "/plan", body).then(function (resp) {
      msg("");
      S = resp;
      if (!dirty) { draft = fromServer(); renderFields(); }        // (the server's cleaned copy, unless changed since)
      renderResult(); renderOrder(); drawPlan(); renderRows();
    }).catch(failed).then(function () { saving = false; });
  }

  function failed(e) {
    if (e.status === 409) { msg(e.message); reload(true); }
    else msg(e.message || "Couldn't save");
  }

  function reload(full) {
    var q = CFG.mode === "template" ? "/state" : "/state?after=" + (lastEvent || 0);
    return request("GET", q).then(function (resp) {
      if (resp.plan_id !== S.plan_id) { lastEvent = 0; $("cg-log").innerHTML = ""; }
      var big = full || resp.version !== S.version || resp.status !== S.status || resp.sim.usable !== S.sim.usable ||
        resp.plan_id !== S.plan_id;
      if (big) apply(resp, true);
      else { S.live = resp.live; S.next_leg = resp.next_leg; S.virtual = resp.virtual; S.psx = resp.psx; S.changes = resp.changes; S.printer = resp.printer; S.airframe = resp.airframe; S.airframes = resp.airframes; S.simulators = resp.simulators; S.flight = resp.flight; S.aircraft = resp.aircraft; S.aircraft_locked = resp.aircraft_locked; renderSim(); renderAircraft(); }
      if (resp.changes) S.changes = resp.changes;
      gotEvents(resp.events || []);
      renderLive();
    }).catch(function () {});
  }

  function act(path, body) {
    return request("POST", path, Object.assign({version: S.version}, body)).then(function (resp) {
      msg(resp.notice || ""); apply(resp, true); reload(false);
    }).catch(failed);
  }

  // -- loading, the simulated aircraft, changes ------------------------------------------------------------------
  var lastEvent = 0, DOORS = {nose: "NOSE DOOR", side: "MAIN DECK CARGO DOOR", FWD: "FWD CARGO DOOR",
                              AFT: "AFT CARGO DOOR", BULK: "BULK DOOR"};

  // (Mats, 2026-11-28) the messages worth the crew's attention -- decisions, LMCs, the inspection, a loading's end,
  // anything COMPLETE and pauses (not hiccups or loaders at every door) -- are highlighted in the log and shown as a
  // browser notification, one per batch, not for the history a page starts with; "Notifications" in the Loading bar
  // asks the browser's permission and switches them off per browser
  var NOTIFY_KINDS = {decision: 1, lmc: 1, inspect: 1, done: 1}, NOTIFY_KEY = "cargo_notify";
  function worthNotice(e) { return !!NOTIFY_KINDS[e.kind] || /COMPLETE| PAUSED: /.test(e.text); }
  function notifyOn() { try { return localStorage.getItem(NOTIFY_KEY) !== "off"; } catch (e) { return true; } }
  function notify(texts) {
    if (!texts.length || !notifyOn() || !window.Notification || Notification.permission !== "granted") return;
    var body = (texts.length > 4 ? "(" + (texts.length - 4) + " earlier on the page)\n" : "") + texts.slice(-4).join("\n");
    try { new Notification("Cargo " + S.sim.name, {body: body}); } catch (e) { /* (not allowed here) */ }
  }
  function initNotify() {
    var cb = $("l-notify");
    if (!cb) return;
    function show() {
      var p = window.Notification ? Notification.permission : "unsupported";
      cb.checked = notifyOn() && p === "granted";
      cb.disabled = p === "denied" || p === "unsupported";
      cb.parentNode.title = p === "denied" ? "This browser blocks notifications from this site: allow them in its site settings" :
        p === "unsupported" ? "This browser has no notifications" :
        "Decisions, LMCs, the inspection, completions and pauses as browser notifications (this browser only)";
    }
    cb.addEventListener("change", function () {
      try { localStorage.setItem(NOTIFY_KEY, cb.checked ? "on" : "off"); } catch (e) { /* (private mode) */ }
      if (cb.checked && window.Notification && Notification.permission === "default") {
        var r = Notification.requestPermission(show);           // (old Safari: a callback; newer: a promise)
        if (r && r.then) r.then(show);
      } else show();
    });
    show();
  }

  // -- the monitor view (Mats: an iPad in landscape beside the sim): news as pop-ups, decisions as a dialog --------
  var monPrimed = false, TOAST_KINDS = {hiccup: 1, lmc: 1, done: 1, inspect: 1};     // (decisions: the dialog)
  function toast(e) {
    var box = $("mon-toasts"), t = new Date(e.t * 1000).toISOString().substr(11, 5);
    var d = h("div", {"class": "mon-toast " + e.kind}, t + "Z  " + e.text);
    d.addEventListener("click", function () { if (d.parentNode) box.removeChild(d); });
    box.insertBefore(d, box.firstChild);
    while (box.children.length > 4) box.removeChild(box.lastChild);
    setTimeout(function () { d.className += " gone"; setTimeout(function () { if (d.parentNode) box.removeChild(d); }, 600); },
               e.kind === "decision" || e.kind === "hiccup" ? 15000 : 9000);
  }
  function worthToast(e) {
    return TOAST_KINDS[e.kind] || /^(UNLOADING STARTED|LOADING STARTED|GROUND CREW CLEARED|AIRBORNE|LANDED|LOADER|REPLACEMENT|ALL DOORS|.*COMPLETE)/.test(e.text);
  }
  var DEC_LABELS = {wait: "Wait for it", last: "Load it last (re-plan)", leave: "Leave it behind", takeoff: "Take it off again",
                    accept: "Accept them", decline: "Decline", continue: "Continue with the new fuel",
                    fuel_back: "Change the fuel back", offload: "Offload selected", abort: "Abort loading"};
  // (Mats 2026-11-29) the question as a popup that must be answered; the countdown to the safe choice
  var decDeadline = null, decSafe = null, homes = {};
  // (Mats 2026-11-29) one popup for whatever the crew is asked: a ground crew question, the inspection's
  // findings, the captain's loadsheet -- each with the 5-minute countdown to its safe answer
  function borrow(el, slot, want) {
    if (!el) return;
    if (want && el.parentNode !== slot) { homes[el.id || el.className] = {parent: el.parentNode, next: el.nextSibling}; slot.appendChild(el); }
    else if (!want && el.parentNode === slot) { var h0 = homes[el.id || el.className]; if (h0) h0.parent.insertBefore(el, h0.next); }
  }
  var ASK_SAFE = {fix: "Ask the ground crew to fix them all"};
  function renderDecisionModal(live) {
    var ask = live && live.ask, kind = ask ? ask.kind : (live && live.decision ? "decision" : null);
    var open = !!kind && !(kind === "decision" && !live.decision);
    if (!CFG.monitor) {
      $("cg-decmodal").hidden = !open;
      $("cg-dectitle").textContent = {inspection: "The crew's cargo inspection found something",
                                      loadsheet: "The loadsheet is ready"}[kind] || "The ground crew asks";
      $("cg-decslot").hidden = kind !== "decision";
      $("cg-sheetask").hidden = kind !== "loadsheet";
      // the offload list comes into the popup while "offload" is one of the answers, the inspection while it's asked
      borrow(document.querySelector(".cg-offload"), $("cg-offslot"),
             open && kind === "decision" && live.decision.options.indexOf("offload") >= 0);
      borrow($("cg-inspect"), $("cg-offslot"), open && kind === "inspection");
      $("b-sheetopen").href = CFG.base + "/loadsheet/" + S.plan_id;
    }
    decDeadline = open && ask && ask.left_s != null ? Date.now() + ask.left_s * 1000 : null;
    decSafe = open && ask ? ask.safe : null;
    tickDecision();
  }
  function tickDecision() {
    var el = $("cg-deccount");
    if (!el) return;
    if (decDeadline == null || !decSafe) { el.textContent = ""; return; }
    var s = Math.max(0, Math.round((decDeadline - Date.now()) / 1000));
    el.textContent = "No answer in " + Math.floor(s / 60) + ":" + ("0" + (s % 60)).slice(-2) +
      ": the loadmaster " + (ASK_SAFE[decSafe] ? "will " + ASK_SAFE[decSafe].charAt(0).toLowerCase() + ASK_SAFE[decSafe].slice(1) + "." :
      "chooses \u201c" + (DEC_LABELS[decSafe] || decSafe) + "\u201d (never an abort).");
  }
  setInterval(tickDecision, 1000);

  function renderMonitor(live) {
    var a = S.arrival || {}, ph;
    if (live && !(live.phase === "done" && !live.unload && !live.inspection)) {
      ph = (live.unload ? "UNLOADING" + (live.stop ? " AT " + live.stop : "") : "LOADING") + " · " + ({opening: "DOORS OPENING", loading: live.unload ? "COMING OFF" : "GOING ON",
            closing: "DOORS CLOSING", done: live.unload ? "COMPLETE" : "COMPLETE"}[live.phase] || live.phase.toUpperCase());
      if (live.support && !live.support.ready) ph += " · WAITING FOR " + (live.support.kind === "jack" ? "THE NOSE GEAR JACK" : "THE TEMPORARY TIEDOWN");
      if (live.paused_why) ph = "PAUSED · " + live.paused_why;
      else if (live.hold) ph = "PAUSED BY " + String(live.hold.by || "").toUpperCase();
      if (live.decision) ph = "WAITING FOR YOUR DECISION";
      if (live.tipped) ph = "ON ITS TAIL";
    } else if (S.status === "done") {
      ph = {origin: (a.leg > 1 ? "THROUGH CARGO ABOARD" : "LOADED") + " · WAITING FOR THE FLIGHT" +
            (stops().length > 2 && !draft.stops ? " TO " + stops()[a.leg || 1] : ""),
            airborne: "AIRBORNE" + (stops().length > 2 && !draft.stops ? " FOR " + stops()[a.leg || 1] : ""), landed: "LANDED · WAITING FOR: " +
            ((a.waiting || []).join(", ") || "..."), unloaded: "UNLOADED", unload_aborted: "UNLOADING ABORTED"}[a.stage] || "LOADED";
    } else ph = {draft: "PLANNING", finished: "PLAN FINISHED · READY TO LOAD", loading: "LOADING"}[S.status] || "";
    var cls = live && (live.decision || live.tipped) ? "alert" : (live && live.paused_why ? "warn" : "");
    $("mon-phase").textContent = ph;
    $("mon-phase").className = "mon-phase " + cls;
    var eta = "";
    if (live && live.remaining_s != null && live.phase !== "done") {
      eta = "DONE ~" + new Date(Date.now() + live.remaining_s * 1000).toISOString().substr(11, 5) + "Z (" +
        Math.max(1, Math.round(live.remaining_s / 60)) + " MIN" + (live.speed > 1 ? " AT x" + live.speed : "") + ")";
    }
    $("mon-eta").textContent = eta;
    var m = $("mon-modal");
    m.hidden = !(live && live.decision);
  }

  var lastLine = "";        // (Mats 2026-11-29) the newest loading message, for the top bar's status
  function gotEvents(evs) {
    var log = $("cg-log"), news = [];
    evs.forEach(function (e) {
      lastEvent = Math.max(lastEvent, e.id);
      if (e.id >= lastEvent) lastLine = new Date(e.t * 1000).toISOString().substr(11, 8) + "Z " + e.text;
      var t = new Date(e.t * 1000).toISOString().substr(11, 8);
      var li = h("li", {"class": e.kind + (worthNotice(e) ? " notice" : "")}, t + "Z " + e.text);   // (Mats: highlighted)
      log.insertBefore(li, log.firstChild);
      if (CFG.monitor && monPrimed && worthToast(e)) toast(e);
      if (monPrimed && worthNotice(e)) news.push(e.text);
    });
    notify(news);
    if (evs.length) renderWhy();
    monPrimed = true;
    while (log.children.length > 400) log.removeChild(log.lastChild);
  }

  function renderLive() {
    renderWhy();
    var mode = CFG.mode, card = $("cg-loadcard"), live = S.live, st = S.status;
    // who made it and changed it, and what changed
    var by = $("cg-by");
    by.textContent = S.updated_by ? "Last changed by " + S.updated_by + " (" + (S.updated_at || "") + "Z)" +
      (S.template ? ", made by " + (S.template.created_by || "?") : "") : "";
    var tb = $("cg-changes");
    tb.innerHTML = "";
    (S.changes || []).forEach(function (c) {
      var tr = h("tr");
      [c.at + "Z", c.user || "", c.text].forEach(function (v) { tr.appendChild(h("td", {}, v)); });
      tb.appendChild(tr);
    });
    card.hidden = mode === "template";
    $("b-start").hidden = st === "loading" || st === "done";
    // (Mats) planning needs no simulator; loading does
    var nosim = S.sim.chosen === false;
    $("b-start").disabled = !S.sim.usable || st !== "finished" || nosim;
    $("b-start").textContent = nosim ? "Choose the simulator first" : (st === "finished" ? "Clear ground crew to load" : "Finish the plan first");
    $("b-preloaded").hidden = st !== "finished" || mode === "template";
    $("b-preloaded").disabled = !S.sim.usable || nosim;
    $("b-abort").hidden = !(st === "loading" || (live && live.unload && live.phase !== "done"));
    // (Mats) Pause / Resume: no new ULD starts while paused, what's under way finishes
    var holdable = live && live.phase !== "done" && live.phase !== "aborted" && (st === "loading" || live.unload);
    // (Mats 2026-11-29) Pause is one of the speeds: choosing a speed again resumes
    var po = $("l-speed").querySelector('option[value="pause"]');
    if (po) po.disabled = !holdable || !!S.sim.readonly;
    $("b-abort").textContent = live && live.unload ? "Abort unloading" : "Abort loading";
    // (Mats) a Trip's unloading: the next leg loaded straight after, its doors left open
    var nl = S.next_leg, tl = $("l-thenload");
    if (tl) {
      tl.hidden = !(live && live.unload && live.phase !== "done" && live.phase !== "aborted" && nl) || !!S.sim.readonly;
      if (!tl.hidden) {
        $("b-thenload").checked = !!live.then_load;
        $("b-thenload").disabled = !S.sim.usable;
        $("t-thenload").textContent = "Then load leg " + nl.leg + (live.then_load && nl.status !== "finished" ?
          " (finish its plan first)" : "");
      }
    }
    if (live && live.unload && live.then_load) thenLoadSeen = S.plan_id;
    // ... and when it has started: its page
    if (thenLoadSeen === S.plan_id && S.flight && S.flight.completed_at && nl && nl.status === "loading") {
      thenLoadSeen = null;
      location.href = (CFG.root || "") + "/leg/" + nl.leg + (CFG.monitor ? "/monitor" : "");
    }
    $("b-abort").disabled = !S.sim.usable;
    // (Mats) a tail tip on demand, for any aircraft, while loading or unloading is going on
    $("b-tip").hidden = !(live && live.phase !== "done" && !live.tipped && !live.strut);
    $("b-tip").disabled = !S.sim.usable;
    var psx = $("cg-psx");
    if (mode === "virtual") { psx.className = "cg-psx"; psx.textContent = "SIMULATED AIRCRAFT: weights, CG and doors move on the simulated 747F below."; }
    else if (S.psx && S.psx.allowed) {
      psx.className = "cg-psx";
      psx.textContent = "PSX: WEIGHTS AND DOORS WILL MOVE (frankenpush allows loading)" +
        (st === "finished" ? (draft.loads.some(function (l) { return l.aboard; }) ?
          " -- loading starts by setting PSX's ZFW to the through cargo aboard" :
          " -- loading starts by setting PSX's ZFW to the empty aircraft") : "") +
        (S.psx.zfw_kg ? " -- PSX now: ZFW " + W(S.psx.zfw_kg) + "" + (S.psx.cg_pct_mac != null ? ", CG " + S.psx.cg_pct_mac + " % MAC" : "") : "");
    } else { psx.className = "cg-psx sim"; psx.textContent = "SIMULATED ONLY: frankenpush doesn't allow loading (its \"allow loading\" option is off), so PSX's weights and doors won't move."; }
    var dec = $("cg-decision");
    dec.hidden = !(live && live.decision);
    renderDecisionModal(live);
    dec.innerHTML = "";
    if (live && live.decision) {
      dec.appendChild(h("div", {}, live.decision.text));
      live.decision.options.forEach(function (o) {
        var b = h("button", {}, DEC_LABELS[o] || o);
        b.addEventListener("click", function () {
          if (o === "abort" && !confirm("Abort the loading?")) return;
          if (o === "offload" && !offloadIds().length) {
            // (Mats: pressing it with nothing chosen did nothing, and the loading stayed stuck)
            msg("First choose the ULDs to take off in the offload list (under the door cards), then press Offload selected.");
            var sel = $("o-sel"); if (sel && sel.scrollIntoView) sel.scrollIntoView({block: "center"});
            return;
          }
          loadAct(o, o === "offload" ? offloadIds() : undefined);
        });
        dec.appendChild(b);
      });
    }
    var doors = $("cg-doors");
    doors.innerHTML = "";
    var osel = $("o-sel"), keep = offloadIds();
    osel.innerHTML = "";
    if (live) {
      Object.keys(live.doors).forEach(function (d) {
        var x = live.doors[d], div = h("div", {"class": "cg-door " + x.state});
        div.appendChild(h("b", {}, DOORS[d] + ": " + x.state.toUpperCase()));
        div.appendChild(h("div", {}, x.job ? (x.dir === "in" ? "LOADING " + x.job : "OFFLOADING " + x.job + " (" + x.stage + ")") :
          (x.state === "open" && !x.loader ? "LOADER DRIVING UP" : "")));
        div.appendChild(h("div", {}, x.queue.length ? "NEXT: " + x.queue.slice(0, 6).join(", ") + (x.queue.length > 6 ? " ..." : "") : ""));
        if (x.broken_s != null) {
          div.className += " broken";
          div.appendChild(h("div", {"class": "cg-broken"}, (x.replacement ? "REPLACEMENT LOADER COMING" : "LOADER BROKEN -- REPAIR") +
            " ~" + Math.max(1, Math.round(x.broken_s / 60)) + " MIN"));
          if (!x.replacement && S.sim.usable) {
            var rb = h("button", {"class": "cg-quiet"}, "Call a replacement loader (~8 min)");
            rb.addEventListener("click", function () { loadAct("replace_loader", [d]); });
            div.appendChild(rb);
          }
        }
        doors.appendChild(div);
      });
      var p = live.progress;
      $("cg-progress").firstChild.style.width = (p.total ? 100 * p.aboard / p.total : 0) + "%";
      var w = live.weights;
      var ph = live.unload ? {opening: "OPENING", loading: "UNLOADING", done: "UNLOADED"}[live.phase] || live.phase.toUpperCase()
        : live.phase.toUpperCase();
      $("cg-weights").textContent = ph + " · " + p.aboard + "/" + p.total + (live.unload ? " off" : " aboard") + " · ZFW " +
        W(w.zfw_kg) + " · ZFW CG " + w.zfw_pct + " % MAC · simulated time " + Math.floor(live.t / 60) + " min" +
        (live.speed > 1 ? " (x" + live.speed + ")" : "") + (live.lmc.length ? " · LMC " + live.lmc.length : "");
      if (live.remaining_s != null) {
        var eta = new Date(Date.now() + live.remaining_s * 1000).toISOString().substr(11, 5);
        $("cg-weights").textContent += " · ESTIMATED COMPLETE " + eta + " UTC (IN ~" +
          Math.max(1, Math.round(live.remaining_s / 60)) + " MIN" + (live.speed > 1 ? " AT x" + live.speed : "") + ")" +
          (live.decision || live.paused_why ? " IF IT CARRIES ON" : "");
      }
      if (live.paused_why) $("cg-weights").textContent = "PAUSED: " + live.paused_why + " · " + $("cg-weights").textContent;
      if (live.fuel && live.fuel.kg != null && !live.unload)
        $("cg-weights").textContent += " · FUEL " + W(live.fuel.kg).toUpperCase() + " (" + {unknown: "FUELLING NOT SEEN",
          fuelling: "FUELLING", done: "FUELLING COMPLETE"}[live.fuel.state] + ")";
      if (live.sheet_wait) {
        var insp = live.inspection || {}, openF = (insp.findings || []).some(function (f) { return f.state !== "fixed"; });
        $("cg-weights").textContent += " · LOADSHEET HELD UNTIL " + (insp.state === "inspecting" || openF ?
          "THE CARGO INSPECTION" + (live.fuel && live.fuel.state === "fuelling" ? " AND FUELLING ARE" : " IS") :
          "FUELLING IS") + " COMPLETE";
      }
      if (document.activeElement !== $("l-speed")) $("l-speed").value = live.hold ? "pause" : String(live.speed);   // (not while choosing)
      if (document.activeElement !== $("l-teams")) $("l-teams").value = String(live.teams);
      if (document.activeElement !== $("l-crew") && live.crew) $("l-crew").value = live.crew;
      if (document.activeElement !== $("l-trouble") && live.trouble) $("l-trouble").value = live.trouble;
      var sec = Object.keys(live.securing || {});
      if (sec.length) $("cg-weights").textContent += " · SECURING: " + sec.map(function (i) {
        return i + (live.securing[i] === "waiting" ? " (WAITING FOR A TEAM)" : ""); }).join(", ");
      var ids = live.aboard.concat([].concat.apply([], Object.keys(live.doors).map(function (d) { return live.doors[d].queue; })));
      ids.filter(function (v, i) { return ids.indexOf(v) === i && live.offloaded.indexOf(v) < 0; }).forEach(function (i) {
        var op = h("option", {value: i}, i + (live.aboard.indexOf(i) >= 0 ? " (aboard)" : " (to come)"));
        if (keep.indexOf(i) >= 0) op.selected = true;
        osel.appendChild(op);
      });
    } else {
      $("cg-progress").firstChild.style.width = "0";
      $("cg-weights").textContent = st === "finished" ? "Ready to load." : "";
    }
    $("b-offload").disabled = !live || !S.sim.usable;
    document.querySelector(".cg-offload").hidden = !!(live && live.unload);
    dec.querySelectorAll("button").forEach(function (b) { b.disabled = !S.sim.usable; });
    drawPlan();
    $("l-speed").disabled = !S.sim.usable || (st !== "finished" && st !== "loading" && st !== "done");
    $("l-teams").disabled = $("l-speed").disabled;
    $("l-crew").disabled = $("l-trouble").disabled = !S.sim.usable || (st !== "finished" && st !== "loading" && st !== "done");
    renderInspection(live);
    renderArrival(live);
    if (CFG.monitor) renderMonitor(live);
    var sh = $("b-sheet"), sheet = (S.live && S.live.sheet) || {};
    sh.hidden = CFG.mode === "template" || S.status !== "done";
    sh.href = CFG.base + "/loadsheet/" + S.plan_id;
    sh.textContent = sheet.accepted_by ? "Final loadsheet (accepted)" : (sheet.issued ? "Final loadsheet -- to accept" :
      "Final loadsheet (not issued yet)");
    renderVirtual();
    var tip = !!(live && live.tipped);
    $("cg-tipover").hidden = !tip;
    if (tip) {
      $("b-strut").hidden = !S.sim.usable || !!S.sim.readonly;
      $("cg-tipwhy").textContent = "ZFW " + W(live.weights.zfw_kg) + " at " + live.weights.zfw_pct + " % MAC" +
        (S.virtual ? ", fuel " + W(S.virtual.fuel_kg) + "" : "");
    }
  }

  function renderArrival(live) {
    var box = $("cg-arrival"), a = S.arrival, unloading = live && live.unload;
    box.hidden = CFG.mode === "template" || S.status !== "done" || !a || (unloading && live.phase !== "done");
    $("b-unrep").hidden = !(live && live.unload);
    $("b-unrep").href = CFG.base + "/unload/" + S.plan_id;
    $("b-docs").hidden = ["b-lir", "b-sheet", "b-unrep"].every(function (id) { return $(id).hidden; });
    if (box.hidden) return;
    var text = {origin: "at the origin -- unloading starts by itself after the flight, once parked at the destination " +
                        "(parking brake on, all engines off, beacon off).",
                airborne: "airborne -- unloading starts after landing, once parked.",
                landed: "landed -- waiting for: " + ((a.waiting || []).join(", ") || "...") + ".",
                unloaded: "unloaded.", unload_aborted: "unloading aborted."}[a.stage] || a.stage;
    var st = stops(), leg = a.leg || 1;
    if (!draft.stops && st.length > 2 && a.stage !== "unloaded" && a.stage !== "unload_aborted") {
      // (multi-stop) which stop is next, and what comes off there
      var here = st[leg], n = (S.plan.loads || []).filter(function (ld) { return destOf(ld) === here; }).length;
      text = (leg > 1 ? "unloading at " + st[leg - 1] + " done; " : "") + "next stop " + here + " (" +
        (leg < st.length - 1 ? n + " ULD off there, the rest stays aboard" : "everything comes off") + ") -- " + text;
    }
    if (a.no_switches) text += " (This sim's frankenpush doesn't report the parking brake, engines or beacon -- " +
      "1.8.0 does: standing still for a minute counts as parked.)";
    if (a.error) text += " Couldn't start: " + a.error;
    $("a-text").textContent = text;
    $("b-unload").hidden = a.stage === "unloaded" || !!S.sim.readonly;
    $("b-unload").disabled = !S.sim.usable;
    // (multi-stop) after an intermediate stop: the next leg's plan, for adding cargo here
    $("b-nextleg").hidden = !(a.stage === "origin" && (a.leg || 1) > 1) || !!S.sim.readonly;
    $("b-nextleg").disabled = !S.sim.usable;
  }

  function renderInspection(live) {
    var box = $("cg-inspect"), ins = (live && live.inspection) || {state: "none", findings: []};
    box.hidden = !(live && !live.unload && (live.phase === "done" || (ins.state && ins.state !== "none"))) ||
      !!(S.arrival && S.arrival.stage && S.arrival.stage !== "origin");          // (not once the aircraft has left)
    if (box.hidden) return;
    var busy = ins.state === "inspecting" || ins.findings.some(function (f) { return f.state === "fixing"; });
    var open = ins.findings.filter(function (f) { return f.state === "open"; });
    $("i-status").textContent = ins.state === "inspecting" ? "-- the crew is walking the main deck ..." :
      (ins.state === "none" ? "-- not inspected yet." : (open.length ? "-- " + open.length + " open finding" +
        (open.length > 1 ? "s" : "") + "." : (busy ? "-- the ground crew is fixing it ..." : "-- satisfactory.")));
    $("b-inspect").disabled = busy || !S.sim.usable;
    $("b-inspect").textContent = ins.state === "none" ? "Crew: inspect the cargo" : "Crew: inspect again";
    var ul = $("i-findings");
    ul.innerHTML = "";
    ins.findings.forEach(function (f) {
      var li = h("li", {"class": f.state}, f.id + " at " + f.pos + ": " + f.text +
        (f.state === "fixing" ? " (GROUND CREW FIXING)" : (f.state === "fixed" ? " (FIXED)" : "")));
      if (f.state === "open" && S.sim.usable) {
        var b = h("button", {}, "Ask ground crew to fix");
        b.addEventListener("click", function () { loadAct("fix", [f.id]); });
        li.appendChild(b);
      }
      ul.appendChild(li);
    });
    $("b-fixall").hidden = open.length < 2;
    $("b-fixall").disabled = !S.sim.usable;
  }

  function offloadIds() {
    return Array.prototype.filter.call($("o-sel").options, function (o) { return o.selected; }).map(function (o) { return o.value; });
  }

  var thenLoadSeen = null;           // (the leg whose unloading is to load the next leg straight after)
  function loadAct(action, ids) {
    var body = {action: action, version: S.version};
    if (action === "then_load") body.on = $("b-thenload").checked;
    if (ids) body.ids = ids;
    if (action === "start" || action === "speed") body.speed = Number($("l-speed").value) || 1;
    if (action === "already_loaded") body.speed = Number($("l-speed").value) || 1;
    if (action === "start" || action === "already_loaded" || action === "teams") body.teams = Number($("l-teams").value);
    if (action === "start") { body.crew = $("l-crew").value; body.trouble = $("l-trouble").value; }
    if (action === "crew") body.ids = [$("l-crew").value];
    if (action === "trouble") body.ids = [$("l-trouble").value];
    return request("POST", "/loading", body).then(function (resp) { msg(""); apply(resp, true); reload(false); })
      .catch(failed);
  }

  function renderVirtual() {
    var v = S.virtual, card = $("cg-vcard");
    card.hidden = !v;
    if (!v) return;
    var pw = $("v-power");
    pw.innerHTML = "";
    pw.appendChild(h("div", {}, "GROUND POWER: " + (v.ext_power === "available" ? "PLUGGED IN (EXT PWR AVAIL)" : "NONE")));
    pw.appendChild(h("div", {}, "APU: " + v.apu.toUpperCase() + (v.apu === "running" ? " (APU GEN AVAIL)" : "")));
    pw.appendChild(h("div", {"class": v.power_ok ? "on" : "off"}, v.power_ok ? "DOORS AND CARGO HANDLING SYSTEM POWERED" : "NO POWER: " + v.power_why));
    ["v-ext", "v-apu", "v-refuel", "v-planned", "v-stop", "v-fuel", "v-aftcg", "v-zfw", "v-zfwcg", "v-setzfw"].forEach(function (id) { $(id).disabled = !!S.sim.readonly; });
    $("v-aftcg").disabled = !!S.sim.readonly || g_strut(v);
    $("v-ext").textContent = v.ext_power === "available" ? "Disconnect ground power" : "Plug in ground power";
    $("v-apu").textContent = v.apu === "off" ? "APU start" : "APU stop";
    var fl = $("v-flight");
    fl.innerHTML = "";
    fl.appendChild(h("div", {}, v.flying ? "AIRBORNE" : "ON THE GROUND"));
    fl.appendChild(h("div", {}, "PARKING BRAKE " + (v.parking_brake ? "SET" : "OFF") + " · ENGINES " +
      (v.engines ? v.engines + " RUNNING" : "OFF") + " · BEACON " + (v.beacon ? "ON" : "OFF")));
    $("v-brake").textContent = v.parking_brake ? "Release parking brake" : "Set parking brake";
    $("v-engines").textContent = v.engines ? "Shut down engines" : "Start engines";
    $("v-beacon").textContent = v.beacon ? "Beacon off" : "Beacon on";
    $("v-fly").disabled = !!S.sim.readonly || v.flying || S.status === "loading";
    ["v-brake", "v-engines", "v-beacon"].forEach(function (id) { $(id).disabled = !!S.sim.readonly || v.flying; });
    if (!$("v-arrfuel").value && S.plan) $("v-arrfuel").placeholder = "fuel at arrival kg (e.g. " +
      fmt(Math.round((S.plan.fuel_planned || 0) * 0.15)) + ")";
    var vd = $("v-doors");
    vd.innerHTML = "";
    Object.keys(v.doors).forEach(function (d) {
      vd.appendChild(h("div", {"class": v.doors[d]}, d.replace("_", " ").toUpperCase() + ": " + v.doors[d].toUpperCase() +
        (v.doors_want[d] !== v.doors[d] && v.doors[d] !== "moving" ? " (WANTED " + v.doors_want[d].toUpperCase() + ")" : "")));
    });
    var g = v.gross, wb = $("v-wb");
    wb.innerHTML = "";
    [["ZFW", W(v.zfw_kg) + ", CG " + v.zfw_pct + " % MAC"], ["Fuel", W(v.fuel_kg) + "" +
      (v.refuel_to != null ? " (truck: to " + fmt(v.refuel_to) + ")" : "")],
     ["Gross", W(g.weight_kg) + ", CG " + g.cg_pct_mac + " % MAC"], ["Nose gear", W(g.nose_gear_kg) + " (max " + Wn(g.max_nose_kg) + ")"],
     ["Aft limit on the ground", g.aft_limit_pct + " % MAC"]].forEach(function (r) {
      var p = h("div", {"class": "cg-result-line"}); p.appendChild(h("b", {}, r[0] + ": ")); p.appendChild(document.createTextNode(r[1])); wb.appendChild(p);
    });
    if (g.tipped) wb.appendChild(h("div", {"class": "cg-tip"}, "THE AIRCRAFT IS SITTING ON ITS TAIL!"));
    else if (g.tip_risk) wb.appendChild(h("div", {"class": "cg-tip"}, "TAIL TIP RISK: CG AFT OF THE GROUND LIMIT"));
    if (g.nose_overloaded) wb.appendChild(h("div", {"class": "cg-tip"}, "NOSE GEAR OVERLOADED"));
    // a CG bar: forward ground limit .. tip, with the gross CG
    var gz = $("v-gauge"), lo = 0, hi = 50, GW = 600;
    function X(p) { return 10 + (GW - 20) * (Math.max(lo, Math.min(hi, p)) - lo) / (hi - lo); }
    var svg = el("svg", {viewBox: "0 0 " + GW + " 60", preserveAspectRatio: "none"});
    svg.appendChild(el("rect", {x: X(8), y: 18, width: X(g.aft_limit_pct) - X(8), height: 14, fill: "#e8f3e8"}));
    svg.appendChild(el("rect", {x: X(g.aft_limit_pct), y: 18, width: X(hi) - X(g.aft_limit_pct), height: 14, fill: "#fde3e1"}));
    svg.appendChild(el("line", {x1: X(g.cg_pct_mac), x2: X(g.cg_pct_mac), y1: 10, y2: 40, stroke: "#14283d", "stroke-width": 3}));
    svg.appendChild(el("line", {x1: X(v.zfw_pct), x2: X(v.zfw_pct), y1: 14, y2: 36, stroke: "#1565c0", "stroke-width": 2, "stroke-dasharray": "3 2"}));
    [0, 10, 20, 30, 40, 50].forEach(function (p) { svg.appendChild(el("text", {x: X(p) - 6, y: 54, "class": "axis", "font-size": 10}, p + "%")); });
    svg.appendChild(el("text", {x: X(g.cg_pct_mac) + 4, y: 12, "font-size": 10}, "CG " + g.cg_pct_mac));
    gz.innerHTML = "";
    gz.appendChild(svg);
    var pr = $("v-printer");
    pr.textContent = v.printouts.map(function (p) { return p.text; }).join("\n");
    pr.scrollTop = pr.scrollHeight;
    var vl = $("v-log");
    vl.innerHTML = "";
    v.log.slice().reverse().forEach(function (e) { vl.appendChild(h("li", {}, new Date(e.t * 1000).toISOString().substr(11, 8) + "Z " + e.text)); });
  }

  function g_strut(v) { return !!(v.gross && v.gross.strut); }

  function vAct(action, kg, pct, reg) {
    var body = {action: action};
    if (kg != null) body.kg = kg;
    if (pct != null) body.pct = pct;
    if (reg != null) body.registration = reg;
    return request("POST", "/aircraft", body).then(function (resp) {
      if (action === "airframe") { apply(resp, true); return; }
      S.virtual = resp.virtual; renderVirtual();
    }).catch(function (e) { msg(e.message); renderAircraft(); });
  }

  // -- wiring -----------------------------------------------------------------------------------------------------
  function init() {
    $("cg-uldx").addEventListener("click", closeUld);
    $("cg-uld").addEventListener("click", function (ev) { if (ev.target === $("cg-uld")) closeUld(); });
    document.addEventListener("keydown", function (ev) { if (ev.key === "Escape" && uldOpen) closeUld(); });
    // (Mats 2026-11-29) the leg title opens the Trip's legs, to switch to another one
    var closeLegs = function () { $("cg-legs").hidden = true; };
    $("b-legs").addEventListener("click", function () {
      var list = $("cg-leglist");
      list.innerHTML = "";
      (CFG.legs || []).forEach(function (l) {
        var a = h("a", {href: (CFG.root || "") + "/leg/" + l.leg, "class": "cg-legitem" + (l.leg === CFG.flight_id ? " cur" : "")},
                  "Leg " + l.leg + ": " + l.route.replace("-", " - ") + (l.callsign ? " · " + l.callsign : "") +
                  " · " + ({draft: "planning", finished: "plan finished", loading: "loading", done: "loaded"}[l.status] || l.status));
        list.appendChild(a);
      });
      $("cg-legs").hidden = false;
    });
    $("cg-legsx").addEventListener("click", closeLegs);
    $("cg-legs").addEventListener("click", function (ev) { if (ev.target === $("cg-legs")) closeLegs(); });
    document.addEventListener("keydown", function (ev) { if (ev.key === "Escape") closeLegs(); });
    $("b-sheetaccept").addEventListener("click", function () {
      request("POST", "/loadsheet/" + S.plan_id + "/accept", {}).then(function () { reload(false); })
        .catch(function () { reload(false); });
    });
    // (Mats 2026-11-29) the Documents popup: the LIR, loadsheet and unloading report that exist
    var closeDocs = function () { $("cg-docs").hidden = true; };
    $("b-docs").addEventListener("click", function () { $("cg-docs").hidden = false; });
    $("cg-docsx").addEventListener("click", closeDocs);
    $("cg-docs").addEventListener("click", function (ev) { if (ev.target === $("cg-docs") || ev.target.tagName === "A") closeDocs(); });
    document.addEventListener("keydown", function (ev) { if (ev.key === "Escape") closeDocs(); });
    // (Mats 2026-11-29) the Settings popup: printer, notifications, the ground crew and the cargo's trouble
    if ($("b-settings")) {
      var closeSet = function () { $("cg-settings").hidden = true; };
      $("b-settings").addEventListener("click", function () { renderPrinter(); $("cg-settings").hidden = false; });
      $("cg-setx").addEventListener("click", closeSet);
      $("cg-settings").addEventListener("click", function (ev) { if (ev.target === $("cg-settings")) closeSet(); });
      document.addEventListener("keydown", function (ev) { if (ev.key === "Escape") closeSet(); });
    }
    initNotify();
    var sel = $("p-name");
    Object.keys(CFG.presets).forEach(function (k) { sel.appendChild(h("option", {value: k}, CFG.presets[k])); });
    $("b-preset").addEventListener("click", function () { act("/preset", {name: sel.value}); });
    if ($("b-fill")) $("b-fill").addEventListener("click", function () { act("/preset", {name: "fill"}); });
    // (Mats) the same loads rearranged for a very forward or aft CG (the server searches; Undo takes it back)
    [["b-fwdcg", "fwd"], ["b-aftcg", "aft"]].forEach(function (b) {
      $(b[0]).addEventListener("click", function () {
        remember();
        msg("Rearranging ...");
        act("/rearrange", {mode: b[1]});
      });
    });
    // (Mats) CONAIR's own special cargo, one at a time
    Object.keys(CFG.specials || {}).forEach(function (k) { $("p-special").appendChild(h("option", {value: k}, CFG.specials[k].label)); });
    $("b-special").addEventListener("click", function () {
      var sp = (CFG.specials || {})[$("p-special").value];
      if (!sp) return;
      var base = $("p-special").value === "fish" ? "FISH" : "SARC", n = 1, ids = draft.loads.map(function (x) { return x.id; });
      while (ids.indexOf(base + n) >= 0) n++;
      remember();
      draft.loads.push(Object.assign({}, sp.load, {id: base + n}));
      changed(true);
    });
    $("b-add").addEventListener("click", function () {
      var n = 1, ids = draft.loads.map(function (x) { return x.id; });
      while (ids.indexOf("L" + n) >= 0) n++;
      remember();
      draft.loads.push({id: "L" + n, uld: "PMC", kg: 3000, h: 96, code: "GEN", desc: "General cargo"});
      changed(true);
    });
    $("b-clear").addEventListener("click", function () {
      if (draft.loads.length && confirm("Remove every load?")) {
        remember(); draft.loads = draft.loads.filter(function (l) { return l.aboard; }); changed(true);   // (not the through cargo)
      }
    });
    $("f-sim").addEventListener("change", function () {
      var sid = Number($("f-sim").value);
      if (S.status === "done" && !confirm("The cargo is already loaded. Change the simulator? Make sure the new one has the expected ZFW.")) {
        renderSim(); return;
      }
      act("/status", {action: "simulator", sim_id: sid});
    });
    ["f-tail", "f-dow", "f-mzfw", "f-mtow"].forEach(function (id) { $(id).addEventListener("change", saveAircraft); });
    [["f-sup", "suprnmry"]].forEach(function (f) {
      $(f[0]).addEventListener("change", function () {
        remember();
        var v = $(f[0]).value === "" ? 0 : Number($(f[0]).value);
        if (f[1] !== "suprnmry" && UNIT() === "lb") v = Math.round(v / LB);          // (typed in lb, kept in kg)
        if (v) draft[f[1]] = v; else delete draft[f[1]];
        changed(true);
      });
    });
    [["f-airline", "airline"], ["f-callsign", "callsign"]].forEach(function (f) {
      $(f[0]).addEventListener("change", function () { remember(); draft[f[1]] = $(f[0]).value; changed(true); });
    });
    [["f-flight", "flight"], ["f-route", "route"], ["f-rem", "fuel_remaining"], ["f-plan", "fuel_planned"]].forEach(function (f) {
      $(f[0]).addEventListener("change", function () {
        if (S.status === "loading" && f[1] === "fuel_planned") {
          var kgp = Math.round(Number($(f[0]).value) / (UNIT() === "lb" ? LB : 1));
          request("POST", "/loading", {action: "fuel", kg: kgp}).then(function (resp) { msg(""); apply(resp, true); reload(false); })
            .catch(function (e) { failed(e); renderFields(); });
          return;
        }
        if (S.status === "finished" && f[1].indexOf("fuel") === 0) {
          // (Mats) the fuel can change until loading starts: a finished plan is checked again on the server
          var kg = function (id) { return Math.round(Number($(id).value) / (UNIT() === "lb" ? LB : 1)); };
          act("/status", {action: "fuel", fuel_remaining: kg("f-rem"), fuel_planned: kg("f-plan")});
          return;
        }
        remember();
        draft[f[1]] = f[1].indexOf("fuel") === 0 ? Math.round(Number($(f[0]).value) / (UNIT() === "lb" ? LB : 1)) :
          $(f[0]).value;
        changed(true);
      });
    });
    $("f-tiedown").addEventListener("change", function () { remember(); draft.tiedown = $("f-tiedown").checked; changed(true); });
    $("f-units").addEventListener("change", function () {
      remember();
      if ($("f-units").value) draft.units = $("f-units").value; else delete draft.units;
      changed(true);
    });
    $("b-finish").addEventListener("click", function () { act("/status", {action: "finish"}); });
    $("b-reopen").addEventListener("click", function () { act("/status", {action: "reopen"}); });
    $("b-new").addEventListener("click", function () {
      if (confirm(S.status === "loading" ? "Abort the loading under way and start a new flight on this simulator?" :
                  "Start a new flight on this simulator? This one stays in the planned flights.")) act("/status", {action: "new"});
    });
    // (Mats) this flight's properties and load as a new Planned Flight (no simulator, nothing loaded)
    $("b-delflight").addEventListener("click", function () {
      if (!confirm("Delete this flight (" + ((S.flight || {}).title || "") + ")? This can't be undone.")) return;
      fetch(CFG.base + "/delete", {method: "POST", credentials: "same-origin", headers: {"Accept": "application/json"}})
        .then(function (r) { if (r.ok) location.href = CFG.list; else return r.text().then(function (t) { msg(t); }); });
    });
    $("b-copy").addEventListener("click", function () {
      if (confirm("Copy this flight as a new planned flight?")) act("/status", {action: "copy"});
    });
    document.addEventListener("keydown", function (e) {
      if (e.key === "Escape" && selected) select(selected);
      var a = document.activeElement;
      if ((e.ctrlKey || e.metaKey) && e.key === "z" && !(a && (a.tagName === "INPUT" || a.tagName === "SELECT"))) {
        e.preventDefault(); doUndo();
      }
    });
    $("b-undo").addEventListener("click", doUndo);
    $("b-undo").disabled = true;
    $("b-go").addEventListener("click", function () { $("b-start").click(); });
    // loading, the simulated aircraft
    var sp = $("l-speed");
    sp.appendChild(h("option", {value: "pause"}, "Pause"));
    (CFG.speeds || [1]).forEach(function (v) { sp.appendChild(h("option", {value: v}, v === 1 ? "Real time" : "x" + v)); });
    sp.value = "1";
    sp.addEventListener("change", function () {
      if (sp.value === "pause") { loadAct("hold"); return; }
      if (S.live && S.live.hold) { loadAct("resume").then(function () { loadAct("speed"); }); return; }
      if (S.status === "loading" || S.status === "done") loadAct("speed");
    });
    var tm = $("l-teams");
    (CFG.teams || [2]).forEach(function (v) { tm.appendChild(h("option", {value: v}, String(v))); });
    tm.value = "2";
    tm.addEventListener("change", function () { if (S.status === "loading" || S.status === "done") loadAct("teams"); });
    ["crew", "trouble"].forEach(function (k) {
      $("l-" + k).addEventListener("change", function () { if (S.status === "loading" || S.status === "done") loadAct(k); });
    });
    $("b-start").addEventListener("click", function () {
      if (!confirm("Clear the ground crew to start loading " + S.sim.name + "?")) return;
      if (window.Notification && Notification.permission === "default") Notification.requestPermission();
      loadAct("start");
    });
    $("b-preloaded").addEventListener("click", function () {
      if (!confirm("Take the cargo in this plan as already aboard " + S.sim.name + " (loaded on another sim, or only the " +
          "approach and landing flown here)? There is no loading: frankencargo waits for the arrival and unloads it there. " +
          "PSX's weights stay as they are until unloading starts.")) return;
      if (window.Notification && Notification.permission === "default") Notification.requestPermission();
      loadAct("already_loaded");
    });
    $("b-strut").addEventListener("click", function () { loadAct("strut"); });
    $("b-tip").addEventListener("click", function () {
      if (confirm("Simulate an aft-CG event? An unlocked pallet rolls aft and the aircraft sits on its tail (on a PSX " +
          "aircraft frankencargo shows it and frankenpush raises its warning; PSX itself never tips).")) loadAct("tip");
    });
    $("b-inspect").addEventListener("click", function () { loadAct("inspect"); });
    $("b-fixall").addEventListener("click", function () { loadAct("fix"); });
    if ($("b-thenload")) $("b-thenload").addEventListener("change", function () { loadAct("then_load"); });
    $("b-abort").addEventListener("click", function () {
      if (S.live && S.live.unload) { if (confirm("Abort the unloading? What's still aboard stays aboard.")) loadAct("unload_abort"); return; }
      if (confirm("Abort the loading?" + (CFG.mode === "virtual" ? " The simulated aircraft is emptied again." :
          " PSX's weights stay as they are now."))) loadAct("abort");
    });
    $("b-nextleg").addEventListener("click", function () {
      if (!confirm("Plan the next leg from here? The through cargo stays aboard where it is; you add the cargo for " +
          "this stop and finish the plan as usual. Unloading at the next stop then works from the new plan.")) return;
      act("/status", {action: "next_leg"});
    });
    $("b-unload").addEventListener("click", function () {
      var a = S.arrival || {};
      var q = a.stage === "landed" && !(a.waiting || []).length ? "Start unloading now?" :
        "The aircraft isn't parked at the destination yet (" + (a.stage || "?") + "). Start unloading here anyway?";
      if (confirm(q)) loadAct("unload_start");
    });
    $("b-offload").addEventListener("click", function () {
      var ids = offloadIds();
      if (ids.length && confirm("Offload " + ids.join(", ") + "?")) loadAct("offload", ids);
    });
    $("v-ext").addEventListener("click", function () { vAct(S.virtual.ext_power === "available" ? "ext_off" : "ext_on"); });
    $("v-apu").addEventListener("click", function () { vAct(S.virtual.apu === "off" ? "apu_start" : "apu_stop"); });
    $("v-refuel").addEventListener("click", function () { if ($("v-fuel").value !== "") vAct("refuel", Number($("v-fuel").value)); });
    $("v-planned").addEventListener("click", function () { vAct("refuel", (S.plan || {}).fuel_planned || 0); });
    $("v-stop").addEventListener("click", function () { vAct("refuel_stop"); });
    $("v-setzfw").addEventListener("click", function () {
      if ($("v-zfw").value === "" || $("v-zfwcg").value === "") { msg("Type a ZFW (kg) and a ZFW CG (% MAC) first."); return; }
      vAct("zfw", Number($("v-zfw").value), Number($("v-zfwcg").value));
    });
    $("v-fly").addEventListener("click", function () {
      var f = $("v-arrfuel").value !== "" ? Number($("v-arrfuel").value) : Math.round(((S.plan || {}).fuel_planned || 0) * 0.15);
      vAct("fly", f);
    });
    $("v-brake").addEventListener("click", function () { vAct(S.virtual.parking_brake ? "brake_off" : "brake_on"); });
    $("v-engines").addEventListener("click", function () { vAct(S.virtual.engines ? "engines_off" : "engines_on"); });
    $("v-beacon").addEventListener("click", function () { vAct(S.virtual.beacon ? "beacon_off" : "beacon_on"); });
    $("v-aftcg").addEventListener("click", function () {
      if (confirm("Simulate an aft-CG event? An unlocked pallet rolls aft and the aircraft sits on its tail.")) vAct("aft_cg");
    });
    if (!CFG.monitor) $("cg-decslot").appendChild($("cg-decision"));    // (the question's popup)
    if (CFG.monitor) {
      // the page's own live elements, moved into the monitor's strip and dialog (so they keep working as they are)
      ["cg-progress", "cg-weights", "cg-arrival", "cg-inspect", "cg-doors"].forEach(function (id) { $("mon-strip").appendChild($(id)); });
      $("mon-dialog-body").appendChild($("cg-decision"));
      $("mon-dialog-body").appendChild($("cg-deccount"));
      setInterval(function () { $("mon-clock").textContent = new Date().toISOString().substr(11, 8) + "Z"; }, 1000);
      // keep an iPad's screen on while it's watched (Safari 16.4+; asked again when the page comes back)
      var lock = function () { if (navigator.wakeLock && !document.hidden) navigator.wakeLock.request("screen").catch(function () {}); };
      document.addEventListener("click", lock, {once: true});
      document.addEventListener("visibilitychange", lock);
    }
    fetch(CFG.layout, {credentials: "same-origin"}).then(function (r) { return r.json(); }).then(function (lay) {
      L = lay; renderAll(); reload(false);
      setInterval(function () {
        if (!dirty && !saving && !document.hidden) reload(false);
      }, CFG.mode === "template" ? 4000 : 1500);
    });
  }
  init();
})();
