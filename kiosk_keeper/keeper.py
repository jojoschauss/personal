#!/usr/bin/env python3
"""Kiosk Keeper: keeps Fully Kiosk in front on the wall tablets.

The first tablet is set by the top options; more are listed under more_tablets. Each one gets
its own connection, switch, button, status and counter, so one being away never holds up another.

Why: on the Surface Pro (FydeOS) Fully Kiosk keeps running but gets pushed to the
background, and stays there for hours until someone taps it. Home Assistant's Android
integration can't be used: it refuses the Surface because it reports no hardware address.

Every check_seconds this asks Android (network debugging, port 5555) which app is in
front. When it isn't the kiosk for grace_seconds, the kiosk is brought back.
Only these things are ever sent to the tablet: read which app is in front and whether the
screen is on, start the kiosk app, and exempt the kiosk app from battery saving.

In Home Assistant (over MQTT): a switch to pause it (it comes back on by itself after
pause_minutes), a button to bring the kiosk back now, a status, and a counter.
"""
import json
import os
import re
import signal
import threading
import time
import urllib.request
from datetime import datetime, timezone

OPTIONS = os.environ.get("OPTIONS_FILE", "/data/options.json")
KEYFILE = os.environ.get("KEY_FILE", "/data/adbkey")
STATEFILE = os.environ.get("STATE_FILE", "/data/state.json")
KNOWN = ("de.ozerov.fully", "com.fullykiosk.emm", "com.fullykiosk.singleapp", "com.fullykiosk.videokiosk")
BASE = "kiosk_keeper"
RETRY_SECONDS = 30       # tablet not answering: try again this often
SLOW_SECONDS = 300       # the kiosk refuses to come back: only try this often
MAX_TRIES = 4            # tries in a row before slowing down

ST_OK, ST_BACK, ST_PAUSED = "In front", "Bringing it back", "Paused"
ST_AWAY, ST_ALLOW = "Tablet not answering", "Tap Allow on the tablet"
ST_MISSING, ST_STUCK = "Fully Kiosk not found", "Can't bring it back"


def log(*a):
    print(datetime.now().strftime("%H:%M:%S"), *a, flush=True)


def foreground(text):
    """Package in front, from 'dumpsys activity activities' (Android 9 and newer); None = nothing in front."""
    for key in ("mResumedActivity", "topResumedActivity", "ResumedActivity"):
        m = re.search(key + r"[:=]\s*ActivityRecord\{\S+ u\d+ ([A-Za-z0-9_.]+)/", text)
        if m:
            return m.group(1)
    return None


def component(text, package):
    """'pkg/activity' from 'cmd package resolve-activity --brief'."""
    for line in reversed(text.splitlines()):
        line = line.strip()
        if re.fullmatch(re.escape(package) + r"/[A-Za-z0-9_.$]+", line):
            return line
    return None


