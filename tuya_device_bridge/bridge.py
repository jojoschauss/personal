#!/usr/bin/env python3
"""Tuya device bridge: keeps one steady local connection per Tuya device (or gateway)
and offers the devices to Home Assistant over MQTT discovery.

Why: the two house door locks share one Tuya gateway that only accepts one local
connection; with one Tuya Local entry per lock they keep knocking each other off.
Here both locks share a single gateway connection. Plugs/breakers get the same
"keep the last state through short drops, queue commands, retry" handling as the
house thermostat bridge.

Device IDs, local keys and addresses are read (read-only) from the existing Tuya
Local config entries in Home Assistant, so nothing secret is typed or stored here.
Entity IDs match the ones Tuya Local used, so automations and dashboards keep working.
"""
import json
import os
import signal
import sys
import threading
import time
import urllib.request
from datetime import datetime, timezone

STORAGE = os.environ.get("HA_STORAGE", "/homeassistant/.storage/core.config_entries")
OPTIONS = os.environ.get("OPTIONS_FILE", "/data/options.json")
KEYCACHE = os.environ.get("KEY_CACHE", "/data/keys.json")
POLL_SECONDS = 10


def log(*a):
    print(datetime.now().strftime("%H:%M:%S"), *a, flush=True)


# --------------------------------------------------------------------------------------
# Profiles: how a device type's data points map to Home Assistant entities.
# Each entity: (component, key, entity_id_suffix, name, extra discovery config)
# State is computed in state_<profile>(), commands in command_<profile>().
# --------------------------------------------------------------------------------------
LANG = {"chinese_simplified": "chinese", "english": "english"}
VOLUME = {"mute": "Mute", "low": "Low", "normal": "Normal", "high": "High"}
ALERTS = ["wrong_finger", "wrong_password", "wrong_card", "wrong_face", "tongue_bad", "too_hot",
          "unclosed_time", "tongue_not_out", "pry", "key_in", "low_battery", "power_off", "shock",
          "defense", "wrong_unlock", "ding_0", "ding_1"]
INITIAL = {"on": "on", "off": "off", "memory": "memory"}
LIGHT = {"relay": "state", "pos": "locator", "none": "off", "on": "on"}


def onoff(v):
    return None if v is None else ("ON" if v else "OFF")


def rev(d):
    return {v: k for k, v in d.items()}


def state_lock(dps):
    g = lambda k: dps.get(str(k))
    if g(47) is not None:          # lock status (true = unlocked)
        locked = not g(47)
    elif g(46) is not None:        # lock operation
        locked = bool(g(46))
    else:
        locked = None
    return {
        "lock": None if locked is None else ("LOCKED" if locked else "UNLOCKED"),
        "battery": g(8),
        "automatic_lock": onoff(g(33)),
        "language": LANG.get(g(28)),
        "volume": VOLUME.get(g(31)),
        "automatic_lock_delay": g(36),
    }


def command_lock(what, val):
    truth = {"ON": True, "OFF": False}
    if what == "lock":
        return {46: True} if val == "LOCK" else ({46: False} if val == "UNLOCK" else None)
    if what == "automatic_lock" and val in truth:
        return {33: truth[val]}
    if what == "language" and val in rev(LANG):
        return {28: rev(LANG)[val]}
    if what == "volume" and val in rev(VOLUME):
        return {31: rev(VOLUME)[val]}
    if what == "automatic_lock_delay":
        return {36: max(1, min(1800, int(float(val))))}
    return None


