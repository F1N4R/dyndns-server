#!/usr/bin/env python3
"""DynDNS für eine FRITZ!Box und einen lokalen Linux-Reverse-Proxy."""
import hmac
import ipaddress as ip
import json
import logging
import os
import re
import subprocess
import threading
import time
from datetime import datetime

import requests
from flask import Flask, Response, request

app = Flask(__name__)
# Zwei getrennte Zugangsdaten aus der Umgebung des Prozesses laden.
# API_TOKEN gilt für Hetzner, STATIC_TOKEN für eingehende FRITZ!Box-Anfragen.
API_TOKEN = os.environ["HETZNER_API_TOKEN"]
STATIC_TOKEN = os.environ["DYNDNS_TOKEN"]
if not API_TOKEN.strip() or not STATIC_TOKEN.strip():
    raise RuntimeError("Leere Tokens sind unzulässig")
# Nur die Zone und der relative Name sind konfigurierbar. Der API-Token
# darf ausschließlich an die feste Hetzner-API gesendet werden.
ZONE = os.environ["HETZNER_ZONE_ID"].strip()
NAME = os.environ["HETZNER_RECORD_NAME"].strip()
if not re.fullmatch(r"[1-9][0-9]*", ZONE):
    raise RuntimeError("HETZNER_ZONE_ID muss eine positive Zahl sein")
if NAME != "@" and not all(re.fullmatch(r"[A-Za-z0-9_-]{1,63}", part) for part in NAME.split(".")):
    raise RuntimeError("HETZNER_RECORD_NAME muss ein relativer DNS-Name oder @ sein")
BASE = f"https://api.hetzner.cloud/v1/zones/{ZONE}/rrsets/{NAME}"
COMMENT = os.getenv("DYNDNS_COMMENT", "DynDNS Script").strip() or "DynDNS Script"
app.logger.setLevel(logging.INFO)
# Serialisiert Updates innerhalb eines Python-Prozesses.
LOCK = threading.Lock()


def public4(value):
    """Prüft die öffentliche IPv4 und gibt sie als Text für den A-Eintrag zurück."""
    addr = ip.IPv4Address(value)
    if not addr.is_global or addr.is_multicast or addr.is_reserved:
        raise ValueError("Keine öffentliche IPv4")
    return str(addr)


def lan_network(value):
    """Liest das IPv6-LAN-Präfix der FRITZ!Box und nimmt ohne Längenangabe /64 an."""
    if not value or "%" in value:
        raise ValueError("LAN-Präfix fehlt")
    net = ip.IPv6Network(value if "/" in value else value + "/64")
    # Nur globale Unicast-Präfixe mit Platz für mindestens 64 Bit Interface-ID.
    if not 1 <= net.prefixlen <= 64 or not net.subnet_of(ip.IPv6Network("2000::/3")):
        raise ValueError("Ungültiges LAN-Präfix")
    return net


def local6(net):
    """Ermittelt die IPv6 des LXC im gemeldeten Netz. Ohne Treffer folgt None.

    Bei net=None entfällt der Präfixvergleich. Mehrere geeignete Adressen
    lösen einen Fehler aus, damit der AAAA-Eintrag kein zufälliges Ziel erhält.
    """
    # ip liest die Adressen im Netzwerk-Namensraum des laufenden Skripts.
    # Das Skript muss daher im Reverse-Proxy-LXC laufen.
    cmd = ["ip", "-j", "-6", "addr", "show"]
    if os.getenv("DYNDNS_INTERFACE"):
        cmd += ["dev", os.environ["DYNDNS_INTERFACE"]]
    data = subprocess.check_output(cmd + ["scope", "global"], timeout=2)
    candidates = set()
    for dev in json.loads(data):
        # Manche Ausgaben enthalten leere Objekte neben den Schnittstellen.
        if "addr_info" not in dev:
            if dev:
                app.logger.warning("ip -j: addr_info fehlt, Felder: %s", sorted(dev))
            continue
        for info in dev["addr_info"]:
            # ip kann die Liste mit einem leeren Objekt abschließen.
            if not info:
                continue
            if not info.get("local"):
                app.logger.warning("ip -j: local fehlt, Felder: %s", sorted(info))
                continue
            # Wechselnde, auslaufende und noch nicht bestätigte Adressen überspringen.
            if any(info.get(k) for k in ("temporary", "deprecated", "tentative", "dadfailed")):
                continue
            addr = ip.IPv6Address(info["local"])
            if addr.is_global and not addr.is_multicast and info.get("preferred_life_time", 1):
                if net is None or addr in net:
                    candidates.add(str(addr))
    if len(candidates) > 1:
        raise RuntimeError("Mehrere IPv6-Adressen, Schnittstelle prüfen")
    return next(iter(candidates), None)