class Keeper:
    def __init__(self, opts, mq, device_factory, signer, now=time.time, sleep=None, ident=None):
        # ident None = the first tablet: it keeps the topics, ids and entity names it always had
        self.ident = ident
        self.base = f"{BASE}/{ident}" if ident else BASE
        self.uid = f"kiosk_keeper_{ident}" if ident else "kiosk_keeper"
        self.slug = f"{ident}_kiosk" if ident else "surface_kiosk"
        self.statefile = STATEFILE.replace(".json", f"_{ident}.json") if ident else STATEFILE
        self.o, self.mq, self.make_device, self.signer, self.now = opts, mq, device_factory, signer, now
        self.wake = threading.Event()
        self.sleep = sleep or (lambda s: (self.wake.wait(s), self.wake.clear()))
        self.stop = False
        self.dev = None
        self.package = opts.get("package") or ""
        self.comp = None
        self.enabled, self.paused_until = True, 0.0
        self.force = False
        self.allow_asked = False
        self.away_since = None       # when the kiosk was first seen not in front
        self.tries, self.next_try = 0, 0.0
        self.status, self.in_front, self.screen = None, None, None
        self.count, self.last_back, self.last_cause = 0, None, None
        self.load()

    def log(self, *a):
        log(f"[{self.o['name']}]", *a)

    # ------------------------------------------------------------ remembered over restarts
    def load(self):
        try:
            with open(self.statefile) as f:
                d = json.load(f)
            self.count, self.last_back = int(d.get("count", 0)), d.get("last_back")
            self.last_cause = d.get("last_cause")
        except (OSError, ValueError, TypeError):
            pass

    def save(self):
        try:
            with open(self.statefile, "w") as f:
                json.dump({"count": self.count, "last_back": self.last_back, "last_cause": self.last_cause}, f)
        except OSError as e:
            self.log("could not save the counter:", e)

    # ------------------------------------------------------------ tablet
    def connect(self):
        from adb_shell.exceptions import DeviceAuthError
        self.allow_asked = False
        dev = self.make_device(self.o["host"], int(self.o.get("port", 5555)))
        try:
            # the callback runs when the tablet shows its "Allow USB debugging?" question
            dev.connect(rsa_keys=[self.signer], auth_timeout_s=120, auth_callback=self.asked_to_allow)
        except DeviceAuthError:
            self.asked_to_allow()
            raise
        self.dev = dev
        self.log("connected to the tablet")
        self.prepare()

    def asked_to_allow(self, *_):
        if self.status != ST_ALLOW:
            self.log("waiting for someone to tap Allow on the tablet")
        self.allow_asked = True
        self.set_status(ST_ALLOW)

    def sh(self, cmd):
        return (self.dev.shell(cmd, read_timeout_s=20, transport_timeout_s=10) or "").strip()

    def prepare(self):
        installed = {x.strip()[8:] for x in self.sh("pm list packages").splitlines() if x.strip().startswith("package:")}
        want = self.o.get("package") or ""
        self.package = want if want in installed else "" if want else next((k for k in KNOWN if k in installed), "")
        if not self.package:
            self.log("no kiosk app found on the tablet")
            return
        self.comp = component(self.sh(f"cmd package resolve-activity --brief -c android.intent.category.LAUNCHER {self.package}"), self.package)
        # keep Android from putting the kiosk app to sleep
        self.sh(f"dumpsys deviceidle whitelist +{self.package}")
        self.sh(f"am set-standby-bucket {self.package} active")
        self.log("kiosk app:", self.package, "start screen:", self.comp)

    def drop(self):
        try:
            if self.dev:
                self.dev.close()
        except Exception:  # already gone
            pass
        self.dev = None

    def look(self):
        self.in_front = foreground(self.sh("dumpsys activity activities | grep -E 'ResumedActivity'"))
        m = re.search(r"mWakefulness=(\w+)", self.sh("dumpsys power | grep -E 'mWakefulness='"))
        self.screen = m.group(1) if m else None

    def bring_back(self, why):
        self.log("bringing the kiosk back; in front was:", self.in_front or "nothing", "-", why)
        self.last_cause = self.in_front or "nothing (kiosk in the background or screen off)"
        self.set_status(ST_BACK)
        if self.comp:
            out = self.sh(f"am start -n {self.comp} -a android.intent.action.MAIN -c android.intent.category.LAUNCHER")
        else:
            out = self.sh(f"monkey -p {self.package} -c android.intent.category.LAUNCHER 1")
        if "Error" in out:
            self.log("the tablet said:", out[:200])
        self.sleep(6)
        self.look()
        return self.in_front == self.package

    # ------------------------------------------------------------ one round; returns seconds to wait
    def step(self):
        t = self.now()
        if not self.enabled and t >= self.paused_until:
            self.log("pause is over")
            self.enabled = True
            self.publish()
        if not self.enabled and not self.force:
            self.away_since = None
            self.set_status(ST_PAUSED)
            return min(self.o["check_seconds"], max(1, self.paused_until - t))
        try:
            if self.dev is None:
                self.connect()
            if not self.package:
                self.force = False
                self.set_status(ST_MISSING)
                self.drop()                       # look again after it is installed
                return SLOW_SECONDS
            self.look()
            if self.in_front == self.package:
                self.away_since, self.tries, self.next_try, self.force = None, 0, 0.0, False
                self.set_status(ST_OK)
                return self.o["check_seconds"]
            if self.away_since is None:
                self.away_since = t
            due = t - self.away_since >= self.o["grace_seconds"] and t >= self.next_try
            if self.force or due:
                why = "asked from Home Assistant" if self.force else f"gone for {int(t - self.away_since)} s"
                self.force = False
                if self.bring_back(why):
                    self.count += 1
                    self.last_back = datetime.now(timezone.utc).isoformat(timespec="seconds")
                    self.save()
                    self.away_since, self.tries, self.next_try = None, 0, 0.0
                    self.set_status(ST_OK)
                else:
                    self.tries += 1
                    slow = self.tries >= MAX_TRIES
                    self.next_try = self.now() + (SLOW_SECONDS if slow else 15)
                    self.set_status(ST_STUCK if slow else ST_BACK)
            else:
                self.publish()
            return min(self.o["check_seconds"], 10)
        except Exception as e:  # network drop, tablet restart, connection refused
            self.drop()
            if self.allow_asked:                  # no answer to the question yet: ask again soon
                return 5
            if self.status != ST_AWAY:
                self.log("lost the tablet:", type(e).__name__, str(e)[:160])
            self.set_status(ST_AWAY)
            return RETRY_SECONDS

    def run(self):
        while not self.stop:
            self.sleep(self.step())

    # ------------------------------------------------------------ Home Assistant side
    def set_status(self, s):
        self.status = s
        self.publish()

    def command(self, topic, payload):
        if topic == f"{self.base}/keep/set" and payload in ("ON", "OFF"):
            self.enabled = payload == "ON"
            self.paused_until = 0.0 if self.enabled else self.now() + 60 * self.o["pause_minutes"]
            self.log("keep open:", payload)
            self.publish()
        elif topic == f"{self.base}/back/press":
            self.force = True
        else:
            return
        self.wake.set()

    def announce(self):
        dev = {"identifiers": [self.uid], "name": self.o["name"], "manufacturer": "Schauss House", "model": "Kiosk Keeper"}
        av = {"availability_topic": f"{BASE}/availability", "device": dev}
        ents = {
            ("switch", "keep"): {"name": "Keep open", "default_entity_id": f"switch.{self.slug}_keep_open", "icon": "mdi:tablet-dashboard",
                                 "command_topic": f"{self.base}/keep/set", "state_topic": f"{self.base}/state", "value_template": "{{ value_json.keep }}"},
            ("button", "back"): {"name": "Bring back now", "default_entity_id": f"button.{self.slug}_bring_back_now", "icon": "mdi:open-in-app",
                                 "command_topic": f"{self.base}/back/press"},
            ("sensor", "status"): {"name": "Status", "default_entity_id": f"sensor.{self.slug}_status", "icon": "mdi:tablet-dashboard",
                                   "state_topic": f"{self.base}/state", "value_template": "{{ value_json.status }}",
                                   "json_attributes_topic": f"{self.base}/state"},
            ("sensor", "count"): {"name": "Times brought back", "default_entity_id": f"sensor.{self.slug}_times_brought_back", "icon": "mdi:counter",
                                  "state_class": "total_increasing", "state_topic": f"{self.base}/state", "value_template": "{{ value_json.brought_back }}"},
        }
        for (kind, key), cfg in ents.items():
            self.mq.publish(f"homeassistant/{kind}/{self.uid}_{key}/config", json.dumps({**cfg, **av, "unique_id": f"{self.uid}_{key}"}), retain=True)
        self.mq.publish(f"{BASE}/availability", "online", retain=True)
        self.publish()

    def publish(self):
        self.mq.publish(f"{self.base}/state", json.dumps({
            "keep": "ON" if self.enabled else "OFF", "status": self.status or "Starting", "in_front": self.in_front, "screen": self.screen,
            "brought_back": self.count, "last_brought_back": self.last_back, "last_cause": self.last_cause}), retain=True)


