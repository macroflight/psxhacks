# frankenpilot changelog

## 0.4.4 (2026-12-10)

- **Fix: step climbs were missed when PSX never showed AT NOW**
  (FTECH1, 2026-12-09: FL300, FL320, FL340 and FL360 all went by). With
  STEP 0, PSX went from "STEP TO FL340 AT 1201Z/ 3.4NM" straight to the
  next step (or to none after the last one) without AT NOW. frankenpilot
  now also climbs when VNAV moves on while the aircraft is still at the
  old cruise level, to the level of the step point just passed (same
  rules: offline only, level in VNAV PTH, never above MAX).
- **Fix: engine anti-ice could stay ON through the engine shutdown and
  the next engine start** (EFRO, 2026-12-05). Clearing the FMC route
  while taxiing in made frankenpilot take the empty origin boxes for a
  new departure airport and end the flight early, so the shutdown at the
  gate no longer put anti-ice back to AUTO. Empty boxes are no longer an
  airport, and any shutdown on the ground (all engines off, aircraft
  stopped) puts engine and wing anti-ice back to AUTO, or off, 10 seconds
  later (it used to wait a minute). On the
  ground engine anti-ice is still only switched on once all four engines
  have been running for a minute.

## 0.4.3 (2026-11-29)

- **Fix: with the altimeters in inHg, frankenpilot never followed the
  pilot flying to STD (or back to QNH)** (FTECH1, 2026-11-29). PSX marks
  STD/QNH with a negative number in inHg, which frankenpilot didn't read
  as STD. Its log now gives the QNH in the unit the PFD shows.
- **Fix: the PFD altimeter in inHg showed 0.01 more than the pilot
  flying's** (29.68 for 29.67; FTECH1, 2026-11-29). PSX keeps the setting
  in hPa and moves it a bit less than 0.01 inHg per knob click, so
  frankenpilot now turns until its PFD shows the same figure as the pilot
  flying's, not just a value within half a step.
- **The inHg/hPa switch follows the pilot flying's**, on our PFD and on
  the ISFD (its HP/IN button). frankenpilot sets them to match before
  setting the baro.
- **Fix: the ISFD showed 0.01 inHg more than the PFDs** (29.71 for 29.70;
  FTECH1, 2026-11-29). In inHg its knob moves 0.01 inHg, not 1 hPa, per
  click; frankenpilot now turns it until it shows the PFD's figure.

## 0.4.2 (2026-11-28)

- **Fix: engine anti-ice stayed on long after the cloud in the climb.**
  Anti-ice goes back to AUTO a while after leaving cloud: 2 minutes plus
  half the time in icing conditions, at most 10. Time in cloud at the gate
  counted too (25 minutes of MSFS "in cloud" before takeoff gave the full
  10), and a cloud report at cruise, SAT -55 C, started the wait again
  (FTECH1, 2026-11-27). Only time in cloud in the air counts now, and
  cloud at SAT -40 C or colder (not icing conditions) doesn't restart it.

## 0.4.1 (2026-11-27)

- **Fix: the standby altimeter's baro was turned back and forth for ever on
  an ISFD.** The ISFD moves 1 hPa per knob click (the older standby
  altimeters 0.04 hPa), but frankenpilot turned it as if it moved 0.04:
  16 clicks each way, 1016.77 <-> 1032.77 hPa, around a QNH of 1020
  (FTECH1, 2026-11-25). It now turns by the instrument's own step, is done
  within half a click, and stops (with a warning) if it overshoots both
  ways.

## 0.4.0 (2026-11-24)

- After the ice detectors fired (>ICING NAC/WING), anti-ice stays on until
  10 minutes after their last detection, and the hold doubles (up to 40
  minutes) when they fire again soon after it went off: on FTECH2
  (2026-11-22) engine anti-ice cycled on and off every few minutes in clear
  air, with ICING NAC coming back each time.
