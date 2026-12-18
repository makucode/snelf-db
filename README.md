# snelf-db

Proaktive Bahnüberwachung für Hermes Agent / Snelf. Nutzt ausschließlich die
offizielle **DB InfraGO OpenBoards API** (Free-Tarif). Keine privaten
DB-Navigator-Endpunkte, kein zusätzlicher Container, keine Python-Pakete.

## Funktionen

- Drei native Tool-Definitionen: `db_station` (Offline-Bahnhofssuche),
  `db_board` (kompakte Ankunfts-/Abfahrtstafel), `db_watch` (registrieren,
  auflisten, Status, stoppen, löschen).
- Eine Reise kann bis zu sechs Teilfahrten enthalten. Die zugehörigen
  Zugnummern, EVA-Haltestellen und Sollzeiten werden gespeichert; nach der
  ersten eindeutigen Zuordnung wird die DB-Fahrt-ID festgehalten.
- Ein Hermes-Cronjob im **no-agent**-Modus prüft alle fünf Minuten. Ab zwei
  Stunden vor der Fahrt, höchstens zehn aktive Reisen. Vorher kein DB-Aufruf.
- Meldet Verspätungen ab fünf Minuten (bzw. zwei Minuten Verfrühung),
  wesentliche Prognoseänderungen, Gleiswechsel, explizite Haltausfälle,
  relevante neue DB-Hinweise und gefährdete Umstiege. Unveränderte Daten
  bleiben still; eine fehlende Prognose ist keine Pünktlichkeitsmeldung.
- Schätzt Anschlüsse anhand der Zeiten und eines konfigurierbaren
  Umsteigepuffers (Standard zehn Minuten); keine Anschlussgarantie.
- SQLite hält Reisen und Vergleichsstatus über Neustarts und Redeploys.
  Bestätigte Ankunft beendet die Überwachung. Ohne bestätigte Ankunft endet
  sie nach einer Karenzzeit mit entsprechender Meldung.
- Die Datenbank und die letzte Poll-Zeit liegen unter
  `$HERMES_HOME/plugin-data/snelf-db/`. Beendete Reisen werden nach 30 Tagen
  entfernt (oder explizit mit `forget` früher gelöscht).

## Voraussetzungen

- Hermes Agent mit Plugin- und No-Agent-Cron-Unterstützung; Registrierung
  und CLI-Optionen gegen den Upstream-Quellcode von v0.23.3 geprüft.
