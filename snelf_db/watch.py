"""Private persistent watch state and change-detection, independent of Hermes."""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path

from .api import DBError, SOURCE, UTC, clean, iso, local, match, request_board, station, time_value, token, train_type

LEAD = timedelta(hours=2)
GRACE = timedelta(hours=6)
MAX_ACTIVE = 10
DELAY_THRESHOLD = 5
FAIL_THRESHOLD = 3


def now_utc():
    return datetime.now(UTC)


def home():
    return Path(os.environ.get("HERMES_HOME", str(Path.home() / ".hermes"))).expanduser().resolve()


def data_path():
    root = home() / "plugin-data" / "snelf-db"
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    return root


def monitor_health():
    try:
        last = (data_path() / "last-poll").read_text().strip()
        recent = now_utc() - time_value(last) <= timedelta(minutes=15)
        return {"last_poll": last, "recent": recent}
    except (OSError, ValueError):
        return {"last_poll": None, "recent": False,
                "hint": "Monitor-Cronjob noch nicht nachgewiesen; Installation prüfen."}


def record_heartbeat():
    root = data_path()
    temp = root / "last-poll.tmp"
    temp.write_text(iso(now_utc()), encoding="utf-8")
    temp.chmod(0o600)
    temp.replace(root / "last-poll")


@contextmanager
def db(path=None):
    path = Path(path) if path else data_path() / "watches.sqlite3"
    # Pre-create with restricted permissions, SQLite derives journal modes from the file.
    fd = os.open(path, os.O_CREAT | os.O_WRONLY, 0o600)
    os.close(fd)
    conn = sqlite3.connect(path, timeout=5)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("""CREATE TABLE IF NOT EXISTS watches (
            id TEXT PRIMARY KEY, fingerprint TEXT NOT NULL UNIQUE,
            legs TEXT NOT NULL, state TEXT NOT NULL, transfer_minutes INTEGER NOT NULL,
            status TEXT NOT NULL, created TEXT NOT NULL, updated TEXT NOT NULL
        )""")
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def validate_legs(legs, now):
    if not isinstance(legs, list) or not 1 <= len(legs) <= 6:
        raise ValueError("Eine Reise benötigt 1–6 Teilfahrten.")
    result = []
    previous = None
    for leg in legs:
        if not isinstance(leg, dict):
            raise ValueError("Ungültige Teilfahrt.")
        train = leg.get("train")
        if not isinstance(train, str) or not 2 <= len(token(train)) <= 20 or not any(c.isdigit() for c in train):
            raise ValueError("Zugnummer oder Linienname mit Nummer erforderlich (z. B. ICE 204, RE 2).")
        train = clean(train, 32)
        from_eva, to_eva = leg.get("from_eva"), leg.get("to_eva")
        origin, destination = station(from_eva), station(to_eva)
        if set(origin["evas"]) & set(destination["evas"]):
            raise ValueError("Start und Ziel müssen verschieden sein.")
        dep, arr = time_value(leg.get("departure")), time_value(leg.get("arrival"))
        if arr <= dep or arr - dep > timedelta(hours=24):
            raise ValueError("Ankunft muss nach Abfahrt liegen (maximal 24 Stunden pro Teilfahrt).")
        if previous is not None and dep < previous:
            raise ValueError("Teilfahrten müssen chronologisch sein.")
        if dep > now + timedelta(days=366):
            raise ValueError("Abfahrten maximal ein Jahr im Voraus registrieren.")
        previous = arr
        result.append({"train": train, "from_eva": from_eva, "to_eva": to_eva,
                       "from": origin["name"], "to": destination["name"],
                       "departure": iso(dep), "arrival": iso(arr)})
    if time_value(result[-1]["arrival"]) < now - GRACE:
        raise ValueError("Diese Reise liegt bereits in der Vergangenheit.")
    return result


