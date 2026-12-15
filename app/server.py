"""Tesla MCP – Lesezugriff auf ein Tesla-Fahrzeug über die Tesla Fleet API und das Model Context Protocol.

Nur lesen: Der Server kennt ausschließlich Abfragen (GET). Befehle an das Auto – Schloss, Klima, Laden, Kofferraum –
sind nicht eingebaut und lassen sich auch nicht einschalten. Einzige Ausnahme ist das Aufwecken, und das nur mit
AUFWECKEN_ERLAUBT=1. Zugriff nur mit Bearer-Token (MCP_TOKEN).
"""

import base64
import contextlib
import datetime as dt
import functools
import hmac
import json
import os
import re
import secrets
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

import uvicorn
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings

with open(os.path.join(os.path.dirname(__file__), "VERSION")) as _f:
    VERSION = _f.read().strip()


def _an(name, standard="0"):
    return os.environ.get(name, standard).strip().lower() in ("1", "true", "ja", "yes", "on")


TOKEN = os.environ.get("MCP_TOKEN", "")
PORT = int(os.environ.get("PORT", "8766"))
# Europa, Naher Osten, Afrika. Nordamerika/Asien: https://fleet-api.prd.na.vn.cloud.tesla.com
API = os.environ.get("TESLA_API_URL", "https://fleet-api.prd.eu.vn.cloud.tesla.com").rstrip("/")
AUTH = os.environ.get("TESLA_AUTH_URL", "https://fleet-auth.prd.vn.cloud.tesla.com/oauth2/v3").rstrip("/")
CLIENT_ID = os.environ.get("TESLA_CLIENT_ID", "")
CLIENT_SECRET = os.environ.get("TESLA_CLIENT_SECRET", "")
REDIRECT = os.environ.get("TESLA_REDIRECT_URI", "http://localhost:8766/callback")
WUNSCH_VIN = os.environ.get("TESLA_VIN", "").strip().upper()
TOKEN_DATEI = os.environ.get("TOKEN_DATEI", "/daten/token.json")
CACHE_S = int(os.environ.get("CACHE_SEKUNDEN", "60"))
TAGESGRENZE = int(os.environ.get("ABRUFE_PRO_TAG", "200"))
AUFWECKEN = _an("AUFWECKEN_ERLAUBT")
STANDORT = _an("STANDORT_ERLAUBT", "1")
BEFEHLSRECHTE_DULDEN = _an("BEFEHLSRECHTE_DULDEN")

# Rechte, um die bei der Anmeldung gebeten wird – nur lesen.
LESE_RECHTE = "openid offline_access vehicle_device_data" + (" vehicle_location" if STANDORT else "")
# Rechte, mit denen sich das Auto oder ein Speicher steuern ließe. Ein Zugang mit diesen Rechten wird abgelehnt.
BEFEHLS_RECHTE = {"vehicle_cmds", "vehicle_charging_cmds", "energy_cmds"}

# Alles, was dieser Server bei Tesla aufrufen darf. Was hier nicht steht, wird nicht gesendet.
_FAHRZEUG = r"/api/1/vehicles/[A-Za-z0-9]+"
ERLAUBT = [
    ("GET", re.compile(r"^/api/1/vehicles$")),
    ("GET", re.compile(rf"^{_FAHRZEUG}$")),
    ("GET", re.compile(rf"^{_FAHRZEUG}/vehicle_data$")),
    ("GET", re.compile(rf"^{_FAHRZEUG}/nearby_charging_sites$")),
]
if AUFWECKEN:
    ERLAUBT.append(("POST", re.compile(rf"^{_FAHRZEUG}/wake_up$")))

MEILE = 1.609344


class Fehler(ToolError):
    """Erwarteter Fehler – der Text erreicht den Aufrufer."""


class Schlaeft(Fehler):
    """Das Auto ist nicht erreichbar (schläft oder hat keinen Empfang)."""


# ---------------------------------------------------------------- HTTP

