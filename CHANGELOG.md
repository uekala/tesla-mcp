# Änderungen

## 0.2.1

- Neues Basis-Image mit Python 3.14.11 und aktuellen Debian-Paketen: schließt bekannte Lücken in OpenSSL, glibc und
  weiteren Systembibliotheken. An den Funktionen ändert sich nichts.

## 0.2.0

- Mehrere Zugänge mit eigenem Token: `MCP_TOKEN_<NAME>` legt einen weiteren mit denselben Rechten an, `MCP_NAME` benennt
  den ersten. Ohne neue Variablen ändert sich nichts.
- Das Protokoll nennt bei jedem Werkzeugaufruf den Zugang und das Werkzeug, nie Fahrzeugdaten.
- Ein Token mit Sonderzeichen ergibt 401 statt eines Serverfehlers.

## 0.1.0

- Erste Fassung: Lesezugriff auf ein Tesla-Fahrzeug über die Fleet API mit den Werkzeugen `tesla_status`,
  `tesla_fahrzeuge`, `tesla_ladestationen` und `tesla_zugang`. Befehle an das Auto gibt es nicht.
- Ein Zugang mit Befehlsrechten wird abgelehnt. Aufwecken ist abgeschaltet und nur mit `AUFWECKEN_ERLAUBT=1` vorhanden.
- Zwischenspeicher und Tagesgrenze begrenzen die Abrufe bei Tesla.