def mqtt_from_supervisor():
    tok = os.environ.get("SUPERVISOR_TOKEN")
    if not tok:
        return None
    req = urllib.request.Request("http://supervisor/services/mqtt", headers={"Authorization": f"Bearer {tok}"})
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.load(r).get("data")


def make_signer():
    from adb_shell.auth.keygen import keygen
    from adb_shell.auth.sign_pythonrsa import PythonRSASigner
    if not os.path.exists(KEYFILE):
        keygen(KEYFILE)
        os.chmod(KEYFILE, 0o600)
    with open(KEYFILE) as f:
        priv = f.read()
    with open(KEYFILE + ".pub") as f:
        pub = f.read()
    return PythonRSASigner(pub, priv)


def tablets(opts):
    """[(ident, options)]: the first tablet, then each one under more_tablets (timings shared)."""
    shared = {k: v for k, v in opts.items() if k != "more_tablets"}
    out, seen = [(None, shared)], set()
    for t in opts.get("more_tablets") or []:
        ident = re.sub(r"[^a-z0-9]+", "_", t["name"].lower()).strip("_")
        if not ident or ident in seen:
            log("skipped a tablet without a name of its own:", t["name"])
            continue
        seen.add(ident)
        out.append((ident, {**shared, "package": "", "port": 5555, **t}))
    return out