def _http(methode, url, kopf=None, form=None):
    """Anfrage senden. Gibt (Status, JSON oder {}) zurück; Netzfehler werden zu Fehler."""
    daten = urllib.parse.urlencode(form).encode() if form is not None else None
    kopf = {"Accept": "application/json", "User-Agent": f"tesla-mcp/{VERSION}", **(kopf or {})}
    if methode == "POST" and daten is None:
        daten = b""
    anfrage = urllib.request.Request(url, data=daten, headers=kopf, method=methode)
    try:
        with urllib.request.urlopen(anfrage, timeout=30) as antwort:
            status, roh = antwort.status, antwort.read()
    except urllib.error.HTTPError as e:
        status, roh = e.code, e.read()
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        raise Fehler(f"Tesla ist nicht erreichbar: {getattr(e, 'reason', e)}") from None
    try:
        inhalt = json.loads(roh.decode() or "{}")
    except (ValueError, UnicodeDecodeError):
        inhalt = {}
    return status, inhalt if isinstance(inhalt, dict) else {}


def _fehlertext(inhalt):
    text = inhalt.get("error_description") or inhalt.get("error") or ""
    return str(text)[:300]


# ---------------------------------------------------------------- Anmeldung bei Tesla

_sperre = threading.Lock()
_zugang = {"token": "", "ablauf": 0.0, "rechte": []}


def _token_lesen():
    try:
        with open(TOKEN_DATEI) as f:
            daten = json.load(f)
    except FileNotFoundError:
        raise Fehler("Noch nicht bei Tesla angemeldet. Einmalig „anmelden“ ausführen (siehe README).") from None
    except (OSError, ValueError) as e:
        raise Fehler(f"Zugangsdatei ist nicht lesbar: {e}") from None
    if not isinstance(daten, dict) or not daten.get("refresh_token"):
        raise Fehler("Zugangsdatei enthält keinen Refresh-Token. Neu anmelden (siehe README).")
    return daten


def _token_schreiben(daten):
    """Atomar und nur für den Besitzer lesbar schreiben – der Refresh-Token ist der Schlüssel zum Konto."""
    ordner = os.path.dirname(TOKEN_DATEI) or "."
    os.makedirs(ordner, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=ordner, prefix=".token-")
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(daten, f)
        os.chmod(tmp, 0o600)
        os.replace(tmp, TOKEN_DATEI)
    except OSError:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def _jwt_inhalt(token):
    """Nutzlast eines JWT lesen (ohne Prüfung der Signatur – nur zum Anzeigen von Rechten und Ablauf)."""
    try:
        teil = token.split(".")[1]
        return json.loads(base64.urlsafe_b64decode(teil + "=" * (-len(teil) % 4)))
    except (IndexError, ValueError):
        return {}


def _rechte(token):
    scp = _jwt_inhalt(token).get("scp", [])
    return sorted(scp.split() if isinstance(scp, str) else [str(x) for x in scp])


def _rechte_pruefen(rechte):
    zuviel = sorted(BEFEHLS_RECHTE & set(rechte))
    if zuviel and not BEFEHLSRECHTE_DULDEN:
        raise Fehler(
            f"Der hinterlegte Tesla-Zugang hat Befehlsrechte ({', '.join(zuviel)}). Dieser Server arbeitet nur mit "
            "reinem Lesezugang. Neu anmelden und nur die Lese-Rechte freigeben (siehe README)."
        )


def zugangstoken():
    """Gültigen Access-Token liefern; bei Bedarf mit dem Refresh-Token erneuern und den neuen sofort speichern."""
    with _sperre:
        if _zugang["token"] and _zugang["ablauf"] - 60 > time.time():
            return _zugang["token"]
        if not CLIENT_ID:
            raise Fehler("TESLA_CLIENT_ID fehlt.")
        gespeichert = _token_lesen()
        status, antwort = _http("POST", f"{AUTH}/token", form={
            "grant_type": "refresh_token", "client_id": CLIENT_ID, "refresh_token": gespeichert["refresh_token"]})
        if status != 200 or not antwort.get("access_token"):
            raise Fehler(f"Tesla lehnt die Anmeldung ab ({status} {_fehlertext(antwort)}). Neu anmelden (siehe README).")
        # Tesla gibt bei jeder Erneuerung einen neuen Refresh-Token aus; der alte gilt danach nicht mehr.
        gespeichert["refresh_token"] = antwort.get("refresh_token") or gespeichert["refresh_token"]
        gespeichert["erneuert"] = dt.datetime.now().astimezone().isoformat(timespec="seconds")
        _token_schreiben(gespeichert)
        rechte = _rechte(antwort["access_token"])
        _rechte_pruefen(rechte)
        _zugang.update(token=antwort["access_token"], rechte=rechte,
                       ablauf=time.time() + int(antwort.get("expires_in", 3600)))
        return _zugang["token"]