def sync(session, kind, value):
    """Gleicht A oder AAAA mit Hetzner ab und meldet eine bestätigte Änderung mit True.

    False bedeutet, dass der Eintrag bereits stimmt. Fehler werden an update()
    weitergegeben, damit der andere Adresstyp unabhängig bearbeitet werden kann.
    """
    url = f"{BASE}/{kind}"

    def read_record():
        """Liest Adresse und Kommentar zusammen, auch zur Kontrolle nach dem Schreiben."""
        res = session.get(url, timeout=3)
        res.raise_for_status()
        records = res.json()["rrset"]["records"]
        # set_records ersetzt alle Werte dieses Typs. Weitere Ziele schützen.
        if len(records) != 1:
            raise RuntimeError("RRSet muss genau einen Eintrag enthalten")
        return records[0]

    record = read_record()
    # IPv6-Schreibweisen vereinheitlichen. Nur eine neue IP zählt für "good".
    target = ip.ip_address(value)
    changed = ip.ip_address(record["value"]) != target
    old_comment = record.get("comment") or ""
    # Alte Skriptkommentare einmalig umstellen. Den Zeitstempel bei späteren
    # identischen Anfragen beibehalten, um unnötige API-Schreibzugriffe zu vermeiden.
    migrate = old_comment in ("", "DynDNS") or old_comment.startswith("DDNS Auto-Update via Python am ")
    if not changed and not migrate:
        app.logger.info("Hetzner %s unverändert: %s", kind, value)
        return False
    # Lokale Zeit des LXC einschließlich UTC-Versatz (Sommer-/Winterzeit).
    stamp = datetime.now().astimezone().isoformat(sep=" ", timespec="seconds")
    comment = f"{COMMENT} at {stamp}"
    if changed:
        app.logger.info("Hetzner %s: %s -> %s", kind, record["value"], value)
    else:
        app.logger.info("Hetzner %s unverändert: %s, erneuere Kommentar", kind, value)
    res = session.post(url + "/actions/set_records",
                       json={"records": [{"value": value, "comment": comment}]},
                       timeout=4, allow_redirects=False)
    res.raise_for_status()
    action = res.json()["action"]
    if action["status"] == "error":
        raise RuntimeError("Hetzner-Aktion fehlgeschlagen")
    # Hetzner kann den Auftrag asynchron ausführen. Den Wert über die API
    # nachlesen, bevor die FRITZ!Box eine Erfolgsmeldung bekommt.
    for delay in (0, 0.3, 0.7, 1.5):
        time.sleep(delay)
        current = read_record()
        if ip.ip_address(current["value"]) == target and current.get("comment") == comment:
            app.logger.info("Hetzner %s bestätigt: %s (%s)", kind, value, comment)
            return changed
    raise RuntimeError("Änderung noch nicht bestätigt")


def reply(body, status=200):
    """Erzeugt eine einzeilige DynDNS-Antwort und verhindert deren Zwischenspeicherung."""
    response = Response(body + "\n", status=status, mimetype="text/plain")
    response.headers["Cache-Control"] = "no-store"
    if status == 401:
        response.headers["WWW-Authenticate"] = 'Basic realm="DynDNS"'
    # Nur die vorbereitete Antwort protokollieren. Ob die Box sie akzeptiert,
    # zeigt ihr Ereignisprotokoll. Regelmäßige Health-Checks bleiben still.
    if request.endpoint == "update":
        app.logger.log(logging.INFO if status == 200 else logging.WARNING,
                       "Antwort an FRITZ!Box: %s | HTTP %d", body, status)
    return response


