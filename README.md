# MVG S3 Discord Alert Bot

Überwacht die Münchner S-Bahn-Linie S3 über die (inoffizielle) MVG-API
(`https://www.mvg.de/api/bgw-pt/v3/messages`) und synchronisiert aktive
Störungs-/Wartungsmeldungen **zustandslos** per Discord-Bot-API in einen
Discord-Kanal.

Bei jedem Lauf liest der Bot die aktuell im Kanal vorhandenen eigenen
Meldungen aus und gleicht sie deklarativ mit der MVG-API ab:

- **Neue Meldung** → neue Discord-Nachricht posten
- **Geänderte Meldung** (z. B. aktualisierte Endzeit/Beschreibung) → bestehende Nachricht **in-place bearbeiten** (kein doppelter Ping)
- **Behobene / abgelaufene Meldung** → ursprüngliche Discord-Nachricht automatisch **löschen**
- **Doppelte MVG-Einträge / Duplikate im Kanal** → automatisch zusammenführen bzw. bereinigen

Da Discord selbst die Single Source of Truth ist, braucht der Bot keine
`state/`-Datei und keine automatischen Git-Commits.

## Kategorien

Die Einteilung erfolgt anhand der in einer Meldung erwähnten Haltestellen
(Titel + Beschreibung werden wortgrenzengenau nach bekannten S3-Stationsnamen
durchsucht; verwechselbare Nicht-S3-Stationen wie *Berg am Laim* werden
ausgeschlossen — siehe `segments.py`):

| Kategorie | Bedeutung | Streckenabschnitt |
|---|---|---|
| ℹ️ **Info** | Störung/Ausfall/Wartung jenseits der Stammstrecke | Mammendorf … Langwied (Richtung Maisach) **oder** Furth … Holzkirchen (jenseits, exkl. Taufkirchen) |
| ⚠️ **Kleine Warnung** | Beeinträchtigung auf der Stammstrecke | Pasing … Rosenheimer Platz |
| 🚨 **Große Warnung** | Beeinträchtigung zwischen Ostbahnhof und Taufkirchen | Ostbahnhof … Taufkirchen (jeweils inklusive) |

Betrifft eine Meldung mehrere Abschnitte (z. B. "Marienplatz bis Taufkirchen"),
wird die **höchste** zutreffende Kategorie gewählt (🚨 > ⚠️ > ℹ️). Wird in einer
Meldung keine bekannte Haltestelle erkannt (z. B. "gesamte Linie betroffen"),
wird sicherheitshalber 🚨 **Große Warnung** angenommen.

## Setup (Discord Bot)

1. **Discord-App & Bot anlegen**:
   - Im [Discord Developer Portal](https://discord.com/developers/applications) eine neue Application erstellen (z. B. `MVG S3 Alerts`).
   - Im Tab **Bot**:
     - Auf **Reset Token** klicken und das Token kopieren.
     - Unter *Privileged Gateway Intents* sicherheitshalber **Message Content Intent** aktivieren und speichern.
2. **Bot auf den Server einladen**:
   - Im Tab **OAuth2 → URL Generator** den Scope `bot` auswählen.
   - Folgende Bot-Berechtigungen anhaken (Permissions-Integer `84992`):
     - `View Channels`
     - `Send Messages`
     - `Embed Links`
     - `Read Message History`
   - Generierte URL öffnen und den Bot auf deinen Server einladen. Sicherstellen, dass der Bot im Zielkanal Lese-/Schreibrechte hat.
3. **Channel-ID kopieren**:
   - In Discord unter *Einstellungen → Erweitert* den **Entwicklermodus** aktivieren.
   - Rechtsklick auf den Zielkanal → **Kanal-ID kopieren**.
4. **Repo-Secrets setzen**:
   - Im GitHub-Repo unter *Settings → Secrets and variables → Actions → New repository secret*:
     - `DISCORD_BOT_TOKEN`: das kopierte Bot-Token
     - `DISCORD_CHANNEL_ID`: die kopierte Kanal-ID
   - *(Falls zuvor ein Webhook genutzt wurde: `DISCORD_WEBHOOK_URL` wird nicht mehr benötigt; alte Webhook-Nachrichten einmal manuell im Kanal löschen.)*
5. **Workflow auslösen**:
   - Der Workflow (`.github/workflows/s3-alerts.yml`) läuft per `workflow_dispatch` (z. B. über `cron-job.org` oder manuell unter *Actions → Run workflow*). Schreibrechte fürs Repo (`contents: write`) sind nicht mehr nötig.

## Lokal testen

```bash
pip install -r requirements.txt
export DISCORD_BOT_TOKEN="..."
export DISCORD_CHANNEL_ID="123456789012345678"
python main.py
```

## Konfiguration (Umgebungsvariablen)

| Variable | Default | Zweck |
|---|---|---|
| `DISCORD_BOT_TOKEN` | *(erforderlich)* | Discord Bot-Token |
| `DISCORD_CHANNEL_ID` | *(erforderlich)* | Ziel-Kanal-ID |
| `LINE` | `S3` | Beobachtete Linie |
| `DELETE_RESOLVED` | `true` | Bei `false`: behobene/abgelaufene Meldungen bleiben im Kanal stehen, statt gelöscht zu werden |

## Hinweise / Einschränkungen

- Die MVG-API ist **nicht offiziell dokumentiert**; Feldnamen können sich
  ändern. Bricht das Parsing, hilft ein Blick in die rohe API-Antwort
  (`curl https://www.mvg.de/api/bgw-pt/v3/messages`).
- Laut MVG-Impressum ist "moderate, private/nicht-kommerzielle Nutzung"
  der API toleriert, Data-Mining/häufiges Abfragen nicht — daher moderaten
  Abfrage-Takt wählen (z. B. alle 10 Minuten).
- Der Bot verwaltet ausschließlich **seine eigenen** Nachrichten, deren
  Embed-Footer das passende Linien-Tag (`• S3 • #<id>`) trägt — normale
  Chatnachrichten oder andere Bots im selben Kanal bleiben unberührt.
