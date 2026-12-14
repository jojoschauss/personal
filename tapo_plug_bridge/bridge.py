#!/usr/bin/env python3
"""Tapo plug bridge: tolerant local control of Tapo plugs with poor Wi-Fi.

Why: two Tapo plugs (Christmas lights, Sun Room speaker plug) keep dropping off
Wi-Fi for minutes at a time. The tplink_tpap integration starts every attempt with
a UDP discovery broadcast that a plug on a weak link misses, so the entries never
load and the plugs show "unavailable".

This bridge:
  - connects straight to each plug's known address with the saved TPAP login
    (no broadcast), and keeps the session while the plug stays reachable;
  - keeps the last known on/off state through drops instead of going unavailable;
  - remembers what Home Assistant asked for and keeps trying until the plug
    confirms it (e.g. lights asked on at dusk while the plug was offline come on
    as soon as it reappears); a request expires after a while;
  - backs off for a long time after a rejected login, because repeated rejected
    TPAP logins lock the plug out.

The login (host, device config, credentials hash) is read read-only from the
existing tplink_tpap config entries and kept in /data, so those entries can be
deleted afterwards. Nothing secret is typed or logged.
"""
import asyncio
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
REJOINS = os.environ.get("REJOINS_FILE", "/data/rejoins.json")
ACCOUNT_KEY = "__account__"   # newest TP-Link account login, shared by all plugs

POLL_SECONDS = 20          # read the plug this often while reachable
RETRY_SECONDS = 5          # try this often while a request is waiting and the plug is away
IDLE_RETRY_SECONDS = 20    # try this often while the plug is away and nothing is waiting
AUTH_BACKOFF = 900         # after a rejected login, wait this long (lockout protection)
CONNECT_TIMEOUT = 4
MAX_TRIES = 2              # rejoins in a row without improvement before a level is accepted
IMPROVED_BY = 3            # dB better than before counts as an improvement
WORSE_BY = 6               # dB worse than the accepted level starts rejoins again


def log(*a):
    print(datetime.now().strftime("%H:%M:%S"), *a, flush=True)