# ---------------------------------------------------------------- Abrufe bei Tesla

_zaehler = {"tag": "", "anzahl": 0}
_cache = {}


def _zaehlen():
    heute = dt.date.today().isoformat()
    if _zaehler["tag"] != heute:
        _zaehler.update(tag=heute, anzahl=0)
    if _zaehler["anzahl"] >= TAGESGRENZE:
        raise Fehler(f"Tagesgrenze erreicht ({TAGESGRENZE} Abrufe bei Tesla). Morgen wieder, oder ABRUFE_PRO_TAG erhöhen.")
    _zaehler["anzahl"] += 1


def api(pfad, abfrage=None, methode="GET"):
    """Einen der erlaubten Aufrufe an die Fleet API senden und den Inhalt von „response“ zurückgeben."""
    if not any(m == methode and muster.match(pfad) for m, muster in ERLAUBT):
        raise Fehler(f"Aufruf nicht vorgesehen: {methode} {pfad}")
    url = API + pfad + ("?" + urllib.parse.urlencode(abfrage) if abfrage else "")
    for versuch in (1, 2):
        token = zugangstoken()
        _zaehlen()
        status, inhalt = _http(methode, url, kopf={"Authorization": f"Bearer {token}"})
        if status == 401 and versuch == 1:
            _zugang["ablauf"] = 0.0
            continue
        break
    if status == 200:
        return inhalt.get("response")
    text = _fehlertext(inhalt)
    if status == 408:
        raise Schlaeft("Das Auto schläft oder hat keinen Empfang. Live-Daten gibt es erst, wenn es wieder wach ist.")
    if status == 403:
        raise Fehler(f"Tesla verweigert den Aufruf (403 {text}). Vermutlich fehlt dem Zugang ein Lese-Recht.")
    if status == 429:
        raise Fehler("Tesla bremst gerade (429, zu viele Abrufe). Später noch einmal versuchen.")
    raise Fehler(f"Tesla antwortet mit {status} {text}".strip())


def _mit_cache(schluessel, sekunden, holen):
    alt = _cache.get(schluessel)
    if alt and time.time() - alt[0] < sekunden:
        return alt[1], alt[0]
    wert = holen()
    _cache[schluessel] = (time.time(), wert)
    return wert, _cache[schluessel][0]


def fahrzeuge():
    liste, _ = _mit_cache("fahrzeuge", 3600, lambda: api("/api/1/vehicles") or [])
    return liste


def fahrzeug():
    """Das Auto, um das es geht: TESLA_VIN, sonst das einzige im Konto."""
    liste = fahrzeuge()
    if WUNSCH_VIN:
        for f in liste:
            if str(f.get("vin", "")).upper() == WUNSCH_VIN:
                return f
        raise Fehler("Das Auto aus TESLA_VIN gibt es in diesem Konto nicht.")
    if len(liste) == 1:
        return liste[0]
    if not liste:
        raise Fehler("In diesem Tesla-Konto gibt es kein Fahrzeug.")
    namen = ", ".join(f"{f.get('display_name') or 'ohne Namen'} (…{str(f.get('vin', ''))[-6:]})" for f in liste)
    raise Fehler(f"Mehrere Fahrzeuge im Konto: {namen}. Eines über TESLA_VIN festlegen.")


# ---------------------------------------------------------------- Aufbereitung

def _km(meilen):
    return None if meilen is None else round(float(meilen) * MEILE, 1)


def _zeit(sekunden):
    return dt.datetime.fromtimestamp(sekunden).astimezone().isoformat(timespec="seconds")


def _ohne_leere(d):
    return {k: v for k, v in d.items() if v is not None}


def _offen(wert):
    return None if wert is None else bool(wert)


