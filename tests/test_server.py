import asyncio
import json
import os
import stat

import pytest
import server


def test_status_rechnet_in_km_und_nennt_offenes(api):
    aus = json.loads(server.tesla_status())
    assert aus["name"] == "Tester"
    assert aus["akku"]["stand_prozent"] == 52
    assert aus["akku"]["reichweite_km"] == 320.2
    assert aus["akku"]["ladegrenze_prozent"] == 70
    assert "schnelllader" not in aus["akku"]
    assert aus["zustand"]["abgeschlossen"] is True
    assert aus["zustand"]["kilometerstand"] == 3740.1
    assert aus["zustand"]["fenster_offen"] == ["Fahrer vorn"]
    assert aus["zustand"]["tueren_offen"] == []
    assert aus["zustand"]["reifendruck_bar"]["vorn_rechts"] == 2.88
    assert "update" not in aus["zustand"]
    assert aus["standort"] == {"breite": 51.33, "laenge": 6.56, "richtung_grad": 90}
    assert "hinweis" not in aus


def test_bereich_begrenzt_die_ausgabe(api):
    aus = json.loads(server.tesla_status("akku"))
    assert set(aus) == {"name", "stand", "akku"}
    with pytest.raises(server.Fehler):
        server.tesla_status("alarm")


def test_zweiter_abruf_kommt_aus_dem_zwischenspeicher(api):
    server.tesla_status()
    server.tesla_status("klima")
    assert sum(1 for _, pfad in api.anfragen if "vehicle_data" in pfad) == 1


def test_schlafendes_auto_zeigt_letzten_stand(api):
    server.tesla_status()
    api.schlaeft = True
    server._cache["daten:LRW3E7FS0TC123456"] = (server._cache["daten:LRW3E7FS0TC123456"][0] - 3600,
                                                server._cache["daten:LRW3E7FS0TC123456"][1])
    aus = json.loads(server.tesla_status("akku"))
    assert "letzte bekannte Stand" in aus["hinweis"]
    assert aus["akku"]["stand_prozent"] == 52


def test_schlafendes_auto_ohne_vorwissen_meldet_es(api):
    api.schlaeft = True
    with pytest.raises(server.Schlaeft):
        server.tesla_status()


def test_refresh_token_wird_erneuert_und_gespeichert(api):
    server.tesla_fahrzeuge()
    with open(server.TOKEN_DATEI) as f:
        assert json.load(f)["refresh_token"] == "refresh-2"
    assert stat.S_IMODE(os.stat(server.TOKEN_DATEI).st_mode) == 0o600
    # Der Access-Token gilt weiter: kein zweiter Tausch.
    server.tesla_status()
    assert len(api.token_formulare) == 1
    assert "client_secret" not in api.token_formulare[0]


def test_zugang_mit_befehlsrechten_wird_abgelehnt(api):
    api.rechte = [*api.rechte, "vehicle_cmds"]
    with pytest.raises(server.Fehler, match="Befehlsrechte"):
        server.tesla_status()
    assert not any("vehicle_data" in pfad for _, pfad in api.anfragen)


def test_nur_vorgesehene_aufrufe(api):
    vin = "LRW3E7FS0TC123456"
    for methode, pfad in (("POST", f"/api/1/vehicles/{vin}/command/door_unlock"), ("POST", f"/api/1/vehicles/{vin}/wake_up"),
                          ("GET", f"/api/1/vehicles/{vin}/command/door_unlock"), ("DELETE", "/api/1/vehicles"),
                          ("GET", "/api/1/users/me")):
        with pytest.raises(server.Fehler, match="nicht vorgesehen"):
            server.api(pfad, methode=methode)
    assert api.anfragen == []
    assert all(methode == "GET" for methode, _ in server.ERLAUBT)


def test_aufwecken_ist_abgeschaltet(api):
    with pytest.raises(server.Fehler, match="abgeschaltet"):
        server.tesla_aufwecken()
    assert not any(methode == "POST" and "wake_up" in pfad for methode, pfad in api.anfragen)
    assert "tesla_aufwecken" not in [w.name for w in asyncio.run(server.mcp.list_tools())]


def test_ladestationen(api):
    aus = json.loads(server.tesla_ladestationen(anzahl=1))
    assert aus["supercharger"] == [{"name": "Krefeld", "km": 3.2, "frei": 7, "gesamt": 12}]
    assert "destination" not in aus
    assert json.loads(server.tesla_ladestationen(auch_destination=True))["supercharger"][1]["geschlossen"] is True


def test_tagesgrenze(api):
    server._zaehler.update(tag=server.dt.date.today().isoformat(), anzahl=50)
    with pytest.raises(server.Fehler, match="Tagesgrenze"):
        server.tesla_status()


