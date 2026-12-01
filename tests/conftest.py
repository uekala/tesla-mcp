"""Nachgebaute Tesla-API für die Tests. Sie läuft lokal, bevor server.py geladen wird, weil der Server seine
Einstellungen beim Import aus der Umgebung liest."""

import base64
import json
import os
import sys
import tempfile
import threading
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest


def jwt(rechte):
    def teil(obj):
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).decode().rstrip("=")
    return f"{teil({'alg': 'none'})}.{teil({'scp': rechte})}.x"


class Tesla:
    """Zustand der nachgebauten API; die Tests stellen ihn um."""

    def __init__(self):
        self.zuruecksetzen()

    def zuruecksetzen(self):
        self.rechte = ["openid", "offline_access", "vehicle_device_data", "vehicle_location"]
        self.refresh = "refresh-1"
        self.nummer = 1
        self.schlaeft = False
        self.anfragen = []
        self.token_formulare = []
        self.fahrzeuge = [{"vin": "LRW3E7FS0TC123456", "display_name": "Tester", "state": "online"}]
        self.daten = {
            "display_name": "Tester",
            "charge_state": {"battery_level": 52, "usable_battery_level": 51, "battery_range": 198.96,
                             "charge_limit_soc": 70, "charging_state": "Disconnected", "charger_power": 0,
                             "charge_port_door_open": False, "fast_charger_type": ""},
            "climate_state": {"inside_temp": 8.5, "outside_temp": 4.5, "is_climate_on": False, "driver_temp_setting": 21.0},
            "drive_state": {"shift_state": None, "speed": None, "latitude": 51.33, "longitude": 6.56, "heading": 90},
            "vehicle_state": {"locked": True, "odometer": 2324.0, "df": 0, "pf": 0, "dr": 0, "pr": 0, "fd_window": 1,
                              "fp_window": 0, "rd_window": 0, "rp_window": 0, "ft": 0, "rt": 0, "sentry_mode": False,
                              "tpms_pressure_fl": 2.9, "tpms_pressure_fr": 2.875, "tpms_pressure_rl": 2.9,
                              "tpms_pressure_rr": 2.9, "car_version": "2026.38.4", "is_user_present": False,
                              "software_update": {"status": "", "version": " "}},
        }


tesla = Tesla()


class Anfrage(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _antwort(self, status, obj):
        roh = json.dumps(obj).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(roh)))
        self.end_headers()
        self.wfile.write(roh)

    def _behandeln(self, methode):
        pfad = urllib.parse.urlsplit(self.path).path
        laenge = int(self.headers.get("Content-Length") or 0)
        koerper = self.rfile.read(laenge).decode() if laenge else ""
        tesla.anfragen.append((methode, self.path))
        if pfad == "/oauth2/v3/token":
            form = {k: v[0] for k, v in urllib.parse.parse_qs(koerper).items()}
            tesla.token_formulare.append(form)
            if form.get("grant_type") == "refresh_token" and form.get("refresh_token") != tesla.refresh:
                return self._antwort(401, {"error": "login_required"})
            if form.get("grant_type") == "authorization_code" and form.get("code") != "guter-code":
                return self._antwort(400, {"error": "invalid_grant"})
            tesla.nummer += 1
            tesla.refresh = f"refresh-{tesla.nummer}"
            return self._antwort(200, {"access_token": jwt(tesla.rechte), "refresh_token": tesla.refresh, "expires_in": 28800})
        if not self.headers.get("Authorization", "").startswith("Bearer ey"):
            return self._antwort(401, {"error": "invalid bearer token"})
        if pfad == "/api/1/vehicles":
            return self._antwort(200, {"response": tesla.fahrzeuge})
        if tesla.schlaeft:
            return self._antwort(408, {"error": "vehicle unavailable"})
        if pfad.endswith("/vehicle_data"):
            return self._antwort(200, {"response": tesla.daten})
        if pfad.endswith("/nearby_charging_sites"):
            return self._antwort(200, {"response": {"superchargers": [
                {"name": "Krefeld", "distance_miles": 2.0, "available_stalls": 7, "total_stalls": 12, "site_closed": False},
                {"name": "Moers", "distance_miles": 10.0, "available_stalls": 0, "total_stalls": 8, "site_closed": True}],
                "destination_charging": [{"name": "Hotel", "distance_miles": 1.0}]}})
        if pfad.endswith("/wake_up"):
            return self._antwort(200, {"response": {"state": "online"}})
        return self._antwort(404, {"error": "not_found"})

    def do_GET(self):
        self._behandeln("GET")

    def do_POST(self):
        self._behandeln("POST")


_http = ThreadingHTTPServer(("127.0.0.1", 0), Anfrage)
threading.Thread(target=_http.serve_forever, daemon=True).start()
_ordner = tempfile.mkdtemp()
_adresse = f"http://127.0.0.1:{_http.server_address[1]}"
os.environ.update({
    "MCP_TOKEN": "t" * 40, "TESLA_API_URL": _adresse, "TESLA_AUTH_URL": _adresse + "/oauth2/v3",
    "TESLA_CLIENT_ID": "client", "TESLA_CLIENT_SECRET": "geheim", "TOKEN_DATEI": os.path.join(_ordner, "token.json"),
    "ABRUFE_PRO_TAG": "50",
})
for name in ("AUFWECKEN_ERLAUBT", "BEFEHLSRECHTE_DULDEN", "STANDORT_ERLAUBT", "TESLA_VIN"):
    os.environ.pop(name, None)
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))


@pytest.fixture
def api():
    """Frischer Zustand je Test: nachgebaute API, Zugangsdatei, Zwischenspeicher und Zähler."""
    import server

    tesla.zuruecksetzen()
    server._zugang.update(token="", ablauf=0.0, rechte=[])
    server._cache.clear()
    server._zaehler.update(tag="", anzahl=0)
    server._token_schreiben({"refresh_token": "refresh-1"})
    return tesla
