# Puppet Module Version Checker

Kleines Dashboard, das getrackte Versionen gegen ihre Upstream-Quellen prüft:

- **Puppet Module** gegen die [Puppet Forge API](https://forgeapi.puppet.com)
- **GitHub Releases** (z.B. Puppetboard) gegen die GitHub Releases API

Backend: Flask (`server.py`), Frontend: statisches HTML/Vanilla-JS unter
`public/`. Deployment läuft auf Vercel (`vercel.json`).

Eine Leiste zeigt pro Modul ein Segment, nach Status gruppiert. „Major-Update“
heißt: Die erste Stelle der Version ändert sich.

## Lokale Entwicklung

```bash
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
python server.py          # läuft auf http://127.0.0.1:5000
```

Der Werkzeug-Debugger (interaktive Python-Konsole im Browser) ist
standardmäßig aus. Aktivieren nur lokal mit `FLASK_DEBUG=1`; `HOST=0.0.0.0`
macht den Server im LAN erreichbar - nie beides zusammen.

`X-Forwarded-For` wird nur auf Vercel ausgewertet (`VERCEL=1`, setzt Vercel
selbst). Lokal zählt die echte Verbindungs-IP für das Rate-Limit, ein
gefälschter Header hebelt es nicht aus.

## Tests

```bash
pip install pytest
pytest tests/
node --test tests/frontend.test.js   # Frontend-Logik, ohne npm-Pakete
```

Beides läuft per GitHub Actions bei jedem Pull Request und auf `main`.
Dependabot schlägt wöchentlich Updates für Python-Pakete und Actions vor.

## Versionen pflegen

**`versions.json`**:

- `puppet_modules`: Modulname → installierte Version. Deckelt ein anderes
  Modul die nutzbare Version, steht statt der Version ein Objekt:

  ```json
  "puppetlabs-pwshlib": {
    "installed": "1.2.3",
    "constraint": "< 2.0.0",
    "constrained_by": ["dsc-auditpolicydsc 1.4.0-0-9 (>= 0.9.0 < 2.0.0)"],
    "note": "Freitext, warum es keinen Upgrade-Pfad gibt"
  }
  ```

  `constraint` in Puppet-Schreibweise (`>= 1.2.0 < 2.0.0`). Liegt die neueste
  Forge-Version außerhalb, zählt die höchste Release innerhalb des Bereichs:
  Ist sie installiert, zeigt das Dashboard **„Gedeckelt“** statt „Update“.
  Erscheint innerhalb des Bereichs eine neuere Release, wird das wieder als
  Update gemeldet. Die Deckelung ist von Hand gepflegt: Erlaubt das
  deckelnde Modul später eine höhere Version, den Eintrag anpassen oder
  zurück auf eine reine Version setzen.
- `github_releases`: `owner/repo` → getrackte Version

Versionen mit Build-Suffix (dsc-Module, z.B. `1.4.0-0-13`): Die Forge
vergleicht das Suffix als SemVer-Prerelease zeichenweise und meldet deshalb
`1.4.0-0-9` als neueste Release. Für solche Module holt das Dashboard die
Release-Liste und vergleicht die Builds numerisch (eine zusätzliche Abfrage
pro betroffenem Modul).

Empfohlen: Mit der Umgebungsvariable `GITHUB_TOKEN` werden GitHub-Abfragen
authentifiziert. Ohne Token gilt das Limit von 60 Requests/h pro IP - bei
geteilten Egress-IPs (Vercel) ist das schnell erschöpft und die GitHub-Checks
laufen auf HTTP 403. Ein Fine-grained Token ohne Berechtigungen reicht
(nur öffentliche Repos).

## API-Endpoints

| Endpoint | Beschreibung |
|---|---|
| `GET /api/modules` | Puppet Module + GitHub Releases mit Forge-/Release-Vergleich |
| `GET /api/modules?refresh=1` | Wie oben, aber am Edge-Cache vorbei und höchstens 1 Minute alt |
| `GET /api/system_status` | Zusammenfassung, z.B. für Monitoring (deprecated, fehlgeschlagene Checks oder gar keine Module → `Warnung`, nur Updates → `Info`, nur gedeckelte Module → `OK`) |
| `GET /api/versions` | Rohdaten aus `versions.json` |

### Caching

- **Server:** 5 Minuten im Speicher, ein gemeinsamer Cache für beide
  Daten-Endpoints. Bei parallelen Requests auf leeren Cache fragt nur einer
  die Upstream-APIs ab. Der gesamte Abruf hat ein Budget von 8 s, langsamere
  Quellen erscheinen als Timeout-Fehler.
- **Vercel-Edge:** 5 Minuten, danach bis zu 10 Minuten stale, während im
  Hintergrund neu geladen wird.
- **Fehler:** Ist ein Check fehlgeschlagen, gilt für Server und Edge je
  1 Minute ohne stale-Phase.
- **Browser:** Stale-While-Revalidate in `localStorage` (5 Minuten).

Der Header `X-Fetched-At` (UTC) nennt den Zeitpunkt des Upstream-Abrufs. Das
Frontend zeigt ihn als „Aktualisiert“ an, nicht den Zeitpunkt des Requests.
Antworten tragen einen ETag, ein Conditional GET mit passendem
`If-None-Match` liefert 304 ohne Body.

„Aktualisieren“ im Frontend nutzt `?refresh=1`. Die vorhandenen Daten bleiben
dabei sichtbar.

Bei Änderungen an CSS oder JS die `?v=N` in beiden HTML-Dateien erhöhen, sonst
liefern Browser und Edge bis zu einem Tag die alte Datei.

## Schrift

[Atkinson Hyperlegible Next](https://github.com/googlefonts/atkinson-hyperlegible-next) liegt
unter `public/fonts/` und steht unter der SIL Open Font License (`OFL.txt`).