def entities_lock(dev):
    p, name = dev["key"], dev["name"]
    return [
        ("lock", "lock", f"lock.{p}", None, {"payload_lock": "LOCK", "payload_unlock": "UNLOCK",
                                             "state_locked": "LOCKED", "state_unlocked": "UNLOCKED"}, [46, 47]),
        ("sensor", "battery", f"sensor.{p}_battery", "Battery",
         {"device_class": "battery", "unit_of_measurement": "%", "entity_category": "diagnostic"}, [8]),
        ("event", "alert", f"event.{p}_alert", "Alert", {"event_types": ALERTS}, [21, 26]),
        ("switch", "automatic_lock", f"switch.{p}_automatic_lock", "Automatic lock",
         {"entity_category": "config", "icon": "mdi:lock-reset"}, [33]),
        ("select", "language", f"select.{p}_language", "Language",
         {"entity_category": "config", "options": list(LANG.values())}, [28]),
        ("select", "volume", f"select.{p}_volume", "Volume",
         {"entity_category": "config", "options": list(VOLUME.values())}, [31]),
        ("number", "automatic_lock_delay", f"number.{p}_automatic_lock_delay", "Automatic lock delay",
         {"entity_category": "config", "icon": "mdi:lock-clock", "min": 1, "max": 1800, "step": 1,
          "mode": "box", "unit_of_measurement": "s"}, [36]),
    ]


def state_plug(dps, dev):
    g = lambda k: dps.get(str(k))
    on = g(1)
    cur = g(18)
    if cur is not None and dev.get("current_unit", "mA") == "A":
        cur = round(cur / 1000, 3)
    return {
        "switch": onoff(on),
        "current": cur,
        "power": (0 if on is False else (g(19) / 10 if g(19) is not None else None)),
        "voltage": g(20) / 10 if g(20) is not None else None,
        "temperature": g(47),
        "problem": None if g(26) is None else onoff(g(26) != 0),
        "fault_code": g(26),
        "child_lock": None if g(41) is None else ("LOCKED" if g(41) else "UNLOCKED"),
        "initial_state": INITIAL.get(g(38)),
        "light_mode": LIGHT.get(g(40)),
    }


def command_plug(what, val):
    truth = {"ON": True, "OFF": False}
    if what == "switch" and val in truth:
        return {1: truth[val]}
    if what == "child_lock":
        return {41: True} if val == "LOCK" else ({41: False} if val == "UNLOCK" else None)
    if what == "initial_state" and val in rev(INITIAL):
        return {38: rev(INITIAL)[val]}
    if what == "light_mode" and val in rev(LIGHT):
        return {40: rev(LIGHT)[val]}
    return None


# The existing Tuya Local entity IDs are not uniform, so they are listed per device.
PLUG_IDS = {
    "sewer_pump": {"switch": "switch.sewer_pump_switch", "current": "sensor.sewer_pump_current",
                   "power": "sensor.sewer_pump_power", "voltage": "sensor.sewer_pump_voltage",
                   "temperature": "sensor.sewer_pump_local_temperature",
                   "problem": "binary_sensor.sewer_pump_local_problem",
                   "child_lock": "lock.sewer_pump_local_child_lock",
                   "initial_state": "select.sewer_pump_local_initial_state",
                   "light_mode": "select.sewer_pump_local_light_mode"},
    "well_pump": {"switch": "switch.well_pump", "current": "sensor.well_pump_local_current",
                  "power": "sensor.well_pump_power", "voltage": "sensor.well_pump_voltage",
                  "temperature": "sensor.well_pump_local_temperature",
                  "problem": "binary_sensor.well_pump_local_problem",
                  "child_lock": "lock.well_pump_local_child_lock",
                  "initial_state": "select.well_pump_local_initial_state",
                  "light_mode": "select.well_pump_local_light_mode"},
}