class Plug:
    def __init__(self, cfg, saved, bridge):
        self.cfg, self.saved, self.bridge = cfg, saved, bridge
        self.key = cfg["key"]
        self.uid = "tapo_bridge_" + self.key
        self.base = f"tapo_bridge/{self.key}"
        self.offline_after = float(cfg.get("offline_after", 1800))
        self.request_ttl = float(cfg.get("request_ttl", 1800))
        self.state = None            # True / False / None
        self.power = None
        self.rssi = None
        self.last_contact = 0.0
        self.connected = False
        self.reconnects = 0
        self.desired = None          # (bool, time asked)
        self.dev = None
        self.lock = threading.Lock()
        self.announced = False
        self.wake = asyncio.Event()
        self.auth_block_until = 0.0
        self.after_rejoin = None
        self.reconnects_at_rejoin = 0
        self.last_fail_log = 0.0

    # ---------------------------------------------------------------- MQTT side
    def device_info(self):
        return {"identifiers": [self.uid], "name": self.cfg["name"], "manufacturer": "TP-Link",
                "model": self.saved.get("model") or "Tapo plug", "sw_version": "Tapo bridge 1.3"}

    def publish(self):
        mq = self.bridge.mq
        dev = self.device_info()
        avail = [{"topic": f"{self.base}/availability"}]
        if not self.announced:
            sw = {"name": None, "unique_id": f"{self.uid}_switch",
                  "default_entity_id": self.cfg.get("entity_id", f"switch.{self.key}"),
                  "device": dev, "availability": avail,
                  "state_topic": f"{self.base}/state", "value_template": "{{ value_json.state }}",
                  "command_topic": f"{self.base}/set", "payload_on": "ON", "payload_off": "OFF",
                  "json_attributes_topic": f"{self.base}/attributes"}
            if self.cfg.get("icon"):
                sw["icon"] = self.cfg["icon"]
            mq.publish(f"homeassistant/switch/{self.uid}_switch/config", json.dumps(sw), retain=True)
            mq.publish(f"homeassistant/binary_sensor/{self.uid}_link/config", json.dumps({
                "name": "Link", "unique_id": f"{self.uid}_link",
                "default_entity_id": f"binary_sensor.{self.key}_link", "device": dev,
                "device_class": "connectivity", "entity_category": "diagnostic",
                "state_topic": f"{self.base}/link", "payload_on": "on", "payload_off": "off",
                "json_attributes_topic": f"{self.base}/attributes"}), retain=True)
            mq.publish(f"homeassistant/sensor/{self.uid}_signal/config", json.dumps({
                "name": "Wi-Fi signal", "unique_id": f"{self.uid}_signal",
                "default_entity_id": f"sensor.{self.key}_wifi_signal", "device": dev,
                "device_class": "signal_strength", "unit_of_measurement": "dBm",
                "entity_category": "diagnostic", "state_class": "measurement",
                "state_topic": f"{self.base}/state", "value_template": "{{ value_json.rssi }}",
                "availability": avail}), retain=True)
            self.announced = True
        if self.state is not None:
            mq.publish(f"{self.base}/state", json.dumps(
                {"state": "ON" if self.state else "OFF", "rssi": self.rssi}), retain=True)
        fresh = self.last_contact and (time.time() - self.last_contact) < self.offline_after
        mq.publish(f"{self.base}/availability", "online" if fresh else "offline", retain=True)
        mq.publish(f"{self.base}/link", "on" if self.connected else "off", retain=True)
        with self.lock:
            want = self.desired
        mq.publish(f"{self.base}/attributes", json.dumps({
            "last_contact": datetime.fromtimestamp(self.last_contact, timezone.utc).isoformat()
            if self.last_contact else None,
            "reconnects": self.reconnects,
            "waiting_to_apply": None if not want else ("on" if want[0] else "off"),
            "host": self.saved.get("host")}), retain=True)

    def command(self, payload):
        if payload not in ("ON", "OFF"):
            log(self.key, "ignored command", payload)
            return
        with self.lock:
            self.desired = (payload == "ON", time.time())
        log(self.key, "asked", payload)
        # show the request at once; the real state follows when the plug confirms
        self.bridge.loop.call_soon_threadsafe(self.wake.set)

    # ---------------------------------------------------------------- plug side
    def build_config(self):
        from kasa import Credentials, DeviceConfig
        from kasa.deviceconfig import DeviceConnectionParameters
        dc = self.saved.get("device_config")
        if isinstance(dc, dict):
            cfg = DeviceConfig.from_dict(dc)
            cfg.host = self.saved.get("host") or cfg.host
        else:
            # Only host + account saved: connect as a TPAP Tapo plug and let the
            # transport read the plug's login settings over HTTP (no broadcast).
            cfg = DeviceConfig(
                host=self.saved["host"],
                connection_type=DeviceConnectionParameters.from_values(
                    "SMART.TAPOPLUG", "TPAP", login_version=2, https=False, http_port=80))
        cfg.timeout = CONNECT_TIMEOUT
        if self.saved.get("credentials_hash") and not cfg.credentials_hash:
            cfg.credentials_hash = self.saved["credentials_hash"]
        if self.saved.get("username") and self.saved.get("password"):
            cfg.credentials = Credentials(self.saved["username"], self.saved["password"])
        acct = self.bridge.account
        if acct.get("username") and acct.get("password"):
            # Same TP-Link account for every plug: use the newest login entered in a
            # tplink_tpap entry, so a password change only has to be typed once.
            # A stale saved hash would win over it, so drop that.
            cfg.credentials = Credentials(acct["username"], acct["password"])
            cfg.credentials_hash = None
        return cfg

    async def drop(self):
        if self.dev is not None:
            try:
                await self.dev.disconnect()
            except Exception:  # noqa: BLE001
                pass
        self.dev = None
        if self.connected:
            self.connected = False
            self.reconnects += 1

    async def attempt(self):
        """One contact with the plug: connect if needed, read, apply a waiting request."""
        from kasa import Device
        from kasa.exceptions import AuthenticationError
        try:
            if self.dev is None:
                self.dev = await asyncio.wait_for(Device.connect(config=self.build_config()),
                                                  CONNECT_TIMEOUT * 3)
                if not self.connected:
                    log(self.key, "reached plug")
                self.connected = True
            else:
                await asyncio.wait_for(self.dev.update(), CONNECT_TIMEOUT * 2)
            with self.lock:
                want = self.desired
            if want and time.time() - want[1] > self.request_ttl:
                log(self.key, "request", "on" if want[0] else "off", "expired before the plug came back")
                with self.lock:
                    if self.desired == want:
                        self.desired = None
                want = None
            if want and self.dev.is_on != want[0]:
                await asyncio.wait_for(self.dev.turn_on() if want[0] else self.dev.turn_off(),
                                       CONNECT_TIMEOUT * 2)
                await asyncio.wait_for(self.dev.update(), CONNECT_TIMEOUT * 2)
                log(self.key, "applied", "on" if want[0] else "off",
                    "after", int(time.time() - want[1]), "s")
            if want and self.dev.is_on == want[0]:
                with self.lock:
                    if self.desired == want:
                        self.desired = None
            self.state = bool(self.dev.is_on)
            try:
                self.rssi = self.dev.rssi
            except Exception:  # noqa: BLE001
                self.rssi = None
            self.last_contact = time.time()
            if self.after_rejoin is not None:
                self.judge_rejoin(self.after_rejoin, self.rssi)
                self.after_rejoin = None
            await self.maybe_rejoin()
            return True
        except AuthenticationError as e:
            log(self.key, "login rejected; waiting", AUTH_BACKOFF // 60, "min before trying again:", e)
            self.auth_block_until = time.time() + AUTH_BACKOFF
            await self.drop()
            return False
        except Exception as e:  # noqa: BLE001
            if self.connected:
                log(self.key, "plug went away; keeping last state and retrying:", type(e).__name__)
            elif time.time() - self.last_fail_log > 300:
                # not reached yet: say why, at most every 5 minutes
                log(self.key, "not reachable yet:", type(e).__name__, str(e)[:160])
                self.last_fail_log = time.time()
            await self.drop()
            return False

    def judge_rejoin(self, before, after):
        """Count a rejoin as a failure unless it improved the signal by IMPROVED_BY dB.
        After MAX_TRIES failures in a row, accept the current level."""
        rec = self.bridge.rejoins.get(self.key)
        rec = rec if isinstance(rec, dict) else {}
        if before is not None and after is not None and after >= before + IMPROVED_BY:
            log(self.key, "back after rejoin: signal improved", before, "->", after, "dBm")
            rec["tries"] = 0
        else:
            rec["tries"] = rec.get("tries", 0) + 1
            log(self.key, "back after rejoin: signal", before, "->", after, "dBm, no real improvement",
                f"({rec['tries']} of {MAX_TRIES})")
            if rec["tries"] >= MAX_TRIES:
                rec["accepted"] = after if after is not None else before
                rec["tries"] = 0
                log(self.key, "accepting", rec["accepted"], "dBm as this plug's normal signal;",
                    "no more rejoins unless it gets", WORSE_BY, "dB worse")
        self.bridge.rejoins[self.key] = rec
        self.bridge.save_rejoins()

    async def maybe_rejoin(self):
        """Twice a day, at quiet hours, soft-reboot a weak or dropping plug so it rejoins
        Wi-Fi and gets a chance to pick a stronger extender. The plug keeps its on/off
        setting through the reboot."""
        hours = self.cfg.get("rejoin_hours", [3, 15])
        if not hours:
            return
        now = datetime.now()
        slot = now.strftime("%Y-%m-%d ") + str(now.hour)
        rec = self.bridge.rejoins.get(self.key)
        if not isinstance(rec, dict):
            rec = {}
        if now.hour not in hours or rec.get("slot") == slot:
            return
        with self.lock:
            if self.desired is not None:
                return
        threshold = int(self.cfg.get("rejoin_below_rssi", -65))
        dropping = self.reconnects > self.reconnects_at_rejoin
        rec["slot"] = slot
        accepted = rec.get("accepted")
        if accepted is not None and self.rssi is not None and self.rssi <= accepted - WORSE_BY:
            log(self.key, "signal", self.rssi, "dBm is clearly worse than the accepted", accepted,
                "dBm; trying rejoins again")
            accepted = rec["accepted"] = None
            rec["tries"] = 0
        # A good signal is never rebooted, drops or not. Drops only count when the
        # plug gives no signal reading at all. Once two rejoins in a row brought no
        # real improvement, that level is accepted and the plug is left alone.
        needed = (self.rssi <= threshold) if self.rssi is not None else dropping
        if needed and accepted is not None:
            log(self.key, "rejoin skipped: signal", self.rssi, "dBm, accepted level", accepted,
                "dBm after", MAX_TRIES, "rejoins did not improve it")
            needed = False
        self.bridge.rejoins[self.key] = rec
        self.bridge.save_rejoins()
        if not needed:
            if accepted is None:
                log(self.key, "rejoin skipped: signal", self.rssi, "dBm is fine (threshold", threshold, "dBm)")
            return
        log(self.key, "rejoining Wi-Fi (soft reboot", rec.get("tries", 0) + 1, "of", MAX_TRIES,
            "): signal", self.rssi, "dBm,", self.reconnects - self.reconnects_at_rejoin,
            "drops since the last rejoin")
        self.after_rejoin = self.rssi
        self.reconnects_at_rejoin = self.reconnects
        try:
            await asyncio.wait_for(self.dev.reboot(), CONNECT_TIMEOUT * 2)
        except Exception as e:  # noqa: BLE001
            log(self.key, "reboot request not confirmed:", type(e).__name__)
        await self.drop()
        self.reconnects_at_rejoin = self.reconnects

    async def run(self):
        while not self.bridge.stop:
            if time.time() < self.auth_block_until:
                await asyncio.sleep(5)
                continue
            ok = await self.attempt()
            self.publish()
            with self.lock:
                waiting = self.desired is not None
            delay = POLL_SECONDS if ok and not waiting else (RETRY_SECONDS if waiting else IDLE_RETRY_SECONDS)
            self.wake.clear()
            try:
                await asyncio.wait_for(self.wake.wait(), delay)
            except asyncio.TimeoutError:
                pass
        await self.drop()


class Bridge:
    def __init__(self, plugs_cfg, mqtt_cfg, storage):
        import paho.mqtt.client as mqtt
        self.stop = False
        self.loop = None
        self.plugs = {}
        self.account = storage.get(ACCOUNT_KEY) or {}
        try:
            with open(REJOINS) as f:
                self.rejoins = json.load(f)
        except (OSError, ValueError):
            self.rejoins = {}
        for pc in plugs_cfg:
            saved = storage.get(pc["entry_id"])
            if not saved:
                log("no saved login for", pc["entry_id"], "for", pc["name"], "- skipped")
                continue
            self.plugs[pc["key"]] = Plug(pc, saved, self)
        self.mq = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="tapo-plug-bridge")
        if mqtt_cfg.get("username"):
            self.mq.username_pw_set(mqtt_cfg["username"], mqtt_cfg.get("password"))
        self.mq.on_connect = self.on_connect
        self.mq.on_message = self.on_message
        self.mq.reconnect_delay_set(1, 30)
        self.mqtt_cfg = mqtt_cfg

    def save_rejoins(self):
        try:
            with open(REJOINS, "w") as f:
                json.dump(self.rejoins, f)
        except OSError:
            pass

    def on_connect(self, client, userdata, flags, reason_code, properties=None):
        log("MQTT connected:", reason_code)
        client.subscribe("tapo_bridge/+/set")
        for p in self.plugs.values():
            p.announced = False
            p.publish()

    def on_message(self, client, userdata, msg):
        parts = msg.topic.split("/")
        if len(parts) == 3 and parts[1] in self.plugs:
            self.plugs[parts[1]].command(msg.payload.decode(errors="replace").strip().upper())

    async def main(self):
        self.loop = asyncio.get_running_loop()
        self.mq.connect_async(self.mqtt_cfg["host"], int(self.mqtt_cfg.get("port", 1883)), keepalive=60)
        self.mq.loop_start()
        await asyncio.gather(*(p.run() for p in self.plugs.values()))
        for p in self.plugs.values():
            self.mq.publish(f"{p.base}/availability", "offline", retain=True)
        await asyncio.sleep(0.5)
        self.mq.loop_stop()


