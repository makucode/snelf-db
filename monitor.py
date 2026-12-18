#!/usr/bin/env python3
"""CLI and script-only Hermes cron entry point. Empty stdout means no alert."""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import shlex
import sys
from datetime import timedelta
from pathlib import Path

from snelf_db.api import DBError, credentials, request_board
from snelf_db.watch import data_path, home, now_utc, poll, record_heartbeat


def install_wrapper():
    scripts = home() / "scripts"
    scripts.mkdir(mode=0o700, parents=True, exist_ok=True)
    target = scripts / "snelf-db-monitor.sh"
    program = Path(__file__).resolve()
    body = "#!/bin/sh\nexport HERMES_HOME=" + shlex.quote(str(home())) + "\nexec " + shlex.quote(sys.executable) + " " + shlex.quote(str(program)) + " poll\n"
    if target.exists() and target.read_text() != body:
        raise ValueError("Vorhandener Monitor-Wrapper hat anderen Inhalt. Erst überprüfen/entfernen.")
    target.write_text(body, encoding="utf-8")
    target.chmod(0o700)
    print("Wrapper:", target)


def run_poll():
    # Serialize monitor runs, including manual tests. DB transactions remain short.
    with open(data_path() / "monitor.lock", "a", encoding="utf-8") as lock:
        os.chmod(lock.name, 0o600)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        output = poll()
        record_heartbeat()
        if output:
            print(output)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("poll", "doctor", "install-wrapper"))
    parser.add_argument("--eva", default="8000152", help="EVA for doctor, default Hannover Hbf")
    args = parser.parse_args()
    try:
        if args.action == "install-wrapper":
            install_wrapper()
        elif args.action == "doctor":
            credentials()
            root = data_path()
            now = now_utc()
            board = request_board("departures", args.eva, now, now + timedelta(minutes=30))
            arrivals = request_board("arrivals", args.eva, now, now + timedelta(minutes=30))
            print(json.dumps({"status": "ok", "source": "DB OpenBoards",
                              "departures": len(board), "arrivals": len(arrivals), "data_directory": str(root)}, ensure_ascii=False))
        else:
            run_poll()
        return 0
    except (ValueError, DBError) as e:
        print("snelf-db:", str(e), file=sys.stderr)
        return 1
    except Exception:
        print("snelf-db: lokaler Fehler (Datenverzeichnis, Rechte oder Konfiguration prüfen).", file=sys.stderr)
        return 1


if __name__ == "__main__":
    os.umask(0o077)
    sys.exit(main())