def entities_plug(dev):
    k = dev["key"]
    ids = PLUG_IDS.get(k) or {x: f"{c}.{k}_{x}" for x, c in (
        ("switch", "switch"), ("current", "sensor"), ("power", "sensor"), ("voltage", "sensor"),
        ("temperature", "sensor"), ("problem", "binary_sensor"), ("child_lock", "lock"),
        ("initial_state", "select"), ("light_mode", "select"))}
    return [
        ("switch", "switch", ids["switch"], dev.get("switch_name"), {"device_class": "outlet"}, [1]),
        ("sensor", "current", ids["current"], "Current",
         {"device_class": "current", "unit_of_measurement": dev.get("current_unit", "mA"),
          "state_class": "measurement", "entity_category": "diagnostic"}, [18]),
        ("sensor", "power", ids["power"], "Power",
         {"device_class": "power", "unit_of_measurement": "W", "state_class": "measurement",
          "entity_category": "diagnostic"}, [19]),
        ("sensor", "voltage", ids["voltage"], "Voltage",
         {"device_class": "voltage", "unit_of_measurement": "V", "state_class": "measurement",
          "entity_category": "diagnostic"}, [20]),
        ("sensor", "temperature", ids["temperature"], "Temperature",
         {"device_class": "temperature", "unit_of_measurement": "°C", "state_class": "measurement",
          "entity_category": "diagnostic"}, [47]),
        ("binary_sensor", "problem", ids["problem"], "Problem",
         {"device_class": "problem", "entity_category": "diagnostic", "payload_on": "ON", "payload_off": "OFF"}, [26]),
        ("lock", "child_lock", ids["child_lock"], "Child lock",
         {"entity_category": "config", "payload_lock": "LOCK", "payload_unlock": "UNLOCK",
          "state_locked": "LOCKED", "state_unlocked": "UNLOCKED"}, [41]),
        ("select", "initial_state", ids["initial_state"], "Initial state",
         {"entity_category": "config", "options": list(INITIAL.values())}, [38]),
        ("select", "light_mode", ids["light_mode"], "Light mode",
         {"entity_category": "config", "options": list(LIGHT.values())}, [40]),
    ]


PROFILES = {
    "lock": (entities_lock, lambda dps, dev: state_lock(dps), command_lock),
    "plug": (entities_plug, state_plug, command_plug),
}


# --------------------------------------------------------------------------------------
class Device:
    """One logical device (a lock behind the gateway, or a plug)."""

    def __init__(self, cfg, creds, bridge):
        self.cfg, self.creds, self.bridge = cfg, creds, bridge
        self.uid = "tuya_bridge_" + cfg["key"]
        self.base = f"tuya_bridge/{cfg['key']}"
        self.dps = {}
        self.last_contact = 0.0
        self.connected = False
        self.reconnects = 0
        self.pending = {}
        self.lock = threading.Lock()
        self.announced = set()
        self.last_event = {}
        ent, st, cmd = PROFILES[cfg["profile"]]
        self.entities, self.state_fn, self.command_fn = ent(cfg), st, cmd
        self.offline_after = float(cfg.get("offline_after", 600))

    def device_info(self):
        return {"identifiers": [self.uid], "name": self.cfg["name"], "manufacturer": "Tuya",
                "model": self.creds.get("type", ""), "sw_version": "Tuya bridge 1.2",
                "via_device": None}

    def discovery(self):
        avail = [{"topic": f"{self.base}/availability"}]
        dev = {k: v for k, v in self.device_info().items() if v is not None}
        out = []
        for comp, key, eid, name, extra, need in self.entities:
            if need and not any(str(d) in self.dps for d in need):
                continue
            c = {"name": name, "unique_id": f"{self.uid}_{key}", "default_entity_id": eid,
                 "device": dev, "availability": avail}
            if comp == "event":
                c["state_topic"] = f"{self.base}/event"
                c["value_template"] = "{{ value_json | tojson }}"
            else:
                c["state_topic"] = f"{self.base}/state"
                c["value_template"] = "{{ value_json.%s }}" % key
            if comp in ("switch", "lock", "select", "number"):
                c["command_topic"] = f"{self.base}/set/{key}"
            if comp == "lock":
                c["value_template"] = "{{ value_json.%s }}" % key
            c.update(extra)
            out.append((comp, key, c))
        out.append(("binary_sensor", "link", {
            "name": "Link", "unique_id": f"{self.uid}_link",
            "default_entity_id": f"binary_sensor.{self.cfg['key']}_link", "device": dev,
            "device_class": "connectivity", "entity_category": "diagnostic",
            "state_topic": f"{self.base}/link", "payload_on": "on", "payload_off": "off",
            "json_attributes_topic": f"{self.base}/attributes"}))
        return out

    def publish(self):
        mq = self.bridge.mq
        for comp, key, cfg in self.discovery():
            if key not in self.announced:
                mq.publish(f"homeassistant/{comp}/{self.uid}_{key}/config", json.dumps(cfg), retain=True)
                self.announced.add(key)
        if self.dps:
            mq.publish(f"{self.base}/state", json.dumps(self.state_fn(self.dps, self.cfg)), retain=True)
        fresh = self.last_contact and (time.time() - self.last_contact) < self.offline_after
        mq.publish(f"{self.base}/availability", "online" if fresh else "offline", retain=True)
        mq.publish(f"{self.base}/link", "on" if self.connected else "off", retain=True)
        with self.lock:
            q = len(self.pending)
        mq.publish(f"{self.base}/attributes", json.dumps({
            "last_contact": datetime.fromtimestamp(self.last_contact, timezone.utc).isoformat() if self.last_contact else None,
            "reconnects": self.reconnects, "queued_commands": q,
            "protocol": self.creds.get("protocol_version")}), retain=True)

    def absorb(self, dps):
        if not dps:
            return False
        new = {str(k): v for k, v in dps.items()}
        # lock alerts: fire an event when an alert/doorbell data point is reported
        if self.cfg["profile"] == "lock":
            for dp in ("21", "26"):
                # only when the value changes: polls repeat the last reported alert
                if dp in new and new[dp] in ALERTS and self.dps and self.dps.get(dp) != new[dp]:
                    self.bridge.mq.publish(f"{self.base}/event", json.dumps({"event_type": new[dp]}))
        self.dps.update(new)
        self.last_contact = time.time()
        return True

    def touch(self):
        """The gateway reports this sub-device online, even though it sent no new data."""
        self.last_contact = time.time()

    def command(self, what, val):
        try:
            todo = self.command_fn(what, val)
        except (ValueError, TypeError):
            todo = None
        if not todo:
            log(self.cfg["key"], "ignored command", what, val)
            return
        with self.lock:
            for dp, v in todo.items():
                self.pending[str(dp)] = (v, time.time())
        log(self.cfg["key"], "queued", what, "=", val)
        self.bridge.wake.set()

    def take_pending(self):
        now = time.time()
        with self.lock:
            self.pending = {k: v for k, v in self.pending.items() if now - v[1] < 900}
            return {k: v[0] for k, v in self.pending.items()}

    def done_pending(self, sent):
        with self.lock:
            for k, v in sent.items():
                if k in self.pending and self.pending[k][0] == v:
                    del self.pending[k]


