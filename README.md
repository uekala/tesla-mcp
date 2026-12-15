# Tesla MCP

MCP-Server (Model Context Protocol) für den **Lesezugriff** auf ein Tesla-Fahrzeug über die Tesla Fleet API –
gedacht als eigener Connector in Claude. Läuft als Docker-Container, zum Beispiel auf Unraid.

| Werkzeug | Zweck |
|---|---|
| `tesla_status` | Akku und Laden, Klima, Schloss, Türen, Fenster, Reifendruck, Kilometerstand, Software, Fahrt, Standort – ganz oder je Bereich |
| `tesla_fahrzeuge` | Fahrzeuge im Konto mit Zustand (`online`, `asleep`, `offline`) |
| `tesla_ladestationen` | Supercharger in der Nähe mit freien Ladepunkten und Entfernung |
| `tesla_zugang` | Rechte des Zugangs, Ablauf, Abrufe heute, Einstellungen |
| `tesla_aufwecken` | schlafendes Auto wecken – nur vorhanden mit `AUFWECKEN_ERLAUBT=1` |

Angaben in km, °C und bar. Der Server steuert nichts: kein Schloss, keine Klimaanlage, kein Laden, kein Kofferraum.

## Schutzschichten

| Schicht | Wirkung |
|---|---|
| Bearer-Token | ohne `Authorization: Bearer <Token>` antwortet der Server mit 401 (offen ist nur `/gesund`) |
| Feste Aufrufliste | der Server sendet an Tesla nur vier Abfragen (`GET`): Fahrzeugliste, Fahrzeug, `vehicle_data`, `nearby_charging_sites`. Alles andere wird vor dem Senden abgelehnt; Befehle (`/command/…`) sind nicht eingebaut |
| Lese-Rechte | bei der Anmeldung wird nur um `vehicle_device_data` und `vehicle_location` gebeten |
| Rechteprüfung | hat der Zugang trotzdem Befehlsrechte (`vehicle_cmds`, `vehicle_charging_cmds`, `energy_cmds`), verweigert der Server die Arbeit |
| Aufwecken aus | `wake_up` ist der einzige `POST` und nur mit `AUFWECKEN_ERLAUBT=1` freigeschaltet |
| Kostenbremse | Antworten werden 60 Sekunden zwischengespeichert, höchstens 200 Abrufe pro Tag |
| Zugangsdatei | `token.json` wird nur für den Besitzer lesbar geschrieben; Tokens erscheinen in keinem Werkzeug |

Wer den MCP-Token hat, sieht Standort und Zustand des Autos: nur in Unraid und im Connector hinterlegen, bei Verdacht
neu erzeugen. Ohne Standort betreiben: `STANDORT_ERLAUBT=0`.

## Was man wissen sollte

- **Schlafendes Auto:** Schläft das Auto oder steht es ohne Empfang (Tiefgarage), liefert Tesla keine Live-Daten.
  `tesla_status` zeigt dann den letzten Stand, den dieser Server seit seinem Start gesehen hat, mit Uhrzeit.
- **Kosten:** Die Fleet API rechnet nach Abrufen ab; Tesla schreibt jedem Konto monatlich ein Guthaben gut. Für
  gelegentliche Fragen reicht das; Dauerabfragen sind nicht der Zweck dieses Servers.
- **Region:** Voreingestellt ist Europa. Nordamerika/Asien: `TESLA_API_URL=https://fleet-api.prd.na.vn.cloud.tesla.com`.

## Voraussetzung: App bei Tesla

