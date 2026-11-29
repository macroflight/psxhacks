"""frankencargo's standby slot: a Trip from Flight Centre, waiting to be made the active one.

Flight Centre's Cargo page sends a Trip to a sim through frankenpush, which passes it on the PSX
network as addon=FRANKENCARGO:<its uuid>:UPLOAD:<blob> (see cluster.py). Every frankencargo keeps it
in a file beside its working Trip file; only frankencargo's own web page makes it the active Trip
(Mats 2026-11-29: Flight Centre can't make it active or control the loading).
"""
import copy
import json
import logging
import os
import time

from frankencargo import trip as trip_mod

log = logging.getLogger(__name__)


def fresh(trip):
    """Return the Trip as plans to load: every leg back to its plan, nothing loaded or logged.

    (2026-11-29) A Trip sent from Flight Centre may have been simulated there, to completion
    even: here it's loaded for real, so done legs are finished plans again, their loadings,
    logs and changes go, and the simulated aircraft's state too.
    """
    for f in trip["flights"]:
        if f["status"] in ("done", "loading", "aborted"):
            f["status"] = "finished"
        f.update(loading=None, completed_at=None, events=[], next_event=1, changes=[])
    trip["virtual"] = None
    return trip


class Slot:
    """The standby slot, kept in one JSON file."""

    def __init__(self, path):
        """Use the file at path (it needn't exist)."""
        self.path = path

    def get(self):
        """Return {id, by, title, received_at, trip}, or None if the slot is empty."""
        try:
            with open(self.path, encoding="utf-8") as fh:
                return json.load(fh)
        except (OSError, ValueError):
            return None

    def receive(self, body):
        """Keep the uploaded Trip (body: {id, trip, by, title}). Return (ok, error)."""
        if not isinstance(body, dict):
            return False, "not an upload"
        try:
            trip = trip_mod.from_file_data(copy.deepcopy(body.get("trip")))
        except (trip_mod.TripError, TypeError, KeyError, ValueError, AttributeError) as e:
            log.warning("A Trip for the standby slot from %s was refused: %s",
                        body.get("by") or "Flight Centre", e)
            return False, f"not a usable Trip: {e}"
        trip = fresh(trip)
        slot = {"id": str(body.get("id") or ""), "by": str(body.get("by") or "")[:60],
                "title": str(body.get("title") or "")[:120],
                "received_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "trip": trip}
        try:
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(slot, fh)
            os.replace(tmp, self.path)
        except OSError as e:
            log.error("The standby slot %s can't be written: %s", self.path, e)
            return False, f"frankencargo couldn't store it: {e}"
        log.info("Flight Centre (%s) put a Trip in the standby slot: %s%s", slot["by"] or "?",
                 "-".join(trip["trip"]["route"]), f" ({slot['title']})" if slot["title"] else "")
        return True, None

    def trip(self):
        """Return a fresh copy of the waiting Trip's data, ready for App.replace_trip."""
        slot = self.get()
        if not slot:
            raise trip_mod.TripError("No Trip is waiting in the standby slot.")
        return trip_mod.from_file_data(copy.deepcopy(slot["trip"]))

    def discard(self):
        """Empty the slot."""
        try:
            os.remove(self.path)
        except FileNotFoundError:
            pass
