# DynDNS-Server für FRITZ!Box und Hetzner DNS

Der Dienst setzt den A-Eintrag auf die öffentliche IPv4 der FRITZ!Box. Für AAAA sucht er auf dem Zielsystem eine gültige globale IPv6 im übermittelten LAN-Präfix. Damit zeigt der DNS-Name auf den Server hinter der FRITZ!Box. Weitere Dienste können per CNAME auf diesen Namen verweisen.

## Voraussetzungen

- Linux mit systemd, Python ab 3.11 und iproute2. Die Befehle gelten für Debian als root.
- Der Dienst läuft im Netzwerk-Namensraum des Zielservers, etwa direkt im Reverse-Proxy-LXC.
- In der Hetzner-Zone für jeden verwendeten Typ genau einen vorhandenen Wert anlegen. Mehrere Werte pro RRSet werden zum Schutz vor Überschreiben abgelehnt. Die TTL wird bei Hetzner verwaltet.
- Ein schreibberechtigter Hetzner-API-Token für das Projekt der Zone und ein separates zufälliges Kennwort für die FRITZ!Box.

## 1. Installation

```bash
apt update
apt install -y git python3-venv iproute2 curl
git clone https://github.com/F1N4R/dyndns-server.git /opt/dyndns-server
cd /opt/dyndns-server
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python check_dyndns.py
ip -6 addr show scope global
```

Der Test simuliert Hetzner und die lokalen IP-Adressen. Bei Erfolg erscheint `OK`.

## 2. Konfiguration

Die Vorlage nur bei der Ersteinrichtung kopieren. systemd liest die Datei beim Start. Eine Aktivierung der venv oder python-dotenv ist dafür unnötig.

```bash
cd /opt/dyndns-server
test -e /etc/dyndns-server.env || install -m 600 .env.example /etc/dyndns-server.env
nano /etc/dyndns-server.env
```

| Variable | Bedeutung |
| --- | --- |
| HETZNER_API_TOKEN | API-Token mit Schreibzugriff |
| HETZNER_ZONE_ID | Numerische ID der DNS-Zone |
| HETZNER_RECORD_NAME | Relativer Name, z. B. `gateway` für `gateway.example.org` in der Zone `example.org`. Für die Zone selbst `@` verwenden. |
| DYNDNS_TOKEN | Eigenes Kennwort für die Box. Niemals den Hetzner-Token verwenden. |
| DYNDNS_INTERFACE | Optional, z. B. `eth0` ohne den Zusatz `@if…`. Leer prüft alle Interfaces. |
| DYNDNS_COMMENT | Text vor ` at <Zeitstempel>`. Werte mit Leerzeichen in Anführungszeichen setzen. |
| DYNDNS_HOST | Standard `127.0.0.1` für einen lokalen HTTPS-Proxy. Für direkten LAN-Zugriff die LAN-IPv4 des Servers eintragen. |
| DYNDNS_PORT | Standard `8080`. Beide Listener-Variablen in der Service-Datei über die Umgebung setzen. |

Die echte Konfiguration außerhalb des Repositories aufbewahren. Bei einem Wechsel von einer älteren Installation die vorhandenen Tokens übernehmen und Zone, Record-Name sowie Listener ergänzen. Ein bestehender Dienst auf demselben Port muss vor dem Wechsel gestoppt werden.

## 3. Dienst starten

```bash
cd /opt/dyndns-server
install -m 644 dyndns-server.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now dyndns-server.service
systemctl status dyndns-server.service
curl -i http://127.0.0.1:8080/health
```

Adresse und Port an die Konfiguration anpassen. `/health` prüft nur die Erreichbarkeit der Anwendung. Gunicorn verwendet einen Worker, damit die prozessinterne Sperre gleichzeitige Änderungen serialisiert. Nach Änderungen an der Umgebungsdatei genügt `systemctl restart dyndns-server.service`.

## 4. FRITZ!Box einrichten

Unter **Internet → Freigaben → DynDNS** den benutzerdefinierten Anbieter auswählen. Den vollständigen DNS-Namen als Domain, etwa `gateway.example.org`, einen Benutzernamen wie `fritz` und den Wert von `DYNDNS_TOKEN` als Kennwort eintragen.

Beispiel für einen erreichbaren HTTPS-Proxy mit gültigem Zertifikat, der den Authorization-Header an den Dienst weiterleitet. Den Hostnamen ersetzen und die Platzhalter in spitzen Klammern stehen lassen.

```text
https://update.example.org/update?ipv4=<ipaddr>&prefix=<ip6lanprefix>&ipv6=<ip6addr>
```

**Dual-Stack und Statusanzeige.** Im Praxistest zeigte die FRITZ!Box nach Ergänzung von `&ipv6=<ip6addr>` und erneutem Speichern für IPv4 und IPv6 jeweils „angemeldet“ an. Zuvor stand der IPv6-Status trotz erfolgreicher AAAA-Aktualisierung auf „unbekannt“. Der Dienst ignoriert die mitgesendete Router-IPv6. Für den AAAA-Eintrag wählt er weiterhin die global routbare IPv6-Adresse des Zielservers im LAN-Präfix `<ip6lanprefix>` aus.

Den Zugriff auf die Box beschränken. Der Update-Endpunkt muss auch nach einem IP-Wechsel erreichbar sein. Bei direktem LAN-Zugriff spricht der Dienst HTTP. Dabei wird das Kennwort unverschlüsselt übertragen. Den Port nicht ins Internet freigeben. Für einen reinen IPv6-Anschluss nur `?prefix=<ip6lanprefix>` verwenden, für IPv4 nur `?ipv4=<ipaddr>`. Ohne `ipv4` und `prefix` greift der Altbetrieb auf ipify und die lokale IPv6-Auswahl zurück.

## 5. Update prüfen

```bash
journalctl -u dyndns-server.service -f
```

Die Einstellungen der Box erneut übernehmen. Im Journal stehen Quelladresse, Authentifizierung, gültige IP-Daten, Hetzner-Abgleich und vorbereitete HTTP-Antwort. Die Annahme durch die Box im Ereignisprotokoll prüfen.

| Antwort | Bedeutung |
| --- | --- |
| HTTP 200 · good | Mindestens eine IP geändert und über die API bestätigt |
| HTTP 200 · nochg | IPs unverändert, eventuell alten Skriptkommentar erneuert |
| HTTP 401 · badauth | Kennwort oder Weiterleitung des Authorization-Headers prüfen |
| HTTP 400 · badrequest | IPv4 oder Präfix ungültig |
| HTTP 503 · 911 | Journal prüfen. Mögliche Ursachen sind fehlende oder mehrdeutige IPv6, paralleles Update oder API-Fehler. |

Bei einem Teilerfolg bleibt die bestätigte Änderung erhalten. Temporäre und veraltete IPv6-Adressen werden übersprungen. Für einen externen HTTPS-Test aus einem fremden Netz einen tatsächlich konfigurierten Dienstnamen einsetzen.

```bash
curl -4 -I --connect-timeout 10 https://app.example.org
curl -6 -I --connect-timeout 10 https://app.example.org
```