Gebraucht wird eine App unter [developer.tesla.com](https://developer.tesla.com) – dieselbe wie für die
Tesla-Fleet-Integration von Home Assistant genügt. In der App unter *Allowed Redirect URI(s)* zusätzlich eintragen:

```
http://localhost:8766/callback
```

`Client ID` und `Client Secret` der App werden gleich gebraucht.

## Einrichten auf Unraid

1. Im Unraid-Terminal:

   ```bash
   mkdir -p /mnt/user/appdata/tesla-mcp/daten && cd /mnt/user/appdata/tesla-mcp
   wget -q https://raw.githubusercontent.com/uekala/tesla-mcp/main/deploy/docker-compose.yml
   wget -q -O .env https://raw.githubusercontent.com/uekala/tesla-mcp/main/deploy/env.beispiel
   chmod 600 .env
   sed -i "s/^MCP_TOKEN=.*/MCP_TOKEN=$(openssl rand -hex 32)/" .env
   nano .env        # TESLA_CLIENT_ID und TESLA_CLIENT_SECRET eintragen, MCP_TOKEN für den Connector notieren
   ```

2. Einmal bei Tesla anmelden:

   ```bash
   docker run --rm -it --env-file .env -v "$PWD/daten:/daten" ghcr.io/uekala/tesla-mcp:latest anmelden
   ```

   Die gezeigte Adresse im Browser öffnen, anmelden, nur die Lese-Rechte freigeben. Tesla leitet danach auf
   `http://localhost:8766/callback?...` weiter; die Seite lädt nicht, das ist richtig so. Die vollständige Adresse aus
   der Adresszeile kopieren und im Terminal einfügen. Der Zugang liegt danach in `daten/token.json`.

   Den Befehl dabei laufen lassen: Jeder Start erzeugt eine eigene Adresse (`state=…`), und nur deren Rückleitung
   passt. Eine Rückleitung aus einem früheren Durchlauf wird mit „state passt nicht“ abgelehnt.

3. Starten: *Docker → Compose → Add New Stack*, Name `tesla-mcp`, Ordner `/mnt/user/appdata/tesla-mcp` (oder
   `docker compose up -d` in diesem Ordner). Ohne Compose-Plugin (`unknown shorthand flag: 'd'`) direkt:

   ```bash
   docker run -d --name tesla-mcp --restart unless-stopped \
     --env-file /mnt/user/appdata/tesla-mcp/.env -e TZ=Europe/Berlin \
     -v /mnt/user/appdata/tesla-mcp/daten:/daten -p 8766:8766 \
     -l net.unraid.docker.icon=https://raw.githubusercontent.com/uekala/tesla-mcp/main/deploy/icon.png \
     ghcr.io/uekala/tesla-mcp:latest
   ```

   Oder `deploy/my-tesla-mcp.xml` nach `/boot/config/plugins/dockerMan/templates-user/` legen und den Container über
   *Add Container* anlegen.
4. Prüfen: `curl http://localhost:8766/gesund` → `ok` und die Version

### Wenn der Server Befehlsrechte meldet

Tesla merkt sich je App, welche Rechte schon einmal freigegeben wurden. Hat dieselbe App früher Befehlsrechte bekommen,
können sie auch im neuen Zugang stecken. Zwei Wege:

- sauber: eine zweite App nur für diesen Server anlegen und dort ausschließlich die Lese-Rechte anfordern
- pragmatisch: `BEFEHLSRECHTE_DULDEN=1` setzen. Der Server sendet weiterhin nur seine vier Abfragen; die Prüfung der
  Rechte entfällt dann als zusätzliche Schicht.

## Von außen erreichbar machen (Tailscale Funnel)

Claude verbindet sich aus der Cloud, der Server braucht also eine öffentliche HTTPS-Adresse auf Port 443 (andere
Funnel-Ports wie 8443 erreicht Claude nicht). Läuft dort schon ein anderer Dienst (etwa
[unraid-mcp](https://github.com/uekala/unraid-mcp)), den Server unter einem eigenen Pfad einhängen; Tailscale entfernt
den Pfad beim Weiterleiten:

```bash
tailscale funnel --bg --set-path /tesla http://127.0.0.1:8766
tailscale funnel status      # zeigt https://<host>.<tailnet>.ts.net/tesla
curl -s https://<host>.<tailnet>.ts.net/tesla/gesund   # ok und die Version
```

Ohne anderen Dienst auf Port 443 genügt `tailscale funnel --bg 8766`; dann entfällt `/tesla` in der URL.

## Als Connector in Claude

*Einstellungen → Connectors → Eigenen Connector hinzufügen*

| Feld | Wert |
|---|---|
| URL | `https://<host>.<tailnet>.ts.net/tesla/mcp` |
| Request header | `Authorization` = `Bearer <Token>` |

## Umgebungsvariablen

| Variable | Bedeutung | Standard |
|---|---|---|
| `MCP_TOKEN` | Bearer-Token, mindestens 32 Zeichen | – (Pflicht) |
| `MCP_NAME` | Name dieses Zugangs im Protokoll | `haupt` |
| `MCP_TOKEN_<NAME>` | weiterer Zugang mit denselben Rechten, eigenes Token ab 32 Zeichen; löschen sperrt nur diesen | – |
| `TESLA_CLIENT_ID` | Client ID der App bei Tesla | – (Pflicht) |
| `TESLA_CLIENT_SECRET` | Client Secret, nur für `anmelden` nötig | – |
| `TESLA_REDIRECT_URI` | Weiterleitung nach der Anmeldung, muss in der App eingetragen sein | `http://localhost:8766/callback` |
| `TESLA_VIN` | Fahrzeug, falls mehrere im Konto sind | leer |
| `TESLA_API_URL` | Fleet API der Region | Europa |
| `AUFWECKEN_ERLAUBT` | `1` = Werkzeug `tesla_aufwecken` einschalten | `0` |
| `STANDORT_ERLAUBT` | `0` = kein Standort, keine Ladestationen | `1` |
| `BEFEHLSRECHTE_DULDEN` | `1` = Zugang mit Befehlsrechten hinnehmen | `0` |
| `CACHE_SEKUNDEN` | Zwischenspeicher für `tesla_status` | `60` |
| `ABRUFE_PRO_TAG` | Obergrenze der Abrufe bei Tesla | `200` |
| `PORT` | Port im Container | `8766` |
| `TOKEN_DATEI` | Ablage des Tesla-Zugangs | `/daten/token.json` |

## Entwicklung

```bash
pip install -r app/requirements.txt pytest ruff
pytest -q        # läuft gegen eine nachgebaute Tesla-API, ohne Konto und ohne Netz
ruff check .
```