- Python 3.10+ auf Linux (Standardbibliothek, SQLite, System-Zeitzonen).
- Aktive OpenBoards-Free-Subscription im produktiven
  [DB API Marketplace](https://developers.deutschebahn.com/db-api-marketplace/apis/product/open-boards).
- Eine private Discord-Zielkonversation, an die Snelf senden darf.
- Persistentes und für den Hermes-User beschreibbares `HERMES_HOME`.

## Installation auf Snelf (Docker/Coolify)

Die folgenden Befehle gehen von dem Snelf-Setup mit `/opt/data`,
Hermes-UID/GID `10000:10000` und dem Python-Interpreter
`/opt/hermes/.venv/bin/python` aus. Bei anderem Setup entsprechend anpassen.

### 1. DB-Secrets persistent einbinden

Die beiden bereits auf dem VPS angelegten Dateien bleiben außerhalb des
Images und des Repositories. Nur für diese Dateien den Container-Lesezugriff
ermöglichen (bei abweichendem UID-Mapping anpassen):

```bash
chown root:10000 /etc/snelf-secrets/db_client_id /etc/snelf-secrets/db_api_key
chmod 640 /etc/snelf-secrets/db_client_id /etc/snelf-secrets/db_api_key
```

In Coolify am **Snelf/Hermes-Dienst** die zwei Datei-Bind-Mounts hinzufügen
(nicht an einem anderen MCP-Dienst). Falls der Stack per Compose definiert
wird, die bestehenden Mounts beibehalten und unter dessen `volumes:` ergänzen:

```yaml
- /etc/snelf-secrets/db_client_id:/run/secrets/db_client_id:ro
- /etc/snelf-secrets/db_api_key:/run/secrets/db_api_key:ro
```

Kein zusätzlicher Port erforderlich. Coolify redeployen, damit die
Bind-Mounts wirksam werden. Die Mount-Konfiguration muss auch in der
dauerhaften Deployment-Definition stehen.

### 2. Nach dem Redeploy: Container-ID neu ermitteln

```bash
docker ps --filter 'name=snelf-' --format '{{.ID}} {{.Names}} {{.Image}}'
SNELF_CID="$(docker ps -q --filter 'name=snelf-' | head -n 1)"
docker inspect "$SNELF_CID" --format '{{.Name}} -> {{.Config.Image}}'
docker exec -u 10000:10000 "$SNELF_CID" sh -c '
  test -r /run/secrets/db_client_id &&
  test -r /run/secrets/db_api_key &&
  test -w /opt/data &&
  echo "Secrets lesbar, persistenter Pfad beschreibbar"
'
```

Falls mehrere Container gelistet sind, **explizit die richtige ID auswählen**
statt des ersten Treffers. Bei jedem weiteren Redeploy neu setzen. Der
Check muss erfolgreich sein, bevor das Plugin installiert wird.

### 3. Plugin als Hermes-User installieren

```bash
docker exec -u 10000:10000 -e HERMES_HOME=/opt/data "$SNELF_CID" \
  hermes plugins install https://github.com/makucode/snelf-db.git --enable

docker exec -u 10000:10000 -e HERMES_HOME=/opt/data "$SNELF_CID" \
  hermes plugins list

docker exec -u 10000:10000 -e HERMES_HOME=/opt/data "$SNELF_CID" \
  hermes tools enable snelf_db --platform discord

docker exec -u 10000:10000 -e HERMES_HOME=/opt/data "$SNELF_CID" \
  hermes tools enable snelf_db --platform cli
```

Optional `--ref <40-stellige-Commit-SHA>` beim Installation-Befehl verwenden,
um einen geprüften Stand zu pinnen. Ein bestehendes Plugin nicht blind
überschreiben. Keine zusätzlichen Dependencies installieren.

### 4. Live-Diagnose und Cron-Wrapper

```bash
docker exec -u 10000:10000 -e HERMES_HOME=/opt/data "$SNELF_CID" \
  /opt/hermes/.venv/bin/python /opt/data/plugins/snelf-db/monitor.py doctor

docker exec -u 10000:10000 -e HERMES_HOME=/opt/data "$SNELF_CID" \
  /opt/hermes/.venv/bin/python /opt/data/plugins/snelf-db/monitor.py install-wrapper
```

Erwartet: JSON mit `status: ok` und der Anzahl der Abfahrten und Ankünfte in Hannover.
Der Wrapper befindet sich persistent unter `/opt/data/scripts/` und
startet den Monitor mit dem gleichen Interpreter und Profil.

### 5. No-Agent-Cronjob einmalig anlegen

Zuerst `hermes cron list` prüfen; Job nicht doppelt erstellen. Für
`DISCORD_CHANNEL_ID` die numerische ID einer **privaten** Zielkonversation
verwenden, nicht eines öffentlich sichtbaren Channels.

```bash
docker exec -u 10000:10000 -e HERMES_HOME=/opt/data "$SNELF_CID" hermes cron list

read -r -p "Private Discord-Channel-ID: " DISCORD_CHANNEL_ID
if [[ "$DISCORD_CHANNEL_ID" =~ ^[0-9]+$ ]]; then
  docker exec -u 10000:10000 -e HERMES_HOME=/opt/data "$SNELF_CID" \
    hermes cron create "every 5m" \
    --name snelf-db-monitor \
    --script snelf-db-monitor.sh \
    --no-agent \
    --deliver "discord:$DISCORD_CHANNEL_ID"
else
  echo "Ungültige Channel-ID; Job wurde nicht angelegt."
fi
```

Die ausgegebene Job-ID notieren. Danach den Container neu starten und
den laufenden Container erneut prüfen:

```bash
docker restart "$SNELF_CID"
SNELF_CID="$(docker ps -q --filter 'name=snelf-' | head -n 1)"

docker exec -u 10000:10000 -e HERMES_HOME=/opt/data "$SNELF_CID" hermes cron list
docker exec -u 10000:10000 -e HERMES_HOME=/opt/data "$SNELF_CID" hermes tools list --platform discord
```

Den Job mit `hermes cron run <JOB_ID>` auf dem nächsten Scheduler-Tick
ausführen lassen. Ein leeres Ergebnis ohne Watch ist normal. Die
Tool-Aktion `db_watch list` zeigt die letzte Poll-Zeit und markiert sie
als veraltet, wenn länger als 15 Minuten kein Tick erfolgreich lief.
Dieser Heartbeat bestätigt die Ausführung, nicht die DB-Erreichbarkeit.

## Benutzung

Zuerst im privaten Discord-Chat mit Snelf testen:

> Zeige die nächsten 5 Abfahrten am Hannover Hbf mit Verspätung und Gleis.

Dann beispielsweise:

> Überwache meine Zugfahrt. ICE 204, Abfahrt Hannover Hbf am [Datum] um
> [Sollzeit], Ankunft [Ziel] um [Sollzeit]. Benachrichtige mich bei
> relevanten Änderungen.

Snelf löst die Bahnhöfe über `db_station` auf, fragt fehlende
Fahrtinformationen nach und registriert via `db_watch`.

```json
{
  "action": "add",
  "legs": [
    {
      "train": "ICE 587",
      "from_eva": "8000152",
      "to_eva": "8000261",
      "departure": "2027-01-15T12:27:00+01:00",
      "arrival": "2027-01-15T16:30:00+01:00"
    }
  ],
  "transfer_minutes": 10
}
```

Das ist ein hypothetisches API-Beispiel, keine bestätigte Fahrplanverbindung.
Alle Zeiten müssen einen expliziten UTC-Offset haben (Deutschland im
Winter +01:00, im Sommer +02:00). Bei Umstiegen weitere Teilfahrten mit
genauen Zugnummern und Sollzeiten ergänzen. Status und Stopp über Watch-ID.

### Optionale Kalendererkennung

Die eigentliche Fahrtüberwachung braucht keine LLM-Aufrufe. Die automatische
Erkennung von Zugfahrten aus natürlich formulierten Kalenderterminen ist
eine getrennte, ausdrücklich zu aktivierende Funktion. Die Datei
`calendar-import-prompt.txt` enthält den selbstständigen Prompt für einen
Hermes-Agent-Cronjob, der ausschließlich explizit als zu überwachend markierte
Fahrten aus dem vorhandenen iCloud-Read-only-MCP registriert. Vor dem Anlegen
die Kalenderberechtigungen und verfügbaren Tools prüfen. Beispiel für ein
Intervall alle zwei Stunden:

```bash
docker exec -u 10000:10000 -e HERMES_HOME=/opt/data "$SNELF_CID" sh -c '
  hermes cron create "every 2h" "$(cat /opt/data/plugins/snelf-db/calendar-import-prompt.txt)" \
    --name snelf-db-calendar-import --deliver local
'
```

Diesen zusätzlichen Agent-Job **nicht** mit `--no-agent` anlegen: Er benötigt
ein LLM zur Interpretation der Kalenderdaten. Er verursacht entsprechende
Tokenkosten. Mail-Import und direkter DB-Navigator-Kontozugriff sind nicht
Teil dieser Version.

## Verifikation und Wartung

```bash
python3 -m unittest discover -s tests -v
```

Automatisierte Unit- und Regressionstests verwenden synthetische Antworten.
Der Normalisierer wurde lokal zusätzlich gegen eine echte OpenBoards-Antwort
geprüft, die 22 Hannover-Abfahrten enthielt. Die Rohantwort wurde aus
Datenschutz- und Lizenzgründen nicht veröffentlicht.

Updates: Quell-Commit prüfen, Plugin über den Hermes-Pluginmanager aktualisieren,
Tests/Doctor ausführen, anschließend Gateway neu starten. Der Watch-Store und
Wrapper befinden sich außerhalb des Git-Verzeichnisses. Wenn sich der
Interpreter oder Pluginpfad ändert, den Wrapper nach Prüfung neu erzeugen.

Deinstallation: den Cronjob **zuerst entfernen** (`hermes cron remove <JOB_ID>`),
optional auch den Kalenderjob entfernen, Toolset deaktivieren und Plugin
entfernen. DB-Secrets und Mounts erst danach entfernen. Das Datenverzeichnis
kann nach bewusstem Backup oder bestätigter Löschung entfernt werden. Hermes-
Cronlogs und Discord-Nachrichten haben eigene Aufbewahrungseinstellungen.

## Grenzen

- OpenBoards ist eine Bahnhofs-API, keine vollständige Routenplanung oder
  Buchungsverwaltung. Abfragen sind auf deutsche Haltestellen beschränkt.
- Nur explizit gemeldete Ausfälle werden als Ausfälle bezeichnet. API-Fehler
  oder fehlende/mehrdeutige Einträge ergeben nach drei Prüfungen eine
  Status-unbekannt-Meldung. Bei Neustarts oder Datenlücken können Änderungen
  verpasst werden. Prognosen können sich kurzfristig ändern.
- Der Plugin-Monitor nutzt keine Reisendenkonten oder buchungsbezogenen Daten.
  An DB werden nur EVA, Zugprodukt und Zeitfenster gesendet. Daten werden
  lokal gespeichert und relevante Nachrichten im konfigurierten Discord-
  Ziel zugestellt; dort gelten die Zugriffs- und Aufbewahrungsregeln.
- Scheduler-Ausführung und lokale Deduplizierung sind persistent, aber
  Discord-Zustellung ist best-effort (keine End-to-End-Zustellgarantie).
- Der Offline-Stationsindex ist ein Snapshot. Bei fehlenden Stationen kann
  eine bekannte korrekte EVA-Nummer direkt verwendet werden.
- Die API-Anbindung, Plugin-Aktivierung und reale Cron-/Discord-Zustellung
  müssen auf der Zielinstanz mit deren Zugangsdaten getestet werden.

Datenquelle: Deutsche Bahn / DB InfraGO, OpenBoards und OpenStation.
Siehe [NOTICE.md](NOTICE.md).
