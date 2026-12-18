"""Small, bounded client for the official DB OpenBoards API."""
from __future__ import annotations

import http.client
import json
import os
import re
import ssl
import unicodedata
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path
from zoneinfo import ZoneInfo

UTC = timezone.utc
BERLIN = ZoneInfo("Europe/Berlin")
HOST = "apis.deutschebahn.com"
BASE = "/db-api-marketplace/apis/open-boards/v1"
SOURCE = "DB InfraGO OpenBoards"
MAX_BYTES = 8 * 1024 * 1024


class DBError(Exception):
    """Safe, bounded errors (never expose credentials or raw response bodies)."""


def time_value(value):
    """Parse aware ISO 8601, rejecting guesses about local time or DST."""
    if not isinstance(value, str) or len(value) > 40:
        raise ValueError("Zeit als ISO 8601 mit UTC-Offset angeben, z. B. 2026-12-18T12:15:00+01:00.")
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise ValueError("Ungültige ISO 8601 Zeit.") from None
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ValueError("Zeit muss einen UTC-Offset enthalten (+01:00 oder +02:00).")
    return dt.astimezone(UTC)


def iso(dt):
    return dt.astimezone(UTC).isoformat(timespec="seconds")


def local(dt):
    return time_value(dt).astimezone(BERLIN).strftime("%d.%m. %H:%M") if dt else "unbekannt"


def station_key(text):
    text = unicodedata.normalize("NFKD", text.casefold().replace("ß", "ss"))
    text = "".join(c for c in text if not unicodedata.combining(c))
    text = text.replace("hauptbahnhof", "hbf")
    return re.sub(r"[^a-z0-9]+", " ", text).strip()


@lru_cache(maxsize=1)
def station_rows():
    out = []
    for path in sorted(Path(__file__).parent.glob("stations-*.tsv")):
        for line in path.read_text(encoding="utf-8").splitlines():
            cols = line.split("\t")
            if len(cols) < 2:
                continue
            ids, name = cols[:2]
            evas = tuple(x for x in ids.split(",") if re.fullmatch(r"[0-9]{6,9}", x))
            if evas:
                out.append({"eva": evas[0], "evas": list(evas), "name": name,
                            "ds100": cols[2].split(",") if len(cols) > 2 and cols[2] else []})
    return out


def find_stations(query, limit=8):
    if not isinstance(query, str) or not query.strip() or len(query) > 100:
        raise ValueError("Bahnhofsname, EVA-Nummer oder DS100-Kürzel erforderlich.")
    q = station_key(query)
    if not q:
        raise ValueError("Ungültige Bahnhofssuche.")
    result = []
    for row in station_rows():
        name = station_key(row["name"])
        if query.strip() in row["evas"] or q == name or q in [station_key(x) for x in row["ds100"]]:
            rank = 0
        elif name.startswith(q):
            rank = 1
        elif q in name:
            rank = 2
        elif all(word in name.split() for word in q.split()):
            rank = 3
        else:
            continue
        result.append((rank, len(name), row["eva"], row))
    result.sort(key=lambda x: x[:3])
    return [x[3] for x in result[:max(1, min(int(limit), 15))]]


def station(eva):
    if not isinstance(eva, str) or not re.fullmatch(r"[0-9]{6,9}", eva):
        raise ValueError("EVA-Nummer erforderlich; benutze db_station zur Suche.")
    for row in station_rows():
        if eva in row["evas"]:
            return {**row, "eva": eva}
    return {"eva": eva, "evas": [eva], "name": eva, "ds100": []}


def token(value):
    return re.sub(r"[^A-Z0-9]", "", str(value).upper())


def clean(value, maxlen=250):
    # No Discord pings or formatting from untrusted upstream texts.
    return " ".join(str(value).replace("@", "@\u200b").replace("<", "‹").replace(">", "›").split())[:maxlen]


def credentials():
    # Keep secrets outside the plugin and out of tool results / command-line arguments.
    root = Path(os.environ.get("SNELF_DB_SECRETS", "/run/secrets"))
    try:
        values = [(root / file).read_text(encoding="utf-8").strip()
                  for file in ("db_client_id", "db_api_key")]
    except (OSError, UnicodeError):
        raise DBError("DB-Secrets fehlen oder sind für den Hermes-User nicht lesbar.") from None
    if not all(v and len(v) <= 1024 and all(33 <= ord(c) <= 126 for c in v) for v in values):
        raise DBError("DB-Secrets sind leer oder enthalten ungültige Zeichen.")
    return values


def request_board(kind, eva, start, end, train_type=None):
    if kind not in ("departures", "arrivals"):
        raise ValueError("Ungültige Tafel.")
    station(eva)
    if not start < end or end - start > timedelta(hours=8):
        raise ValueError("Ungültiges Zeitfenster (maximal 8 Stunden).")
    client, secret = credentials()
    payload = {
        "stopPlaceOrStation": {"evaNumbers": [eva]},
        "timeWindow": {"timeStart": iso(start), "timeEnd": iso(end)},
        "maxEntriesPerTransportType": 50,
        "maxViaStops": 8,
        "noCancellations": False,
        "languages": ["deu"],
    }
    if train_type:
        payload["transportTypes"] = [train_type]
    conn = http.client.HTTPSConnection(HOST, timeout=6, context=ssl.create_default_context())
    try:
        # Fixed origin, normal certificate verification, no redirects and exact header names.
        conn.request("POST", BASE + "/" + kind, json.dumps(payload).encode(),
                     {"DB-Client-Id": client, "DB-Api-Key": secret,
                      "Content-Type": "application/json", "Accept": "application/json"})
        response = conn.getresponse()
        if response.status != 200:
            raise DBError(f"OpenBoards HTTP {response.status}.")
        raw = response.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            raise DBError("OpenBoards-Antwort zu groß.")
        data = json.loads(raw)
    except DBError:
        raise
    except (OSError, ValueError, http.client.HTTPException):
        raise DBError("OpenBoards konnte nicht erreicht oder gelesen werden.") from None
    finally:
        conn.close()
    if not isinstance(data, dict):
        raise DBError("Unerwartetes OpenBoards-Datenformat.")
    if kind not in data and isinstance(data.get("meta", {}).get("consideredStopPlaces"), list):
        data[kind] = []
    if not isinstance(data.get(kind), list):
        raise DBError("OpenBoards-Tafel fehlt in der Antwort.")
    return normalize(data, kind)


