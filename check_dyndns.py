import io
import json
import logging
import os
from datetime import datetime
from unittest.mock import patch, Mock

os.environ.update(HETZNER_API_TOKEN="test-secret", DYNDNS_TOKEN="demo")
os.environ.update(HETZNER_ZONE_ID="123", HETZNER_RECORD_NAME="test", DYNDNS_COMMENT="Test")
import dyndns_server as d
assert d.BASE.endswith("/zones/123/rrsets/test")

log = io.StringIO()
d.app.logger.handlers = [logging.StreamHandler(log)]
d.app.logger.setLevel(logging.INFO)
client = d.app.test_client()
url = "/update?ipv4=8.8.8.8&prefix=2a01:1234::/64"
auth = ("fritz", "demo")
assert client.get("/health").status_code == 200 and not log.getvalue()
assert client.get(url + "&token=wrong-secret").status_code == 401
assert client.get("/update?ipv4=192.168.1.1", auth=auth).status_code == 400
assert client.get("/update?prefix=::/0", auth=auth).status_code == 400

data = [{}, {"addr_info": [{"local": "2a01:1234::5", "temporary": True},
                            {"local": "2a01:1235::2"}, {"local": "2a01:1234::9"},
                            {"local": "fd00::9"}, {}]}]
records = {"A": {"value": "1.1.1.1"}, "AAAA": {"value": "2a01:1235::2"}}

def get(path, **kwargs):
    record = records[path.split("/")[-1]]
    return Mock(json=lambda: {"rrset": {"records": [record]}})

def post(path, json, **kwargs):
    record, = json["records"]
    prefix = "Test at "
    assert record["comment"].startswith(prefix)
    assert datetime.fromisoformat(record["comment"][len(prefix):]).tzinfo
    records[path.split("/")[-3]] = record
    return Mock(json=lambda: {"action": {"status": "running"}})

with patch.object(d.subprocess, "check_output", return_value=json.dumps(data)), patch.object(d.requests, "Session") as factory, patch.object(d.time, "sleep"):
    session = factory.return_value.__enter__.return_value
    session.get.side_effect = get
    session.post.side_effect = post
    assert client.get(url, auth=auth).data == b"good 8.8.8.8\n"
    assert records["AAAA"]["value"] == "2a01:1234::9"
    records["AAAA"]["comment"] = "DynDNS"
    assert client.get(url + "&token=demo").data == b"nochg 8.8.8.8\n"
    assert session.post.call_count == 3
    assert client.get(url, auth=auth).data == b"nochg 8.8.8.8\n"
    assert client.get(url.replace("1234", "1236"), auth=auth).status_code == 503
    assert session.post.call_count == 3
for item in ("Authentifizierung erfolgreich", "IPv6-Präfix", "LXC-IPv6", "AAAA unverändert", "nochg 8.8.8.8 | HTTP 200", "911 | HTTP 503"):
    assert item in log.getvalue()
assert not any(secret in log.getvalue() for secret in ("demo", "test-secret", "wrong-secret"))
print("OK")