class Link(threading.Thread):
    """One network connection: a plain device, or a gateway serving several sub-devices."""

    def __init__(self, devices, bridge):
        super().__init__(daemon=True)
        self.devices, self.bridge = devices, bridge
        c = devices[0].creds
        self.dev_id, self.host, self.key = c["device_id"], c["host"], c["local_key"]
        self.version = float(c.get("protocol_version") or 3.4)
        self.gateway = bool(c.get("device_cid"))
        self.conn = None
        self.subs = {}

    def open(self):
        import tinytuya
        d = tinytuya.Device(self.dev_id, self.host, self.key, version=self.version, persist=True)
        d.set_socketTimeout(5)
        d.set_socketRetryLimit(1)
        if self.gateway:
            self.subs = {}
            ok = False
            for dv in self.devices:
                sub = tinytuya.Device(dv.creds["device_cid"], cid=dv.creds["device_cid"], parent=d)
                self.subs[dv.cfg["key"]] = sub
                r = sub.status()
                if isinstance(r, dict) and dv.absorb(r.get("dps")):
                    ok = True
            if not ok:
                d.close()
                return False
        else:
            r = d.status()
            if not (isinstance(r, dict) and self.devices[0].absorb(r.get("dps"))):
                d.close()
                return False
        self.conn = d
        return True

    def target(self, dv):
        return self.subs[dv.cfg["key"]] if self.gateway else self.conn

    def cycle(self):
        """Send queued commands, then read status. False = the connection is broken."""
        for dv in self.devices:
            todo = dv.take_pending()
            if todo:
                t = self.target(dv)
                r = t.set_multiple_values(todo) if len(todo) > 1 else t.set_value(*next(iter(todo.items())))
                if isinstance(r, dict) and r.get("Error"):
                    log(dv.cfg["key"], "command not delivered yet:", r.get("Error"))
                    return False
                if isinstance(r, dict):
                    dv.absorb(r.get("dps"))
                dv.done_pending(todo)
                log(dv.cfg["key"], "sent", todo)
        any_ok = False
        for dv in self.devices:
            r = self.target(dv).status()
            if isinstance(r, dict) and dv.absorb(r.get("dps")):
                any_ok = True
            elif self.gateway:
                # a sleepy lock may not answer every poll; the gateway itself is fine
                pass
        return any_ok

    def mark(self, up):
        for dv in self.devices:
            if dv.connected and not up:
                dv.reconnects += 1
            dv.connected = up
            dv.publish()

    def run(self):
        names = ", ".join(d.cfg["name"] for d in self.devices)
        backoff = 3
        while not self.bridge.stop:
            if not self.conn:
                try:
                    up = self.open()
                except Exception as e:  # noqa: BLE001
                    log(names, "connect error:", e)
                    up = False
                if up:
                    log(names, "connected on protocol", self.version)
                    self.mark(True)
                    backoff = 3
                else:
                    if any(d.connected for d in self.devices):
                        log(names, "not answering; keeping last known state and retrying")
                    self.mark(False)
                    time.sleep(backoff)
                    backoff = min(backoff * 2, 30)
                    continue
            try:
                ok = self.cycle()
            except Exception as e:  # noqa: BLE001
                log(names, "error:", e)
                ok = False
            if not ok:
                try:
                    self.conn.close()
                except Exception:  # noqa: BLE001
                    pass
                self.conn = None
                continue
            for d in self.devices:
                d.publish()
            end = time.time() + POLL_SECONDS
            while time.time() < end and not self.bridge.stop:
                if any(d.pending for d in self.devices):
                    break
                self.bridge.wake.wait(0.5)
            self.bridge.wake.clear()