def test_mehrere_fahrzeuge_brauchen_eine_auswahl(api):
    api.fahrzeuge = [*api.fahrzeuge, {"vin": "LRW3E7FS0TC999999", "display_name": "Zweitwagen", "state": "asleep"}]
    with pytest.raises(server.Fehler, match="TESLA_VIN"):
        server.tesla_status()
    assert [f["vin_ende"] for f in json.loads(server.tesla_fahrzeuge())] == ["123456", "999999"]


def test_zugang_zeigt_rechte_aber_keine_tokens(api):
    server.tesla_status()
    text = server.tesla_zugang()
    aus = json.loads(text)
    assert aus["angemeldet"] is True and aus["nur_lesen"] is True and aus["aufwecken_erlaubt"] is False
    assert "vehicle_device_data" in aus["rechte"]
    assert aus["abrufe_heute"] == 2
    assert "refresh-" not in text and "eyJ" not in text


def test_ohne_anmeldung_klare_meldung(api):
    os.unlink(server.TOKEN_DATEI)
    with pytest.raises(server.Fehler, match="anmelden"):
        server.tesla_status()
    assert json.loads(server.tesla_zugang())["angemeldet"] is False


def test_anmeldung_bittet_nur_um_leserechte_und_speichert(api):
    adresse = server.anmelde_adresse("abc")
    assert "vehicle_cmds" not in adresse and "vehicle_device_data" in adresse and "state=abc" in adresse
    rechte = server.code_einloesen("http://localhost:8766/callback?code=guter-code&state=abc", "abc")
    assert "vehicle_location" in rechte
    with open(server.TOKEN_DATEI) as f:
        assert json.load(f)["refresh_token"] == "refresh-2"
    form = api.token_formulare[-1]
    assert form["audience"] == server.API and form["client_secret"] == "geheim"


def test_anmeldung_lehnt_fremde_adresse_und_befehlsrechte_ab(api):
    with pytest.raises(server.Fehler, match="state"):
        server.code_einloesen("http://localhost:8766/callback?code=guter-code&state=fremd", "abc")
    api.rechte = [*api.rechte, "vehicle_charging_cmds"]
    with pytest.raises(server.Fehler, match="Befehlsrechte"):
        server.code_einloesen("guter-code", "abc")
    with open(server.TOKEN_DATEI) as f:
        assert json.load(f)["refresh_token"] == "refresh-1"


def _anfrage(app, pfad, kopf=()):
    gesendet = []

    async def empfangen():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def senden(nachricht):
        gesendet.append(nachricht)

    asyncio.run(app({"type": "http", "path": pfad, "headers": list(kopf)}, empfangen, senden))
    return gesendet[0]["status"]


def test_ohne_bearer_token_kein_zugriff():
    drin = []

    async def app(scope, receive, send):
        drin.append(scope["path"])
        await send({"type": "http.response.start", "status": 200, "headers": []})

    huelle = server.mit_token(app)
    assert _anfrage(huelle, "/mcp") == 401
    assert _anfrage(huelle, "/mcp", [(b"authorization", b"Bearer falsch")]) == 401
    assert _anfrage(huelle, "/gesund") == 200
    assert drin == []
    assert _anfrage(huelle, "/mcp", [(b"authorization", b"Bearer " + b"t" * 40)]) == 200
    assert drin == ["/mcp"]


def test_weitere_zugaenge_und_protokoll(capsys):
    env = {"MCP_TOKEN": "t" * 40, "MCP_NAME": "erster", "MCP_TOKEN_PC": "p" * 40, "MCP_TOKEN_KURZ": "k" * 31,
           "MCP_TOKEN_DOPPELT": "t" * 40, "MCP_TOKEN_LEER": ""}
    liste = server.zugaenge(env)
    assert liste == [("erster", "t" * 40), ("pc", "p" * 40)]

    async def app(scope, receive, send):
        await receive()
        await send({"type": "http.response.start", "status": 200, "headers": []})

    koerper = json.dumps({"method": "tools/call", "params": {"name": "tesla_status\nzugriff wer=x", "arguments": {"bereich": "geheim"}}})

    def ruf(token):
        gesendet = []

        async def empfangen():
            return {"type": "http.request", "body": koerper.encode(), "more_body": False}

        async def senden(nachricht):
            gesendet.append(nachricht["type"] == "http.response.start" and nachricht["status"])

        asyncio.run(server.mit_token(app, liste)({"type": "http", "path": "/mcp", "headers": [(b"authorization", token)]},
                                                 empfangen, senden))
        return gesendet[0]

    assert [ruf(b"Bearer " + t) for t in (b"t" * 40, b"p" * 40, b"k" * 31, "ü".encode(), b"")] == [200, 200, 401, 401, 401]
    aus = capsys.readouterr().out
    assert "zugriff wer=erster werkzeug=tesla_status_zugriff_wer_x\n" in aus and "zugriff wer=pc werkzeug=" in aus
    assert aus.count("401 abgewiesen") == 3 and "geheim" not in aus and "p" * 40 not in aus and "k" * 31 not in aus