def main():
    import paho.mqtt.client as mqtt
    from adb_shell.adb_device import AdbDeviceTcp
    with open(OPTIONS) as f:
        opts = json.load(f)
    cfg = mqtt_from_supervisor() or {"host": os.environ.get("MQTT_HOST", "core-mosquitto"), "port": int(os.environ.get("MQTT_PORT", 1883))}
    mq = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, client_id="kiosk-keeper")
    if cfg.get("username"):
        mq.username_pw_set(cfg["username"], cfg.get("password"))
    mq.will_set(f"{BASE}/availability", "offline", retain=True)
    signer = make_signer()
    keepers = [Keeper(o, mq, lambda h, p: AdbDeviceTcp(h, p, default_transport_timeout_s=10), signer, ident=i) for i, o in tablets(opts)]

    def on_connect(client, userdata, flags, reason_code, properties=None):
        log("MQTT connected:", reason_code)
        for k in keepers:
            client.subscribe([(f"{k.base}/keep/set", 1), (f"{k.base}/back/press", 1)])
            k.announce()

    mq.on_connect = on_connect

    def on_message(c, u, m):
        for k in keepers:
            k.command(m.topic, m.payload.decode(errors="replace").strip().upper())

    mq.on_message = on_message
    mq.reconnect_delay_set(1, 30)
    mq.connect_async(cfg["host"], int(cfg.get("port", 1883)), keepalive=60)
    mq.loop_start()

    def bye(*_):
        for k in keepers:
            k.stop = True
            k.wake.set()
    signal.signal(signal.SIGTERM, bye)
    signal.signal(signal.SIGINT, bye)
    threads = [threading.Thread(target=k.run, daemon=True) for k in keepers]
    for th in threads:
        th.start()
    while not keepers[0].stop:
        time.sleep(1)
    for th in threads:
        th.join(3)
    for k in keepers:
        k.drop()
    mq.publish(f"{BASE}/availability", "offline", retain=True).wait_for_publish(2)
    mq.loop_stop()


if __name__ == "__main__":
    main()