class GatewayLink(Link):
    """A Tuya gateway with sleepy battery sub-devices (the house door locks).

    The locks sleep and often ignore a status poll. Treating that as a broken connection
    made the bridge reconnect to the gateway every minute or two, and a blocking request
    that timed out made tinytuya drop the socket as well. Here:
      - the gateway's own liveness is judged by keep-alive replies, not by the locks;
      - everything is sent without waiting (nowait) and replies are read as they arrive,
        so a sleeping lock never times out a request on the shared socket;
      - lock changes are taken from the updates the gateway pushes, with a gentle
        status request every few minutes as a backstop;
      - the gateway's online list keeps a sleeping lock "available".
    """
    HEARTBEAT_SECONDS = 15
    STATUS_SECONDS = 120
    ONLINE_QUERY_SECONDS = 60
    SILENT_LIMIT = 60          # no reply from the gateway for this long = reconnect

    def open(self):
        import tinytuya
        d = tinytuya.Device(self.dev_id, self.host, self.key, version=self.version, persist=True)
        d.set_socketTimeout(2)
        d.set_socketRetryLimit(1)
        self.subs, self.by_obj, self.by_cid = {}, {}, {}
        for dv in self.devices:
            cid = dv.creds["device_cid"]
            sub = tinytuya.Device(cid, cid=cid, parent=d)
            self.subs[dv.cfg["key"]] = sub
            self.by_obj[id(sub)] = dv
            self.by_cid[cid] = dv
        r = d.heartbeat(nowait=False)
        if isinstance(r, dict) and r.get("Err"):
            d.close()
            return False
        self.conn = d
        self.seen = time.time()
        now = time.time()
        self.next_hb, self.next_status, self.next_online = now + self.HEARTBEAT_SECONDS, now, now
        return True

    def route(self, r):
        """Hand one message from the gateway to the right lock."""
        if not isinstance(r, dict):
            return
        data = r.get("data") if isinstance(r.get("data"), dict) else {}
        online = data.get("online")
        if isinstance(online, list):
            for cid in online:
                if cid in self.by_cid:
                    self.by_cid[cid].touch()
        dv = None
        if r.get("device") is not None:
            dv = self.by_obj.get(id(r["device"]))
        if dv is None:
            dv = self.by_cid.get(r.get("cid") or data.get("cid"))
        if dv is not None and r.get("dps"):
            before = dv.state_fn(dv.dps, dv.cfg).get("lock") if dv.dps else None
            dv.absorb(r["dps"])
            after = dv.state_fn(dv.dps, dv.cfg).get("lock")
            if after != before:
                log(dv.cfg["key"], "reports", after)
            dv.publish()

    def drain(self, until):
        """Read whatever the gateway sends until `until`, or until a command is queued."""
        while time.time() < until and not self.bridge.stop:
            if any(d.pending for d in self.devices):
                return True
            r = self.conn.receive()
            if self.conn.raw_recv:
                self.seen = time.time()
            if isinstance(r, dict) and r.get("Err"):
                return False
            self.route(r)
        return True

    def send(self, what, fn):
        r = fn()
        if isinstance(r, dict) and r.get("Err"):
            log(", ".join(d.cfg["name"] for d in self.devices), what, "not sent:", r.get("Error"))
            return False
        return True

    def run(self):
        names = ", ".join(d.cfg["name"] for d in self.devices)
        backoff = 3
        while not self.bridge.stop:
            if not self.conn:
                try:
                    up = self.open()
                except Exception as e:  # noqa: BLE001
                    log(names, "connect error:", e)
                    up = False
                if not up:
                    if any(d.connected for d in self.devices):
                        log(names, "gateway not answering; keeping last known state and retrying")
                    self.mark(False)
                    time.sleep(backoff)
                    backoff = min(backoff * 2, 60)
                    continue
                log(names, "gateway connected on protocol", self.version)
                self.mark(True)
                backoff = 3
            ok = True
            try:
                now = time.time()
                for dv in self.devices:
                    todo = dv.take_pending()
                    if todo:
                        t = self.target(dv)
                        if len(todo) > 1:
                            ok = self.send("command", lambda: t.set_multiple_values(todo, nowait=True))
                        else:
                            k, v = next(iter(todo.items()))
                            ok = self.send("command", lambda: t.set_value(k, v, nowait=True))
                        if not ok:
                            break
                        dv.done_pending(todo)
                        log(dv.cfg["key"], "sent", todo)
                if ok and now >= self.next_hb:
                    ok = self.send("keep-alive", lambda: self.conn.heartbeat(nowait=True))
                    self.next_hb = now + self.HEARTBEAT_SECONDS
                if ok and now >= self.next_online:
                    ok = self.send("online query", lambda: self.conn.subdev_query(nowait=True))
                    self.next_online = now + self.ONLINE_QUERY_SECONDS
                if ok and now >= self.next_status:
                    for dv in self.devices:
                        sub = self.target(dv)
                        if not self.send("status request", lambda: sub.status(nowait=True)):
                            ok = False
                            break
                    self.next_status = now + self.STATUS_SECONDS
                if ok:
                    ok = self.drain(min(self.next_hb, self.next_online, self.next_status))
                if ok and time.time() - self.seen > self.SILENT_LIMIT:
                    log(names, "gateway silent for", self.SILENT_LIMIT, "s; reconnecting")
                    ok = False
            except Exception as e:  # noqa: BLE001
                log(names, "error:", e)
                ok = False
            if not ok:
                try:
                    self.conn.close()
                except Exception:  # noqa: BLE001
                    pass
                self.conn = None
                self.mark(False)
                time.sleep(2)
                continue
            for d in self.devices:
                d.publish()