def create_watch(legs, transfer_minutes=10, *, path=None, now=None):
    now = now or now_utc()
    legs = validate_legs(legs, now)
    if type(transfer_minutes) is not int or not 3 <= transfer_minutes <= 60:
        raise ValueError("Umsteigepuffer muss 3–60 Minuten betragen.")
    fingerprint = hashlib.sha256(json.dumps([
        [token(x["train"]), x["from_eva"], x["to_eva"], x["departure"], x["arrival"]] for x in legs
    ], separators=(",", ":")).encode()).hexdigest()
    with db(path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT id,status FROM watches WHERE fingerprint=?", (fingerprint,)).fetchone()
        if row:
            return {"id": row["id"], "status": row["status"], "already_exists": True}
        count = conn.execute("SELECT count(*) FROM watches WHERE status='active'").fetchone()[0]
        if count >= MAX_ACTIVE:
            raise ValueError("Maximal 10 aktive Reisen. Beendete Reisen können entfernt werden.")
        watch_id = uuid.uuid4().hex[:12]
        state = [{"journey_id": None, "departure": {}, "arrival": {}, "connection": None} for _ in legs]
        conn.execute("INSERT INTO watches VALUES (?,?,?,?,?,?,?,?)",
                     (watch_id, fingerprint, json.dumps(legs), json.dumps(state),
                      transfer_minutes, "active", iso(now), iso(now)))
        return {"id": watch_id, "status": "active", "already_exists": False,
                "monitoring_from": iso(time_value(legs[0]["departure"]) - LEAD), "legs": legs}


def row_data(row):
    return {"id": row["id"], "status": row["status"], "legs": json.loads(row["legs"]),
            "state": json.loads(row["state"]), "transfer_minutes": row["transfer_minutes"],
            "updated": row["updated"]}


def list_watches(*, path=None, include_finished=False):
    with db(path) as conn:
        where = "" if include_finished else "WHERE status='active'"
        rows = conn.execute(f"SELECT * FROM watches {where} ORDER BY created DESC LIMIT 20").fetchall()
    # List returns compact metadata only; detail by ID.
    return [{"id": r["id"], "status": r["status"], "legs": json.loads(r["legs"])} for r in rows]


def get_watch(watch_id, *, path=None):
    with db(path) as conn:
        row = conn.execute("SELECT * FROM watches WHERE id=?", (watch_id,)).fetchone()
    if not row:
        raise ValueError("Unbekannte Watch-ID.")
    return row_data(row)


def cancel_watch(watch_id, *, path=None):
    with db(path) as conn:
        row = conn.execute("SELECT status FROM watches WHERE id=?", (watch_id,)).fetchone()
        if not row:
            raise ValueError("Unbekannte Watch-ID.")
        conn.execute("UPDATE watches SET status='stopped', updated=? WHERE id=? AND status='active'",
                     (iso(now_utc()), watch_id))
        return {"id": watch_id, "status": "stopped" if row["status"] == "active" else row["status"]}


def forget_watch(watch_id, *, path=None):
    with db(path) as conn:
        row = conn.execute("SELECT status FROM watches WHERE id=?", (watch_id,)).fetchone()
        if not row:
            raise ValueError("Unbekannte Watch-ID.")
        if row["status"] == "active":
            raise ValueError("Aktive Überwachung zuerst stoppen.")
        conn.execute("DELETE FROM watches WHERE id=?", (watch_id,))
        return {"id": watch_id, "deleted": True}


def observation(previous, event, label, error=None):
    """Update an event checkpoint, returning only material changes."""
    state = previous.copy()
    prior = state.get("event") or {}
    alerts = []
    if event is None:
        state["last_error"] = error or "Fahrt nicht eindeutig in der Tafel gefunden."
        state["misses"] = state.get("misses", 0) + 1
        if state["misses"] == FAIL_THRESHOLD:
            alerts.append(f"{label}: derzeit keine eindeutigen Live-Daten ({state['last_error']}). Status unbekannt, kein bestätigter Ausfall.")
        return state, alerts

    if state.get("misses", 0) >= FAIL_THRESHOLD:
        alerts.append(f"{label}: Fahrt wieder gefunden.")
    state["misses"] = 0
    state.pop("last_error", None)
    state["event"] = event

    cancelled = event["cancelled"]
    if cancelled:
        if not prior.get("cancelled"):
            alerts.append(f"⚠️ {label}: Halt fällt laut DB aus.")
        return state, alerts
    if prior.get("cancelled"):
        alerts.append(f"{label}: Halt nicht mehr als Ausfall markiert.")

    delay = event["delay"]
    baseline = state.get("reported_delay", 0)
    if delay is not None:
        changed = abs(delay - baseline) >= DELAY_THRESHOLD
        threshold = lambda value: value >= DELAY_THRESHOLD or value <= -2
        if changed or threshold(delay) != threshold(baseline):
            sign = f"+{delay}" if delay >= 0 else str(delay)
            alerts.append(f"{label}: {sign} Min., {local(event['forecast'])} ({'Ist' if event['time_type'] == 'REAL' else 'Prognose'}).")
            state["reported_delay"] = delay

    platform = event["platform"]
    old_platform = state.get("reported_platform") or event["scheduled_platform"]
    if platform:
        if old_platform and platform != old_platform:
            alerts.append(f"{label}: Gleiswechsel {old_platform} → {platform}.")
        state["reported_platform"] = platform

    previous_messages = set(state.get("messages", []))
    new_messages = set(event.get("messages", []))
    for msg in sorted(new_messages - previous_messages):
        alerts.append(f"{label}: {msg}")
    state["messages"] = sorted(new_messages)
    return state, alerts


def connection_update(left, right, buffer, previous, label):
    """Estimate a transfer using actual/forecast times; never claim an official guarantee."""
    a = left.get("event") or {}
    b = right.get("event") or {}
    if left.get("misses") or right.get("misses") or not a or not b:
        return previous, []
    if a.get("cancelled") or b.get("cancelled"):
        return previous, []
    at, dt = a.get("forecast"), b.get("forecast")
    if not at and not dt:
        return previous, []
    minutes = int((time_value(dt or b["scheduled"]) - time_value(at or a["scheduled"])).total_seconds() // 60)
    status = "missed" if minutes <= 0 else "tight" if minutes < buffer else "ok"
    # No "connection safe again" message based on missing live data.
    if status == "ok" and not (at and dt):
        return previous, []
    if status == previous or (previous is None and status == "ok"):
        return status, []
    qualifier = " (teilweise nur Sollzeit)" if not (at and dt) else ""
    if status == "missed":
        message = f"⚠️ {label}: Anschluss voraussichtlich nicht erreichbar ({minutes} Min. Umsteigezeit){qualifier}."
    elif status == "tight":
        message = f"⚠️ {label}: nur {minutes} Min. Umsteigezeit, Zielpuffer {buffer} Min.{qualifier}"
    else:
        message = f"{label}: Umsteigepuffer wieder {minutes} Min. laut aktueller Prognose."
    return status, [message]


class Budget:
    """Share board results in a single poll and stop before the scheduler timeout."""
    def __init__(self, client, seconds=38, requests=20):
        self.client = client
        self.end = time.monotonic() + seconds
        self.remaining = requests
        self.cache = {}

    def fetch(self, kind, eva, start, end, product):
        key = (kind, eva, iso(start), iso(end), product)
        if key in self.cache:
            return self.cache[key]
        if self.remaining <= 0 or time.monotonic() + 6 > self.end:
            raise BudgetExhausted()
        self.remaining -= 1
        # Max 10 req/s allowed by DB; stay well below even on fast responses.
        time.sleep(0.13)
        result = self.client(kind, eva, start, end, product)
        self.cache[key] = result
        return result


class BudgetExhausted(Exception):
    pass


def locate(budget, kind, eva, train, scheduled, pinned, last, now):
    expected = time_value(scheduled)
    # First query the scheduled event, then a later forecast / now if a severe delay moved it.
    centers = [expected]
    if last and last.get("forecast"):
        forecast = time_value(last["forecast"])
        if abs((forecast - expected).total_seconds()) > 30 * 60:
            centers.append(forecast)
    if now > expected + timedelta(minutes=45) and all(abs((now - c).total_seconds()) > 30 * 60 for c in centers):
        centers.append(now)
    for center in centers:
        events = budget.fetch(kind, eva, center - timedelta(minutes=15), center + timedelta(minutes=45), train_type(train))
        result = match(events, eva, train, scheduled, pinned, last.get("event_id") if last else None)
        if result is not None:
            return result
    return None


def poll(*, path=None, now=None, client=request_board, seconds=38):
    now = now or now_utc()
    with db(path) as conn:
        conn.execute("DELETE FROM watches WHERE status<>'active' AND updated<?", (iso(now - timedelta(days=30)),))
        rows = conn.execute("SELECT * FROM watches WHERE status='active' ORDER BY updated ASC, created ASC").fetchall()
    budget = Budget(client, seconds)
    output = []
    for row in rows:
        watch = row_data(row)
        legs, states = watch["legs"], watch["state"]
        if now < time_value(legs[0]["departure"]) - LEAD:
            continue
        alerts = []
        touched = False
        targets = []
        if now <= time_value(legs[-1]["arrival"]) + timedelta(hours=24):
            for i, (leg, state) in enumerate(zip(legs, states)):
                if now < time_value(leg["departure"]) - LEAD:
                    continue
                for event_kind, station_field, station_label in (
                    ("departure", "from_eva", "from"), ("arrival", "to_eva", "to")
                ):
                    old = state[event_kind]
                    last = old.get("event")
                    if last and last["time_type"] == "REAL" and not last["cancelled"]:
                        continue
                    targets.append((old.get("checked_at", ""), i, event_kind, station_field, station_label))
        # Least-recently checked first so a slow API cannot indefinitely starve later legs.
        for _, i, event_kind, station_field, station_label in sorted(targets, key=lambda x: x[0]):
            leg, state = legs[i], states[i]
            old = state[event_kind]
            last = old.get("event")
            error = None
            try:
                event = locate(budget, event_kind + "s", leg[station_field], leg["train"], leg[event_kind],
                               state["journey_id"], last, now)
            except BudgetExhausted:
                break
            except DBError as exc:
                # Failures do not become false cancellations or replace the last known event.
                event = None
                error = str(exc)
            if event is not None and not state["journey_id"]:
                state["journey_id"] = event["journey_id"]
            label = f"{leg['train']} · {leg[station_label]} ({'Abfahrt' if event_kind == 'departure' else 'Ankunft'})"
            state[event_kind], change = observation(old, event, label, error)
            state[event_kind]["checked_at"] = iso(now)
            alerts.extend(change)
            touched = True
        for i in range(len(legs) - 1):
            if not set(station(legs[i]["to_eva"])["evas"]) & set(station(legs[i+1]["from_eva"])["evas"]):
                continue  # no footpath or cross-station transfer assumptions
            states[i]["connection"], change = connection_update(
                states[i]["arrival"], states[i+1]["departure"], watch["transfer_minutes"],
                states[i]["connection"], f"Umstieg {legs[i]['to']} → {legs[i+1]['train']}")
            alerts.extend(change)
        status = "active"
        last = states[-1]["arrival"].get("event") or {}
        if last.get("time_type") == "REAL" and not last.get("cancelled"):
            status = "completed"
        else:
            end = time_value(legs[-1]["arrival"])
            if last.get("forecast"):
                end = max(end, time_value(last["forecast"]))
            # Absolute bound even if a forecast keeps moving indefinitely.
            deadline = min(end + GRACE, time_value(legs[-1]["arrival"]) + timedelta(hours=24))
            if now >= deadline:
                status = "expired"
                alerts.append(f"Überwachung beendet ({legs[-1]['train']}): Ankunft nicht bestätigt. Bitte DB Navigator prüfen.")
        if not touched and status == "active" and not alerts:
            continue
        with db(path) as conn:
            changed = conn.execute(
                "UPDATE watches SET state=?,status=?,updated=? WHERE id=? AND status='active'",
                (json.dumps(states, ensure_ascii=False), status, iso(now), watch["id"])
            ).rowcount
        if changed and alerts:
            output.append(f"🚆 DB · Reise {watch['id']}\n" + "\n".join(alerts))
    return "\n\n".join(output)