def aufbereiten(daten):
    """Rohdaten von Tesla (Meilen, englische Schlüssel) in eine knappe deutsche Übersicht in km, °C und bar."""
    laden = daten.get("charge_state") or {}
    klima = daten.get("climate_state") or {}
    fahrt = daten.get("drive_state") or {}
    zustand = daten.get("vehicle_state") or {}
    update = zustand.get("software_update") or {}
    aus = {
        "akku": _ohne_leere({
            "stand_prozent": laden.get("battery_level"),
            "nutzbar_prozent": laden.get("usable_battery_level"),
            "reichweite_km": _km(laden.get("battery_range")),
            "ladegrenze_prozent": laden.get("charge_limit_soc"),
            "ladezustand": laden.get("charging_state"),
            "ladeleistung_kw": laden.get("charger_power"),
            "geladen_kwh": laden.get("charge_energy_added"),
            "minuten_bis_voll": laden.get("minutes_to_full_charge"),
            "schnelllader": laden.get("fast_charger_type") or None,
            "ladeklappe_offen": _offen(laden.get("charge_port_door_open")),
        }),
        "klima": _ohne_leere({
            "innen_grad": klima.get("inside_temp"),
            "aussen_grad": klima.get("outside_temp"),
            "klima_an": _offen(klima.get("is_climate_on")),
            "soll_grad": klima.get("driver_temp_setting"),
        }),
        "zustand": _ohne_leere({
            "abgeschlossen": _offen(zustand.get("locked")),
            "jemand_im_auto": _offen(zustand.get("is_user_present")),
            "waechter_modus": _offen(zustand.get("sentry_mode")),
            "kilometerstand": _km(zustand.get("odometer")),
            "tueren_offen": [n for n, k in (("Fahrer vorn", "df"), ("Beifahrer vorn", "pf"), ("Fahrer hinten", "dr"),
                                            ("Beifahrer hinten", "pr")) if zustand.get(k)],
            "fenster_offen": [n for n, k in (("Fahrer vorn", "fd_window"), ("Beifahrer vorn", "fp_window"),
                                             ("Fahrer hinten", "rd_window"), ("Beifahrer hinten", "rp_window"))
                              if zustand.get(k)],
            "frunk_offen": _offen(zustand.get("ft")),
            "kofferraum_offen": _offen(zustand.get("rt")),
            "reifendruck_bar": _ohne_leere({n: (None if zustand.get(k) is None else round(float(zustand[k]), 2))
                                            for n, k in (("vorn_links", "tpms_pressure_fl"), ("vorn_rechts", "tpms_pressure_fr"),
                                                         ("hinten_links", "tpms_pressure_rl"), ("hinten_rechts", "tpms_pressure_rr"))}),
            "software": zustand.get("car_version"),
            "update": _ohne_leere({"status": update.get("status") or None,
                                   "version": (update.get("version") or "").strip() or None}) or None,
        }),
        "fahrt": _ohne_leere({
            "gang": fahrt.get("shift_state"),
            "tempo_kmh": None if fahrt.get("speed") is None else round(float(fahrt["speed"]) * MEILE),
            "ziel": fahrt.get("active_route_destination"),
            "km_bis_ziel": _km(fahrt.get("active_route_miles_to_arrival")),
            "minuten_bis_ziel": None if fahrt.get("active_route_minutes_to_arrival") is None
            else round(float(fahrt["active_route_minutes_to_arrival"])),
        }),
    }
    if STANDORT and fahrt.get("latitude") is not None:
        aus["standort"] = _ohne_leere({"breite": fahrt.get("latitude"), "laenge": fahrt.get("longitude"),
                                       "richtung_grad": fahrt.get("heading")})
    # Bereiche, zu denen Tesla nichts geliefert hat, ganz weglassen (sonst stünden dort nur leere Listen).
    for name, quelle in (("akku", laden), ("klima", klima), ("zustand", zustand), ("fahrt", fahrt)):
        if not quelle:
            aus.pop(name, None)
    return {k: v for k, v in aus.items() if v}


BEREICHE = ("alles", "akku", "klima", "zustand", "fahrt", "standort")


def _json(obj):
    return json.dumps(obj, ensure_ascii=False, indent=1)


# ---------------------------------------------------------------- MCP

mcp = MCPServer(
    name="tesla",
    title="Tesla",
    version=VERSION,
    instructions=(
        "Lesezugriff auf das Tesla-Fahrzeug über die Tesla Fleet API: Akku und Laden, Klima, Türen/Fenster/Schloss, "
        "Reifendruck, Kilometerstand, Fahrt und Standort, Ladestationen in der Nähe. Der Server kann das Auto nicht "
        "steuern – kein Schloss, keine Klimaanlage, kein Laden, kein Kofferraum. Schläft das Auto oder steht es ohne "
        "Empfang (Tiefgarage), gibt es keine Live-Daten; tesla_status liefert dann den letzten bekannten Stand mit Uhrzeit. "
        "Jeder Abruf kostet bei Tesla Guthaben: Antworten werden kurz zwischengespeichert, deshalb nicht in kurzen "
        "Abständen wiederholt abfragen. Angaben in km, °C und bar."
    ),
)


