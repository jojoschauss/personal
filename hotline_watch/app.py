#!/usr/bin/env python3
"""Highway Hotline Watch as a Home Assistant app.

Runs the same checks as the standalone hotline_watch.py on a schedule and offers
the result to Home Assistant over MQTT discovery:

  sensor.highway_problems_near_home   number of bad segments near home
                                      (attributes: bad, near, checked, report_rows)
  binary_sensor.highway_problem_near_home  on while any nearby segment is bad
  sensor.highway_watch_status         ok / page_changed / error: ...

The Hotline map picture is saved to /media/hotline/hotline_map.png and every
row read (with coordinates when the page provides them) to
/media/hotline/rows.json, for notifications and our own maps.
"""

import json
import os
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

import hotline_watch as hw

OPTIONS = Path(os.environ.get("OPTIONS_FILE", "/data/options.json"))
OUT = Path("/media/hotline")
BASE = "hotline_watch"
DEVICE = {"identifiers": ["hotline_watch"], "name": "Highway Hotline Watch",
          "manufacturer": "Schauss House", "model": "hotline_watch app"}


def mqtt_settings():
    tok = os.environ.get("SUPERVISOR_TOKEN")
    req = urllib.request.Request("http://supervisor/services/mqtt", headers={"Authorization": f"Bearer {tok}"})
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.load(r)["data"]


def connect():
    import paho.mqtt.client as mqtt
    m = mqtt_settings()
    c = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="hotline-watch")
    if m.get("username"):
        c.username_pw_set(m["username"], m.get("password"))
    c.will_set(f"{BASE}/availability", "offline", retain=True)
    c.connect(m["host"], int(m.get("port", 1883)), keepalive=60)
    c.loop_start()
    avail = [{"topic": f"{BASE}/availability"}]
    entities = [
        ("sensor", "problems", {"name": "Highway problems near home", "default_entity_id": "sensor.highway_problems_near_home",
                                "state_topic": f"{BASE}/state", "value_template": "{{ value_json.bad_count }}",
                                "json_attributes_topic": f"{BASE}/attributes", "icon": "mdi:road-variant",
                                "state_class": "measurement"}),
        ("binary_sensor", "problem", {"name": "Highway problem near home",
                                      "default_entity_id": "binary_sensor.highway_problem_near_home",
                                      "state_topic": f"{BASE}/state", "value_template": "{{ 'ON' if value_json.bad_count > 0 else 'OFF' }}",
                                      "device_class": "safety", "json_attributes_topic": f"{BASE}/attributes"}),
        ("sensor", "status", {"name": "Highway watch status", "default_entity_id": "sensor.highway_watch_status",
                              "state_topic": f"{BASE}/state", "value_template": "{{ value_json.status }}",
                              "entity_category": "diagnostic", "icon": "mdi:heart-pulse"}),
    ]
    for comp, key, cfg in entities:
        cfg.update({"unique_id": f"{BASE}_{key}", "availability": avail, "device": DEVICE})
        c.publish(f"homeassistant/{comp}/{BASE}_{key}/config", json.dumps(cfg), retain=True)
    c.publish(f"{BASE}/availability", "online", retain=True)
    return c


def apply_options(o):
    hw.TOWNS = o.get("towns") or hw.TOWNS
    hw.HIGHWAYS = [str(h) for h in (o.get("highways") or [])]
    hw.BAD_CONDITIONS = [b.lower() for b in (o.get("bad_conditions") or hw.BAD_CONDITIONS)]
    hw.BAD_VISIBILITY = [b.lower() for b in (o.get("bad_visibility") or hw.BAD_VISIBILITY)]
    hw.NTFY_TOPIC = o.get("ntfy_topic") or ""
    hw.STATE_FILE = Path("/data/hotline_state.json")
    hw.SCREENSHOT = OUT / "hotline_map.png"


SEVERITY = ["closed", "impassable", "travel not recommended", "zero", "poor"]


def rank(row):
    """Worst first, then the segment nearest home (the order of the towns list)."""
    text = f"{row.get('condition', '')} {row.get('secondary', '')} {row.get('visibility', '')}".lower()
    sev = next((i for i, w in enumerate(SEVERITY) if w in text), len(SEVERITY))
    loc = (row.get("location") or "").lower()
    town = next((i for i, t in enumerate(hw.TOWNS) if t.lower() in loc), len(hw.TOWNS))
    return (sev, town)


def run_once(client):
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    try:
        rows = hw.fetch_conditions(screenshot=True)
    except Exception as e:  # noqa: BLE001
        hw.log("check failed:", e)
        client.publish(f"{BASE}/state", json.dumps({"bad_count": 0, "status": f"error: {str(e)[:120]}"}), retain=True)
        return
    try:
        (OUT / "rows.json").write_text(json.dumps({"checked": now, "rows": rows}))
    except OSError as e:
        hw.log("could not save rows:", e)
    if not rows:
        hw.log("No road conditions found - the page may have changed.")
        client.publish(f"{BASE}/state", json.dumps({"bad_count": 0, "status": "page_changed"}), retain=True)
        return
    near = sorted((r for r in rows if hw.near_home(r)), key=rank)
    bad = [r for r in near if hw.is_bad(r)]
    hw.log(f"{len(rows)} segments, {len(near)} near home, {len(bad)} bad")
    # attributes must stay small: descriptions only, capped
    attrs = {"bad": [hw.describe(r) for r in bad][:40],
             "near": [hw.describe(r) for r in near][:40],
             "checked": now, "report_rows": len(rows),
             "has_coordinates": any(r.get("lat") or r.get("geometry") for r in rows),
             "map_picture": "/media/local/hotline/hotline_map.png"}
    client.publish(f"{BASE}/attributes", json.dumps(attrs), retain=True)
    client.publish(f"{BASE}/state", json.dumps({"bad_count": len(bad), "status": "ok"}), retain=True)
    if hw.NTFY_TOPIC:  # optional phone push without Home Assistant notifications
        before = {}
        try:
            before = json.loads(hw.STATE_FILE.read_text())
        except (OSError, ValueError):
            pass
        now_bad = {hw.key(r): hw.describe(r) for r in bad}
        new = [d for k, d in now_bad.items() if before.get(k) != d]
        hw.STATE_FILE.write_text(json.dumps(now_bad))
        if new:
            hw.notify("Road conditions near home", "\n".join(new))


def main():
    o = json.loads(OPTIONS.read_text())
    apply_options(o)
    OUT.mkdir(parents=True, exist_ok=True)
    every = max(int(o.get("every_minutes") or 20), 15)
    client = connect()
    hw.log(f"watching {len(hw.TOWNS)} towns, every {every} min")
    while True:
        run_once(client)
        time.sleep(every * 60)


if __name__ == "__main__":
    main()