- Wing anti-ice still on after landing goes back to AUTO (or off, on a
  manual system) in the after-landing flow at runway exit.
- Engine anti-ice goes back to AUTO (or off, on a manual system) at the
  gate: once all engines have been shut down after landing and the
  aircraft has stood still for a minute.

## 0.3.0 (2026-11-21)

- Wing anti-ice switched on at >ICING WING no longer stays on for the rest
  of the flight: the "clear of cloud" time now starts when the ice
  detectors fire (an old one, from cloud too short to count as icing, ended
  the icing in the same second, before the switch moved; live flight
  2026-11-21, wing anti-ice on from 03:17Z in clear air at FL330).
- The departure weather is checked for icing conditions every minute until
  the takeoff roll, not only once after engine start: fog rolling in, or
  the temperature dropping to 10 C, during a long taxi queue now gets
  engine anti-ice on.
- Fix: a step climb above the FMC's MAX altitude. PSX's VNAV CRZ page
  showed STEP TO FL450, AT NOW, with MAX FL445, and frankenpilot climbed
  (FTECH1, 2026-11-15). It now reads OPT, MAX and RECMD from that page
  and doesn't step above MAX ("not climbing: STEP TO FL450 is above MAX
  FL445" in the log).
- Fix: the log named a runway by its first end whatever the direction
  (FTECH1 at RJTT, 2026-11-13: "last on runway 04" after landing on 22).
  It now names the end the aircraft is moving along, and both ends
  ("04/22") when crossing a runway.
- Change: at 5,000 ft above the destination the log now also says when
  the crew had already set an autobrake and frankenpilot left it alone
  (before, nothing was logged then).

## 0.2.0 (2026-11-13)

- Change: step climbs follow one rule: never online on VATSIM; offline,
  level in VNAV PTH with A/T SPD, climb to the STEP TO level VNAV CRZ
  lists once it says AT NOW. The STEP size and the MCP altitude no longer
  matter (FTECH1, 2026-11-13: stayed at FL300 for hours with STEP 0 and
  VNAV showing a step to FL340).

- Fix: engine anti-ice could go on on the ground while engines were still
  starting: "all engines running" was N1 18 % or more, which an engine
  passes before its start is complete (FTECH1 at EFHK, 2026-11-13: ON 22 s
  before engines 3 and 4 finished). Now it waits until every start switch
  is back in, plus 60 s. Wing anti-ice is still only ever switched in flight.

- Fix: a turnaround in the same session (taxi in, shutdown, start, taxi out)
  stayed in the after-landing phase, so the next departure runway was
  "crossed" (strobes only) and the runway entry flow never ran (WorldFlight1
  at YBBN, 2026-11-10: 10 hours after landing). Now a new flight starts once
  every engine has been shut down after landing with the aircraft stopped
  for a minute, or when the FMC gets a new origin airport (headless test:
  new flight 82 s after the fuel cutoffs). The crossing log line no longer
  calls the FMC departure runway "not the departure runway".

## 0.1.1 (2026-11-10)

- Version bump so the build system publishes a fresh frankenpilot EXE with
  everything in 0.1.0. No other changes.

## 0.1.0 (2026-11-10)

- **Change: console log times are UTC**, marked with a Z (e.g. `14:05:31Z`), like every psxhacks log.

- **New add-on: frankenpilot**, a configurable virtual Pilot Monitoring that
  replaces the silent tasks of PSX's own virtual pilot (PSX keeps the
  call-outs). See docs/frankenpilot.md.
- Tested on the headless test sim with PSX's Basic situations: runway entry
  (also on runways with a displaced threshold), liftoff, thrust reduction,
  10,000 ft lights both ways, autobrake at 5,000 ft, landing, runway exit
  flow with stab trim and APU, F/D follow, the router page (master and
  slave), shared-cockpit auto on/off, fuel (>FUEL LOW CTR on a step climb),
  anti-ice (in cloud at TAT -1 C on, off 3.5 min after leaving cloud, on
  again at >ICING NAC). Not yet tested on the sim: runway crossing strobes.
