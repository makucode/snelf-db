from __future__ import annotations

import importlib.util
import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

from snelf_db.api import DBError, find_stations, match, normalize, time_value
from snelf_db.watch import (
    cancel_watch, connection_update, create_watch, forget_watch, get_watch,
    list_watches, observation, poll, validate_legs,
)

NOW = datetime(2026, 12, 18, 11, 0, tzinfo=timezone.utc)
DEP = "2026-12-18T12:27:00+01:00"
ARR = "2026-12-18T13:45:00+01:00"
LEG = {"train": "ICE 587", "from_eva": "8000152", "to_eva": "8000261",
       "departure": DEP, "arrival": ARR}


def raw_event(*, kind="departures", train="ICE 587", journey="journey-1", eva="8000152",
              scheduled=DEP, forecast="2026-12-18T12:42:00+01:00", time_type="PREVIEW",
              platform="12", scheduled_platform="8", cancelled=False):
    return {
        "journeyId": journey, "evaNumber": eva,
        ("departureId" if kind == "departures" else "arrivalId"): eva + "_1",
        "timeSchedule": scheduled, "time": forecast, "timeType": time_type,
        "platform": {"name": platform}, "platformSchedule": {"name": scheduled_platform},
        "cancelled": cancelled,
        "transport": {"journeyDescription": train, "category": "ICE", "journeyNumber": 587},
        "journeyInfo": {"destination": {"evaNumber": "8000261"}},
    }


def event(**kwargs):
    kind = kwargs.get("kind", "departures")
    return normalize({kind: [raw_event(**kwargs)]}, kind)[0]


class ApiTests(unittest.TestCase):
    def test_station_search(self):
        found = find_stations("Hannover Hauptbahnhof")
        self.assertEqual(found[0]["eva"], "8000152")
        self.assertTrue(any("8000261" in x["evas"] for x in find_stations("München Hbf")))
        self.assertTrue(any("8000105" in x["evas"] for x in find_stations("Frankfurt Hbf")))

    def test_normalize_delay_and_platform(self):
        result = event()
        self.assertEqual(result["delay"], 15)
        self.assertEqual(result["platform"], "12")
        self.assertEqual(result["scheduled_platform"], "8")

    def test_schedule_not_realtime(self):
        result = event(time_type="SCHEDULE", forecast=DEP)
        self.assertIsNone(result["forecast"])
        self.assertIsNone(result["delay"])

    def test_offset_required(self):
        with self.assertRaises(ValueError):
            time_value("2026-12-18T12:00:00")

    def test_matching_pins_and_disambiguates(self):
        one = event()
        two = event(journey="another")
        self.assertIsNone(match([one, two], "8000152", "ICE 587", DEP))
        self.assertEqual(match([one, two], "8000152", "ICE 587", DEP, "journey-1"), one)
        self.assertIsNone(match([one], "8000152", "ICE 500", DEP))
        self.assertIsNone(match([one], "8000261", "ICE 587", DEP))

    def test_other_date_does_not_match(self):
        self.assertIsNone(match([event()], "8000152", "ICE 587", "2026-12-19T12:27:00+01:00"))

    def test_same_event_id_not_necessarily_same_journey(self):
        one, two = event(), event(journey="another", scheduled="2026-12-18T12:34:00+01:00")
        self.assertEqual(one["event_id"], two["event_id"])
        self.assertEqual(match([one, two], "8000152", "ICE 587", DEP), one)

    def test_resolved_message_is_bounded_and_no_ping(self):
        raw = raw_event()
        raw["messages"] = [5]
        board = {"departures": [raw], "messages": {"disruptions": [
            {"messageID": 5, "descriptions": [{"language": "deu", "text": "@everyone " + "x" * 1000}]}
        ]}}
        text = normalize(board, "departures")[0]["messages"][0]
        self.assertLessEqual(len(text), 250)
        self.assertNotIn("@everyone", text)


class ObservationTests(unittest.TestCase):
    def test_first_alert_and_repeat_silence(self):
        state, lines = observation({}, event(), "ICE")
        self.assertEqual(len(lines), 2)
        self.assertIn("+15", lines[0])
        self.assertIn("8 → 12", lines[1])
        _, repeat = observation(state, event(), "ICE")
        self.assertEqual(repeat, [])

    def test_minor_fluctuation_and_recovery(self):
        state, _ = observation({}, event(), "ICE")
        later = event(forecast="2026-12-18T12:44:00+01:00")
        state, lines = observation(state, later, "ICE")
        self.assertEqual(lines, [])
        state, lines = observation(state, event(forecast=DEP), "ICE")
        self.assertIn("+0 Min.", lines[0])
        _, lines = observation(state, event(forecast=DEP), "ICE")
        self.assertFalse(lines)

    def test_missing_is_not_cancellation(self):
        state, _ = observation({}, event(), "ICE")
        for _ in range(2):
            state, lines = observation(state, None, "ICE")
            self.assertFalse(lines)
        state, lines = observation(state, None, "ICE")
        self.assertIn("kein bestätigter Ausfall", lines[0])
        _, lines = observation(state, None, "ICE")
        self.assertFalse(lines)

    def test_explicit_cancellation(self):
        state, lines = observation({}, event(cancelled=True), "ICE")
        self.assertIn("fällt laut DB aus", lines[0])
        _, lines = observation(state, event(cancelled=True), "ICE")
        self.assertFalse(lines)

    def test_no_fake_on_time_from_schedule(self):
        state, _ = observation({}, event(), "ICE")
        _, lines = observation(state, event(time_type="SCHEDULE", forecast=DEP), "ICE")
        self.assertFalse(lines)

    def test_connection_risk_and_recovery(self):
        left = {"event": event(kind="arrivals", scheduled=ARR, forecast="2026-12-18T14:05:00+01:00")}
        right = {"event": event(scheduled="2026-12-18T14:03:00+01:00", forecast="2026-12-18T14:03:00+01:00")}
        state, lines = connection_update(left, right, 10, None, "Umstieg")
        self.assertEqual(state, "missed")
        self.assertIn("nicht erreichbar", lines[0])
        self.assertFalse(connection_update(left, right, 10, state, "Umstieg")[1])
        right["event"] = event(scheduled="2026-12-18T14:03:00+01:00", forecast="2026-12-18T14:19:00+01:00")
        self.assertEqual(connection_update(left, right, 10, state, "Umstieg")[0], "ok")


class WatchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "watch.sqlite3"

    def tearDown(self):
        self.tmp.cleanup()

    def register(self, legs=None):
        return create_watch(legs or [LEG], path=self.path, now=NOW)

    def test_idempotent_and_stop(self):
        first = self.register()
        second = self.register()
        self.assertEqual(first["id"], second["id"])
        self.assertTrue(second["already_exists"])
        self.assertEqual(len(list_watches(path=self.path)), 1)
        self.assertEqual(cancel_watch(first["id"], path=self.path)["status"], "stopped")
        self.assertEqual(list_watches(path=self.path), [])
        forget_watch(first["id"], path=self.path)
        self.assertEqual(list_watches(path=self.path, include_finished=True), [])

    def test_not_due_makes_no_request(self):
        self.register()
        def fail(*args):
            self.fail("unexpected request")
        self.assertEqual(poll(path=self.path, now=NOW - timedelta(days=1), client=fail), "")

    def test_poll_change_persistent_then_silent(self):
        watch = self.register()
        def client(kind, eva, start, end, product):
            if kind == "departures":
                return [event()]
            return [event(kind=kind, eva=eva, scheduled=ARR, forecast=ARR, platform="5", scheduled_platform="5")]
        self.assertIn("Gleiswechsel", poll(path=self.path, now=NOW, client=client))
        state = get_watch(watch["id"], path=self.path)["state"][0]
        self.assertEqual(state["journey_id"], "journey-1")
        self.assertEqual(poll(path=self.path, now=NOW + timedelta(minutes=5), client=client), "")

    def test_arrival_real_completes(self):
        watch = self.register()
        def client(kind, eva, start, end, product):
            if kind == "departures":
                return [event(time_type="REAL")]
            return [event(kind=kind, eva=eva, scheduled=ARR, forecast=ARR,
                          time_type="REAL", platform="5", scheduled_platform="5")]
        poll(path=self.path, now=time_value(ARR) + timedelta(minutes=5), client=client)
        self.assertEqual(get_watch(watch["id"], path=self.path)["status"], "completed")
        self.assertEqual(list_watches(path=self.path), [])

    def test_api_error_does_not_mark_cancelled(self):
        watch = self.register()
        def inaccessible(*args):
            raise DBError("HTTP 401")
        for i in range(2):
            self.assertEqual(poll(path=self.path, now=NOW + timedelta(minutes=i*5), client=inaccessible), "")
        self.assertIn("kein bestätigter Ausfall", poll(path=self.path, now=NOW + timedelta(minutes=10), client=inaccessible))
        self.assertEqual(get_watch(watch["id"], path=self.path)["status"], "active")

    def test_bad_legs_rejected(self):
        for bad in [{"train": "ICE"}, {"arrival": DEP}, {"from_eva": "Hannover"}, {"to_eva": "8000152"}]:
            with self.assertRaises(ValueError):
                validate_legs([{**LEG, **bad}], NOW)


class PluginTests(unittest.TestCase):
    def test_registration_contract(self):
        root = Path(__file__).resolve().parents[1]
        spec = importlib.util.spec_from_file_location("snelf_db_plugin_test", root / "__init__.py",
                                                       submodule_search_locations=[str(root)])
        mod = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = mod
        spec.loader.exec_module(mod)
        registered = {}
        class Context:
            def register_tool(self, name, toolset, schema, handler, **kwargs):
                registered[name] = (schema, toolset, handler)
        mod.register(Context())
        self.assertEqual(set(registered), {"db_station", "db_board", "db_watch"})
        self.assertEqual(registered["db_station"][1], "snelf_db")
        result = json.loads(registered["db_station"][2]({"query": "Hannover Hbf"}))
        self.assertEqual(result["stations"][0]["eva"], "8000152")
        self.assertIn("error", json.loads(registered["db_watch"][2]({"action": "add"})))


if __name__ == "__main__":
    unittest.main()