def normalize(data, kind):
    """Convert returned boards to compact, explicit facts. No schedules masquerading as live data."""
    names = {}
    for stop in data.get("stopPlaces") or []:
        if not isinstance(stop, dict):
            continue
        localized = stop.get("localizedNames") or []
        name = next((x.get("name") for x in localized if x.get("language") == "deu"), None)
        if name:
            names[str(stop.get("evaNumber"))] = clean(name, 100)
    messages = {}
    # Only relevant disruption and cause text, not routine attributes.
    for category, items in (data.get("messages") or {}).items():
        if category not in ("disruptions", "causes", "notes", "qualities") or not isinstance(items, list):
            continue
        for message in items:
            descriptions = message.get("descriptions") or []
            desc = next((x for x in descriptions if x.get("language") == "deu"), {})
            value = desc.get("textShort") or desc.get("text")
            if value:
                messages[str(message.get("messageID"))] = clean(value)
    out = []
    for event in data.get(kind, []):
        if not isinstance(event, dict):
            continue
        transport = event.get("transport") or {}
        info = event.get("journeyInfo") or {}
        at_start = info.get("transportAtStart") or {}
        aliases = set()
        for item in (transport, at_start):
            aliases.add(token(item.get("journeyDescription") or ""))
            aliases.add(token((item.get("line") or {}).get("name") or ""))
            if item.get("category") and item.get("journeyNumber") is not None:
                aliases.add(token(str(item["category"]) + str(item["journeyNumber"])))
        aliases.discard("")
        eva = str(event.get("evaNumber") or "")
        dest = str((info.get("destination") or {}).get("evaNumber") or "")
        try:
            planned = iso(time_value(event["timeSchedule"]))
        except (KeyError, ValueError, TypeError):
            continue  # no safe way to match this event
        time_type = event.get("timeType")
        effective = None
        if time_type in ("PREVIEW", "REAL"):
            try:
                effective = iso(time_value(event["time"]))
            except (KeyError, ValueError, TypeError):
                pass
        scheduled_platform = (event.get("platformSchedule") or {}).get("name")
        platform = (event.get("platform") or {}).get("name")
        out.append({
            "journey_id": event.get("journeyId"),
            "event_id": event.get("departureId" if kind == "departures" else "arrivalId"),
            "eva": eva,
            "station": names.get(eva, station(eva)["name"] if re.fullmatch(r"[0-9]{6,9}", eva) else eva),
            "train": clean(transport.get("journeyDescription") or at_start.get("journeyDescription") or "", 50),
            "aliases": sorted(aliases),
            "destination": names.get(dest, dest),
            "scheduled": planned,
            "forecast": effective,
            "time_type": time_type,
            "delay": round((time_value(effective) - time_value(planned)).total_seconds() / 60) if effective else None,
            "scheduled_platform": clean(scheduled_platform, 30) if scheduled_platform else None,
            "platform": clean(platform, 30) if platform else None,
            "cancelled": event.get("cancelled") is True,
            "additional": event.get("additional") is True,
            "messages": [messages[str(x)] for x in event.get("messages", []) if str(x) in messages][:3],
        })
    return out


def train_type(train):
    t = token(train)
    if re.match(r"^(ICE|TGV|RJX|THA)\d", t):
        return "HIGH_SPEED_TRAIN"
    if re.match(r"^(IC|EC)\d", t):
        return "INTERCITY_TRAIN"
    if re.match(r"^(RE|RB|IRE)\d", t):
        return "REGIONAL_TRAIN"
    if re.match(r"^S\d", t):
        return "CITY_TRAIN"
    return None


def match(events, eva, train, scheduled, journey_id=None, event_id=None):
    """Reject ambiguous matches; use date/time + stop + train, then pin to journeyId."""
    evas = set(station(eva)["evas"])
    at = time_value(scheduled)
    candidates = []
    for event in events:
        if event["eva"] not in evas or not event.get("journey_id"):
            continue
        if journey_id and event["journey_id"] != journey_id:
            continue
        if not journey_id and token(train) not in event["aliases"]:
            continue
        delta = abs((time_value(event["scheduled"]) - at).total_seconds())
        if journey_id and event_id and event.get("event_id") == event_id:
            # Composite identity is stable even if the schedule is amended.
            candidates.append((delta - 24 * 3600, event))
        elif delta <= 10 * 60:
            candidates.append((delta, event))
    candidates.sort(key=lambda x: x[0])
    if not candidates or (len(candidates) > 1 and candidates[0][0] == candidates[1][0]):
        return None
    return candidates[0][1]