- Keeps PSX's silent tasks off while active: a situation brings its own
  virtual pilot setting (every PSX Basic situation switches them on), so
  after loading one PSX's virtual pilot and frankenpilot did the same tasks.
- Anti-ice on the ground only once all four engines are running (seen on
  the real sim: engine anti-ice went ON in fog before engine start).
- Anti-ice switched on stays on through ground ops and takeoff (also with an
  engine failure): on the ground only TAT above 10 C ends icing conditions,
  the clear-of-cloud time starts at liftoff, >ANTI-ICE NAC only in flight.
- Anti-ice needs enough cloud: an auto system in flight is left in AUTO for a
  few whiffs (60 s in cloud and 60 % of the last 3 min, 2,000 ft of cloud,
  or 30 s of dense cloud), a manual system 30 s; no anti-ice in climb and
  cruise at SAT -40 C or colder or on a descent about to reach TAT 10 C.
  Tested on the headless sim (auto system, faked MSFS cloud).
- Anti-ice from the departure ATIS after engine start (fog/low visibility,
  precipitation, BKN/OVC below 3,000 ft at 10 C or colder). Tested on the
  headless sim.
- Log file per run in ~/.cache/frankenpilot/logs (10 kept) with a readable
  DECISION line for every decision (what was seen, why) and the flight
  state with every action.
- Own web page (port 9757): state and switches like the router page, the
  current log and the log files to download.
- One pair of hands: flows running at the same time move their switches one
  after the other.
- Stab trim after landing sometimes chased across 6 units and gave up (when
  it chose to overshoot first, like a pilot).