@app.get("/update")
def update():
    """Verarbeitet GET /update mit ipv4, prefix oder beiden Parametern."""
    # Keine vollständigen URLs oder Header ins Journal schreiben (Zugangsdaten).
    app.logger.info("DynDNS-Anfrage von %s", request.remote_addr)
    # Basic Auth oder den bisherigen URL-Parameter token akzeptieren.
    # compare_digest vermeidet einen vorzeitigen Abbruch beim Zeichenvergleich.
    auth = request.authorization
    password = auth.password if auth and auth.type == "basic" else ""
    if not any(hmac.compare_digest((v or "").encode(), STATIC_TOKEN.encode())
               for v in (password, request.args.get("token"))):
        app.logger.warning("Authentifizierung fehlgeschlagen")
        return reply("badauth", 401)
    app.logger.info("Authentifizierung erfolgreich")
    if request.method != "GET":
        return reply("badrequest", 405)
    args = request.args
    try:
        # Fehlen beide Parameter, löst die alte URL eine lokale Ermittlung aus.
        # Bei nur einem Parameter wird ausschließlich dessen Adresstyp bearbeitet.
        legacy = "ipv4" not in args and "prefix" not in args
        v4 = public4(args["ipv4"]) if "ipv4" in args else None
        net = lan_network(args["prefix"]) if "prefix" in args else None
    except ValueError:
        app.logger.warning("Ungültige IPv4 oder ungültiges LAN-Präfix")
        return reply("badrequest", 400)
    # Nur validierte Werte protokollieren, keine ungeprüften Anfrageparameter.
    if v4:
        app.logger.info("IPv4 von FRITZ!Box: %s", v4)
    if net:
        app.logger.info("IPv6-Präfix von FRITZ!Box: %s", net)
    if legacy:
        app.logger.info("Aufruf ohne Adressparameter, verwende ipify und lokale IPv6")

    # Bei einem länger laufenden Update einen temporären Fehler zurückgeben.
    if not LOCK.acquire(timeout=3):
        app.logger.warning("Vorheriges Update läuft noch")
        return reply("911", 503)
    try:
        values = {}
        failed = False
        if legacy:
            try:
                res = requests.get("https://api.ipify.org", timeout=4)
                res.raise_for_status()
                v4 = public4(res.text.strip())
                app.logger.info("IPv4 von ipify: %s", v4)
            except (requests.RequestException, ValueError):
                app.logger.warning("IPv4-Abfrage fehlgeschlagen")
                failed = True
        if v4:
            values["A"] = v4
        if net or legacy:
            try:
                # Nach einem Präfixwechsel kann der LXC die neue Adresse erst
                # kurz nach der FRITZ!Box erhalten. Sofort und nach 1 und 3 s prüfen.
                for delay in (0, 1, 2):
                    time.sleep(delay)
                    addr = local6(net)
                    if addr:
                        app.logger.info("LXC-IPv6: %s", addr)
                        values["AAAA"] = addr
                        break
                else:
                    raise RuntimeError("Keine passende LXC-Adresse")
            except (OSError, subprocess.SubprocessError, ValueError, RuntimeError, KeyError) as exc:
                app.logger.warning("LXC-IPv6 nicht verfügbar (%s): %s", type(exc).__name__, exc)
                failed = True

        changed = False
        with requests.Session() as session:
            session.headers.update(Authorization="Bearer " + API_TOKEN)
            for kind, value in values.items():
                try:
                    if sync(session, kind, value):
                        changed = True
                except (requests.RequestException, ValueError, RuntimeError, KeyError) as exc:
                    app.logger.error("%s fehlgeschlagen (%s)", kind, exc)
                    failed = True
        # Auch ein Teilerfolg zählt für die FRITZ!Box als temporärer Fehler.
        # Bereits erfolgreiche Änderungen bleiben bei Hetzner bestehen.
        if failed or not values:
            return reply("911", 503)
        # good = mindestens eine Änderung, nochg = alle Werte bereits aktuell.
        # Bei einem gemeinsamen Update steht die IPv4 zuerst im Wörterbuch.
        return reply(("good " if changed else "nochg ") + next(iter(values.values())))
    finally:
        LOCK.release()


@app.get("/health")
def health():
    """Prüft für Uptime Kuma nur die Erreichbarkeit von Flask, ohne DNS- oder API-Abfrage."""
    return reply("OK")


if __name__ == "__main__":
    # Lokaler Teststart. Beim Import durch einen WSGI-Server
    # übernimmt dieser das Öffnen des Ports.
    logging.basicConfig(level=logging.INFO)
    logging.getLogger("werkzeug").setLevel(logging.WARNING)
    app.run(host=os.getenv("DYNDNS_HOST", "127.0.0.1"), port=int(os.getenv("DYNDNS_PORT", "8080")), debug=False)