def werkzeug(fn):
    """Als MCP-Werkzeug anmelden; Netz- und Dateifehler mit ihrem Text zurückgeben."""
    @functools.wraps(fn)
    def huelle(*a, **k):
        try:
            return fn(*a, **k)
        except ToolError:
            raise
        except OSError as e:
            raise Fehler(str(e)) from e
    return mcp.tool()(huelle)


@werkzeug
def tesla_fahrzeuge() -> str:
    """Fahrzeuge im Tesla-Konto mit Namen und Zustand (online, asleep, offline). Weckt das Auto nicht."""
    return _json([{"name": f.get("display_name"), "vin_ende": str(f.get("vin", ""))[-6:], "zustand": f.get("state")}
                  for f in fahrzeuge()])


@werkzeug
def tesla_status(bereich: str = "alles") -> str:
    """Aktueller Stand des Autos. bereich: alles, akku, klima, zustand (Schloss, Türen, Fenster, Reifendruck,
    Kilometerstand, Software), fahrt oder standort. Weckt das Auto nicht: schläft es, kommt der letzte bekannte Stand."""
    if bereich not in BEREICHE:
        raise Fehler(f"bereich muss einer von {', '.join(BEREICHE)} sein.")
    if bereich == "standort" and not STANDORT:
        raise Fehler("Der Standort ist abgeschaltet (STANDORT_ERLAUBT=0).")
    vin = fahrzeug()["vin"]
    teile = "charge_state;climate_state;drive_state;vehicle_state" + (";location_data" if STANDORT else "")
    hinweis = None
    try:
        roh, stand = _mit_cache(f"daten:{vin}", CACHE_S,
                                lambda: api(f"/api/1/vehicles/{vin}/vehicle_data", {"endpoints": teile}) or {})
    except Schlaeft as e:
        alt = _cache.get(f"daten:{vin}")
        if not alt:
            raise
        stand, roh = alt
        hinweis = f"{e} Gezeigt wird der letzte bekannte Stand."
    aus = aufbereiten(roh)
    if bereich != "alles":
        aus = {bereich: aus.get(bereich, {})}
    return _json(_ohne_leere({"name": roh.get("display_name"), "stand": _zeit(stand), "hinweis": hinweis, **aus}))


@werkzeug
def tesla_ladestationen(anzahl: int = 5, auch_destination: bool = False) -> str:
    """Supercharger in der Nähe des Autos mit freien und vorhandenen Ladepunkten und Entfernung. Mit
    auch_destination zusätzlich Destination Charger. Das Auto muss wach sein."""
    if not STANDORT:
        raise Fehler("Ladestationen in der Nähe brauchen den Standort (STANDORT_ERLAUBT=0).")
    anzahl = max(1, min(int(anzahl), 20))
    vin = fahrzeug()["vin"]
    roh, stand = _mit_cache(f"lader:{vin}", max(CACHE_S, 120),
                            lambda: api(f"/api/1/vehicles/{vin}/nearby_charging_sites") or {})

    def eintrag(s):
        return _ohne_leere({"name": s.get("name"), "km": _km(s.get("distance_miles")), "frei": s.get("available_stalls"),
                            "gesamt": s.get("total_stalls"), "geschlossen": True if s.get("site_closed") else None})
    aus = {"stand": _zeit(stand), "supercharger": [eintrag(s) for s in (roh.get("superchargers") or [])[:anzahl]]}
    if auch_destination:
        aus["destination"] = [eintrag(s) for s in (roh.get("destination_charging") or [])[:anzahl]]
    return _json(aus)


def tesla_aufwecken() -> str:
    """Schlafendes Auto wecken, damit es Live-Daten liefert. Nur mit AUFWECKEN_ERLAUBT=1; kostet Akku und zählt bei
    Tesla als teurer Abruf. Danach etwa eine halbe Minute warten, bevor tesla_status neue Daten zeigt."""
    if not AUFWECKEN:
        raise Fehler("Aufwecken ist abgeschaltet. Mit AUFWECKEN_ERLAUBT=1 einschalten – es kostet Akku und Guthaben.")
    antwort = api(f"/api/1/vehicles/{fahrzeug()['vin']}/wake_up", methode="POST") or {}
    return _json({"zustand": antwort.get("state"), "hinweis": "Bis Daten kommen, vergeht meist eine halbe Minute."})