class Bridge:
    def __init__(self, devices_cfg, mqtt_cfg, storage):
        import paho.mqtt.client as mqtt
        self.stop = False
        self.wake = threading.Event()
        self.devices = {}
        for dc in devices_cfg:
            cr = storage.get(dc["entry_id"])
            if not cr:
                log("no saved keys for", dc["entry_id"], "for", dc["name"], "- skipped")
                continue
            self.devices[dc["key"]] = Device(dc, cr, self)
        groups = {}
        for d in self.devices.values():
            gk = (d.creds["host"], d.creds["device_id"]) if d.creds.get("device_cid") else (d.cfg["key"],)
            groups.setdefault(gk, []).append(d)
        self.links = [(GatewayLink if g[0].creds.get("device_cid") else Link)(g, self) for g in groups.values()]
        self.mq = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="tuya-device-bridge")
        if mqtt_cfg.get("username"):
            self.mq.username_pw_set(mqtt_cfg["username"], mqtt_cfg.get("password"))
        self.mq.on_connect = self.on_connect
        self.mq.on_message = self.on_message
        self.mq.reconnect_delay_set(1, 30)
        self.mqtt_cfg = mqtt_cfg

    def on_connect(self, client, userdata, flags, reason_code, properties=None):
        log("MQTT connected:", reason_code)
        client.subscribe("tuya_bridge/+/set/#")
        for d in self.devices.values():
            d.announced = set()
            d.publish()

    def on_message(self, client, userdata, msg):
        parts = msg.topic.split("/")  # tuya_bridge/<key>/set/<what>
        if len(parts) == 4 and parts[1] in self.devices:
            self.devices[parts[1]].command(parts[3], msg.payload.decode(errors="replace").strip())

    def run(self):
        self.mq.connect_async(self.mqtt_cfg["host"], int(self.mqtt_cfg.get("port", 1883)), keepalive=60)
        self.mq.loop_start()
        for ln in self.links:
            ln.start()
        while not self.stop:
            time.sleep(1)
        for d in self.devices.values():
            self.mq.publish(f"{d.base}/availability", "offline", retain=True)
        time.sleep(0.5)
        self.mq.loop_stop()