def read_storage(path, cache_path=KEYCACHE):
    """Logins from tplink_tpap entries, kept privately in /data so the bridge keeps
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
        log("could not read tplink_tpap entries:", e, "- using saved logins")
    try:
        tmp = cache_path + ".tmp"
        with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
            json.dump(out, f)
        os.replace(tmp, cache_path)
    except OSError as e:
        log("could not save logins:", e)
    return out


def _read_entries(path):
    with open(path) as f:
        entries = json.load(f)["data"]["entries"]
    out = {}
    newest = None
    for e in entries:
        if e.get("domain") != "tplink_tpap":
            continue
        d0 = e.get("data") or {}
        if d0.get("username") and d0.get("password") and not e.get("disabled_by"):
            stamp = e.get("modified_at") or e.get("created_at") or ""
            if newest is None or str(stamp) > str(newest[0]):
                newest = (stamp, {"username": d0["username"], "password": d0["password"],
                                  "from_entry": e["entry_id"]})
        d = dict(e.get("data") or {})
        # field names only, never values, to help if the entry layout ever differs
        log("found tplink_tpap entry", e["entry_id"], "fields:", sorted(d.keys()))
        dc = d.get("device_config")
        if isinstance(dc, str):
            try:
                dc = json.loads(dc)
            except ValueError:
                dc = None
        out[e["entry_id"]] = {
            "host": d.get("host") or (dc or {}).get("host"),
            "device_config": dc,
            "credentials_hash": d.get("credentials_hash") or (dc or {}).get("credentials_hash"),
            "username": d.get("username"),
            "password": d.get("password"),
            "model": d.get("model"),
        }
    if newest:
        log("account login taken from the newest tplink_tpap entry", newest[1]["from_entry"])
        out[ACCOUNT_KEY] = newest[1]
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
    mq = mqtt_from_supervisor() or {"host": "core-mosquitto", "port": 1883}
    b = Bridge(opts.get("plugs", []), mq, storage)
    log("plugs:", ", ".join(p.cfg["name"] for p in b.plugs.values()) or "none")
    signal.signal(signal.SIGTERM, lambda *_: setattr(b, "stop", True))
    signal.signal(signal.SIGINT, lambda *_: setattr(b, "stop", True))
    asyncio.run(b.main())


if __name__ == "__main__":
    sys.exit(main())