if AUFWECKEN:  # ohne die Freigabe taucht das Werkzeug gar nicht erst auf
    tesla_aufwecken = werkzeug(tesla_aufwecken)


@werkzeug
def tesla_zugang() -> str:
    """Zustand der Verbindung zu Tesla: Rechte des Zugangs, Ablauf, Abrufe heute und Einstellungen. Zeigt keine Tokens."""
    aus = {"version": VERSION, "api": API, "nur_lesen": True, "aufwecken_erlaubt": AUFWECKEN, "standort_erlaubt": STANDORT,
           "zwischenspeicher_sekunden": CACHE_S, "tagesgrenze": TAGESGRENZE}
    try:
        zugangstoken()
        aus.update(angemeldet=True, rechte=_zugang["rechte"], zugang_gueltig_bis=_zeit(_zugang["ablauf"]))
    except Fehler as e:
        aus.update(angemeldet=False, fehler=str(e))
    heute = dt.date.today().isoformat()
    aus["abrufe_heute"] = _zaehler["anzahl"] if _zaehler["tag"] == heute else 0
    return _json(aus)


# ---------------------------------------------------------------- Einmalige Anmeldung

def anmelde_adresse(state):
    return f"{AUTH}/authorize?" + urllib.parse.urlencode({
        "response_type": "code", "client_id": CLIENT_ID, "redirect_uri": REDIRECT, "scope": LESE_RECHTE,
        "state": state, "prompt": "login"})


def code_einloesen(eingabe, state):
    """Adresse (oder nur den Code) aus der Weiterleitung annehmen, gegen Tokens tauschen und speichern."""
    eingabe = eingabe.strip()
    code = eingabe
    if "://" in eingabe or "code=" in eingabe:
        teile = urllib.parse.parse_qs(urllib.parse.urlsplit(eingabe).query or eingabe.partition("?")[2])
        if teile.get("error"):
            raise Fehler(f"Tesla meldet: {teile['error'][0]}")
        if teile.get("state", [state])[0] != state:
            raise Fehler("Die Adresse gehört nicht zu dieser Anmeldung (state passt nicht). Von vorn beginnen.")
        code = (teile.get("code") or [""])[0]
    if not code:
        raise Fehler("In der Eingabe steckt kein Code.")
    status, antwort = _http("POST", f"{AUTH}/token", form={
        "grant_type": "authorization_code", "client_id": CLIENT_ID, "client_secret": CLIENT_SECRET, "code": code,
        "audience": API, "redirect_uri": REDIRECT})
    if status != 200 or not antwort.get("refresh_token"):
        raise Fehler(f"Tesla hat den Code nicht angenommen ({status} {_fehlertext(antwort)}).")
    rechte = _rechte(antwort.get("access_token", ""))
    _rechte_pruefen(rechte)
    _token_schreiben({"refresh_token": antwort["refresh_token"],
                      "angemeldet": dt.datetime.now().astimezone().isoformat(timespec="seconds")})
    return rechte


def anmelden():
    if not CLIENT_ID or not CLIENT_SECRET:
        raise SystemExit("TESLA_CLIENT_ID und TESLA_CLIENT_SECRET müssen gesetzt sein (.env).")
    state = secrets.token_urlsafe(16)
    print("1. Diese Adresse im Browser öffnen und bei Tesla anmelden. Nur die Lese-Rechte freigeben:\n")
    print("   " + anmelde_adresse(state) + "\n")
    print(f"2. Danach leitet Tesla auf {REDIRECT} weiter. Die Seite lädt nicht – das ist richtig so.")
    print("   Die vollständige Adresse aus der Adresszeile kopieren und hier einfügen:\n")
    try:
        rechte = code_einloesen(input("> "), state)
    except Fehler as e:
        raise SystemExit(f"Fehlgeschlagen: {e}") from None
    print(f"\nAngemeldet. Rechte: {', '.join(rechte) or 'unbekannt'}. Zugang gespeichert in {TOKEN_DATEI}.")


# ---------------------------------------------------------------- Start