- New action `altimeters`: frankenpilot's PFD follows the pilot flying's QNH
  and STD; the standby altimeter follows each QNH, goes to STD only above
  the departure MSA and to the arrival QNH below the destination MSA (MSAs
  from frankenweather; without them it follows the pilot flying's PFD).
  Tested on the headless sim (PFD follow, standby with and without the
  departure MSA); the climb above and descent below an MSA not yet.
- Switch timing like a hand on the panel: neighbouring switches within half
  a second, further ones 1-2 s apart (packs unchanged).
- Runway entry flow as soon as the aircraft enters the FMC departure runway
  (any angle), not only when lined up; any other runway is a crossing
  (strobes only) unless you line up on it. Seen on the real sim (16R at
  YSSY was taken for a crossing while turning onto it); tested on the
  headless sim.
- Departure anti-ice check uses the departure's PSX zone weather when its
  METAR has no weather groups (frankenweather writes "RMK FRANKENWX MODEL
  WX"), seen on the real sim; tested on the headless sim.
- New action `flap_speeds` (opt-in): on flap extension the MCP speed goes to
  the flap manoeuvre speed from the selected REF (FmcAppRef) + 60/40/20/10,
  the landing flap REF + wind correction (ApproachNg), like the PFD flap
  bugs (checked against PSX's PFD for flaps 30 and 25 landings). Tested on
  the headless sim.
- New action `step_climb` (NG FMC): at VNAV's "STEP TO FLxxx / AT NOW",
  MCP altitude to that level and the altitude knob pushed, only level in
  VNAV PTH cruise, STEP not 0, MCP altitude at cruise altitude and not
  online on VATSIM. Reads VNAV CRZ 2/3 on its own side's CDU and puts the
  page back (the step isn't on the network). Tested on the headless sim
  (NG FMC): read via page switch and back to LEGS, read without switching,
  climb FL310 -> FL350, no climb while the VATSIM status was unknown.
- The master sim's VATSIM status is ignored (never on VATSIM); offline when
  a slave sim reports offline and none online.
- Knows whether the flight is online on VATSIM (any sim connected, as pilot
  or observer, per the routers' VATSIM status or the vPilot plugin); in the
  log and on its web page, for step climbs later.
- Readable log texts for the fuel and anti-ice actions; fuel pumps are
  switched one after the other.
- The thrust reduction decision says in plain words why the packs and the
  gear lever were (or weren't) moved.
- A config file that isn't valid TOML gives one readable error line (the
  file, the position and the offending line, e.g. `flap_speeds = True`)
  instead of a traceback.
- Runway exit only once the aircraft is off every runway for 3 s (PSX's
  runway data); turning onto another runway or backtracking is still on a
  runway (seen on the real sim at SCCI: the flow started while still on
  runway 07). Without runway data the old turn rule.
- After-landing flow: both inboard landing lights as taxi light when there
  is no taxi light (only the left came on), autobrake OFF, MCP speed 200 kt
  (a safe speed for the next takeoff), both F/Ds and the A/T arm switch off, radio and
  baro minimums off on both sides (new actions `exit_autobrake`,
  `exit_mcp`, `exit_minimums`). Tested on the headless sim.
- Altimeters: a QNH preselected while in STD (PFD mode 3) was taken for QNH
  and moved our PFD and the standby altimeter to QNH (seen on the real
  sim); and one sync task now follows the pilot flying's current setting,
  so quick STD/QNH flicks or clicking the baro knob no longer leave a queue
  of stale presses. Tested on the headless sim.
- Fuel paths tested on the headless sim: >FUEL PMP STB (with the
  stabilizer tank configured), >FUEL TANK/ENG; anti-ice with an auto
  system and the SAT -40 C rule. >FUEL LO STAB and >ICING WING not yet seen
  (PSX shows no >ICING WING even with heavy wing ice).
- Stab trim after landing goes to 6.0 as the pedestal indicator shows it
  (it went to StabTrim 6.1, which the indicator shows as 6.4, seen on the
  real sim). Measured on the headless sim: indicator = 0.925 x StabTrim/1000
  plus 0.71; after a test landing the indicator read 5.93. The log shows
  both.
- The runway exit decision names the last runway the aircraft was on (it
  tracks the runway through the whole rollout; it said "?" when the
  aircraft was already turning off below 30 kt). Stab trim stops within
  about 0.07 units of 6.0 on the indicator (it stopped at 6.1).
- Runway exit: our own F/D is switched off first, so F/D follow no longer
  switches it a second time (a duplicate log line).
- Fix: frankenpilot's own requests for PSX's DEMAND variables (EngParam,
  MiscFltData, GroundSpeed) never worked: they were sent before PSX's
  Lexicon arrived, as names, which PSX ignores. It only got them while
  another client (frankenweather) asked; without one it saw "not all
  engines running" with the engines at idle and skipped the
  departure-weather anti-ice check (headless test). Now asked at load3, the
  end of every welcome and situation load.
- Fix: no rules run while a situation is being loaded (between load1 and
  load3). The new situation's values arrived while the old flight's state
  was still there: loading an approach after a cruise gave "descending
  through 1150 ft = 10000 ft above the destination" and switched the
  landing lights on (headless test).
- A master sim with no slave sim connected counts as not on VATSIM (the
  master sim is never connected itself), so an unattended master sim does
  its step climbs. Before, the status stayed "unknown" and no step climb
  was done.
- New: minimums follow (`minimums`). When the pilot flying sets their radio
  or baro minimums or moves the MINS selector, frankenpilot's PFD follows
  (headless test: radio 199, baro 1650, both off, selector each time).
- Fix: minimums follow overshot on a sim with the airline option "EFIS baro
  minima in 10 ft steps" (CfgPin2Prog bit 128; WorldFlight1: the F/O's baro
  minimum went to 4,710 ft instead of 380, and kept being corrected). It now
  turns by the option's step, checks what each turn did, and stops with a
  warning if a turn moves nothing, goes the wrong way or overshoots.
- New: after runway exit the transponder goes from TA/RA (or TA) to XPDR
  (`exit_xpdr`).
