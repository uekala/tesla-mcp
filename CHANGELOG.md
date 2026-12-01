# Änderungen

## 0.1.0

- Erste Fassung: Lesezugriff auf ein Tesla-Fahrzeug über die Fleet API mit den Werkzeugen `tesla_status`,
  `tesla_fahrzeuge`, `tesla_ladestationen` und `tesla_zugang`. Befehle an das Auto gibt es nicht.
- Ein Zugang mit Befehlsrechten wird abgelehnt. Aufwecken ist abgeschaltet und nur mit `AUFWECKEN_ERLAUBT=1` vorhanden.
- Zwischenspeicher und Tagesgrenze begrenzen die Abrufe bei Tesla.