def zugaenge(env=None):
    """Alle Zugänge als Liste (Name, Token). MCP_TOKEN ist der erste, MCP_TOKEN_<NAME> legt weitere mit denselben
    Rechten an. Ein fehlerhafter weiterer Zugang gilt nicht und hält den Server nicht auf."""
    env = os.environ if env is None else env
    aus = [(re.sub(r"[^\w-]", "", env.get("MCP_NAME", ""))[:30] or "haupt", env.get("MCP_TOKEN", ""))]
    for schluessel in sorted(env):
        treffer = re.fullmatch(r"MCP_TOKEN_([A-Z0-9_]{1,30})", schluessel)
        token = env[schluessel].strip() if treffer else ""
        if not token:
            continue
        name = treffer[1].lower()
        if len(token) < 32:
            print(f"Zugang „{name}“ gilt nicht: Token kürzer als 32 Zeichen", flush=True)
        elif any(token == t or name == n for n, t in aus):
            print(f"Zugang „{name}“ gilt nicht: Token oder Name ist schon vergeben", flush=True)
        else:
            aus.append((name, token))
    return aus


def _werkzeuge(roh):
    """Namen der aufgerufenen Werkzeuge für das Protokoll."""
    try:
        daten = json.loads(roh)
    except (ValueError, RecursionError):
        return ""
    rufe = [n for n in (daten if isinstance(daten, list) else [daten]) if isinstance(n, dict) and n.get("method") == "tools/call"]
    namen = [(n.get("params") or {}).get("name", "?") if isinstance(n.get("params"), dict) else "?" for n in rufe[:10]]
    return " ".join("werkzeug=" + re.sub(r"[^\w.-]+", "_", str(n))[:40] for n in namen)


def mit_token(app, liste=None):
    """ASGI-Hülle: jede HTTP-Anfrage braucht 'Authorization: Bearer <Token>' eines Zugangs (außer /gesund).
    Werkzeugaufrufe und abgewiesene Anfragen ergeben eine Zeile im Protokoll, ohne Fahrzeugdaten."""
    liste = zugaenge() if liste is None else liste

    def erkennen(auth):
        # Bytes vergleichen: compare_digest lehnt Text mit Umlauten u. Ä. mit einem Fehler ab
        if not auth.startswith(b"Bearer "):
            return None
        wer = None
        for name, token in liste:      # immer alle vergleichen, damit die Dauer nichts verrät
            if hmac.compare_digest(auth[7:].strip(), token.encode()):
                wer = name
        return wer

    def protokoll(zeile):
        print(f"{dt.datetime.now().isoformat(timespec='seconds')} zugriff {zeile}", flush=True)

    async def huelle(scope, receive, send):
        if scope["type"] != "http":
            return await app(scope, receive, send)
        if scope.get("path") == "/gesund":
            await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"text/plain")]})
            return await send({"type": "http.response.body", "body": f"ok {VERSION}".encode()})
        wer = erkennen(dict(scope.get("headers") or []).get(b"authorization", b""))
        if wer is None:
            protokoll("401 abgewiesen")
            await send({"type": "http.response.start", "status": 401,
                        "headers": [(b"content-type", b"application/json"), (b"www-authenticate", b"Bearer")]})
            return await send({"type": "http.response.body", "body": b'{"error":"unauthorized"}'})
        teile, groesse = [], 0

        async def mitlesen():
            nonlocal groesse
            nachricht = await receive()
            groesse += len(nachricht.get("body", b""))
            if groesse <= 1024 * 1024:
                teile.append(nachricht.get("body", b""))
            return nachricht

        try:
            return await app(scope, mitlesen, send)
        finally:
            if was := _werkzeuge(b"".join(teile)):
                protokoll(f"wer={wer} {was}")
    return huelle


def main():
    if sys.argv[1:2] == ["anmelden"]:
        return anmelden()
    liste = zugaenge()
    if len(TOKEN) < 32:
        raise SystemExit("MCP_TOKEN fehlt oder ist kürzer als 32 Zeichen (z. B. openssl rand -hex 32)")
    if not CLIENT_ID:
        raise SystemExit("TESLA_CLIENT_ID fehlt (.env)")
    app = mcp.streamable_http_app(
        stateless_http=True,
        json_response=True,
        host="0.0.0.0",
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )
    print(f"Tesla MCP {VERSION} auf Port {PORT}, Pfad /mcp, nur lesen"
          + (", Aufwecken erlaubt" if AUFWECKEN else ""), flush=True)
    print("Zugänge: " + ", ".join(n for n, _ in liste), flush=True)
    uvicorn.run(mit_token(app, liste), host="0.0.0.0", port=PORT, log_level="warning", proxy_headers=True, forwarded_allow_ips="*")


if __name__ == "__main__":
    main()