def read_storage(path, cache_path=KEYCACHE):
    """Keys from Tuya Local entries, kept in a private cache in /data so the bridge keeps
    working after those entries are deleted. A live entry always wins over the cache."""
    out = {}
    try:
        with open(cache_path) as f:
            out.update(json.load(f))
    except (OSError, ValueError):
        pass
    try:
        out.update(_read_entries(path))
    except (OSError, ValueError, KeyError) as e:
        log("could not read Tuya Local entries:", e, "- using saved keys")
    try:
        tmp = cache_path + ".tmp"
        with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
            json.dump(out, f)
        os.replace(tmp, cache_path)
    except OSError as e:
        log("could not save keys:", e)
    return out


def _read_entries(path):
    with open(path) as f:
        entries = json.load(f)["data"]["entries"]
    out = {}
    for e in entries:
        if e.get("domain") == "tuya_local":
            d = dict(e.get("data") or {})
            d.update({k: v for k, v in (e.get("options") or {}).items() if k in ("host", "local_key", "protocol_version")})
            if d.get("device_id") and d.get("local_key") and d.get("host"):
                out[e["entry_id"]] = d
    return out


def mqtt_from_supervisor():
    tok = os.environ.get("SUPERVISOR_TOKEN")
    if not tok:
        return None
    req = urllib.request.Request("http://supervisor/services/mqtt", headers={"Authorization": f"Bearer {tok}"})
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.load(r).get("data")


def main():
    with open(OPTIONS) as f:
        opts = json.load(f)
    storage = read_storage(STORAGE)
    mq = mqtt_from_supervisor() or {"host": opts.get("mqtt_host", "core-mosquitto"), "port": 1883,
                                   "username": opts.get("mqtt_user"), "password": opts.get("mqtt_password")}
    b = Bridge(opts["devices"], mq, storage)
    log("devices:", ", ".join(f"{d.cfg['name']} ({d.cfg['profile']})" for d in b.devices.values()))
    signal.signal(signal.SIGTERM, lambda *_: setattr(b, "stop", True))
    signal.signal(signal.SIGINT, lambda *_: setattr(b, "stop", True))
    b.run()


if __name__ == "__main__":
    sys.exit(main())
