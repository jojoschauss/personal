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
import random
import signal
import sys
import threading
import time
import urllib.request
from datetime import datetime, timezone

STORAGE = os.environ.get("HA_STORAGE", "/homeassistant/.storage/core.config_entries")
OPTIONS = os.environ.get("OPTIONS_FILE", "/data/options.json")
KEYCACHE = os.environ.get("KEY_CACHE", "/data/keys.json")
CLOUDFILE = os.environ.get("CLOUD_FILE", "/data/tuya_cloud.json")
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


# ---- Robot vacuum (RoboVac on the Tuya "Robot vacuum" data model, as Tuya Local's
# abir_x9_vacuum profile). Entity IDs match the ones Tuya Local made (vacuum.robovacea...).
VAC_STATUS = {  # DP5 -> (Tuya Local status attribute, Home Assistant vacuum state)
    "standby": ("standby", "idle"), "sleep": ("sleep", "idle"),
    "smart": ("smart", "cleaning"), "zone_clean": ("zone", "cleaning"), "part_clean": ("partial", "cleaning"),
    "cleaning": ("cleaning", "cleaning"), "goto_pos": ("seeking_spot", "cleaning"),
    "pos_arrived": ("located_spot", "cleaning"), "pos_unarrive": ("left_spot", "cleaning"),
    "select_room": ("selecting_room", "cleaning"), "mapping": ("mapping", "cleaning"),
    "mapping_done": ("mapping_done", "idle"), "paused": ("paused", "paused"),
    "goto_charge": ("returning", "returning"), "charging": ("charging", "docked"),
    "charge_done": ("charged", "docked"), "seek_dust_bucket": ("seek_dust_bucket", "returning"),
    "collecting_dust": ("collecting_dust", "docked"), "self_clean": ("self_clean", "docked"),
}
VAC_FAN = {"closed": "Off", "gentle": "Low", "normal": "Medium", "strong": "High"}
VAC_MOP = {"closed": "off", "low": "low", "middle": "medium", "high": "high"}
VAC_MODE = {"only_sweep": "sweep", "only_mop": "mop", "both_work": "sweep_and_mop"}
VAC_FAULTS = {0: "ok", 1: "edge_brush", 2: "main_brush", 4: "left_wheel", 8: "right_wheel",
              16: "dust_box", 32: "land_check", 64: "collision"}
VAC_CMD = {"goto_charge": "return_to_base", "smart": "smart", "zone": "zone", "pose": "clean_spot",
           "part": "partial", "select_room": "select_room"}
VAC_SWITCHES = {"do_not_disturb": 25, "edge_cleaning": 101, "spiral_cleaning": 102}
VAC_BUTTONS = {"reset_map": 13, "reset_edge_brush": 18, "reset_roll_brush": 20,
               "reset_filter": 22, "reset_duster_cloth": 24}


def state_vacuum(dps, dev):
    g = lambda k: dps.get(str(k))
    status, ha = VAC_STATUS.get(g(5), (g(5), "idle"))
    fault = g(28) or 0
    if fault:
        ha = "error"
    out = {
        "vacuum": {"state": ha, "fan_speed": VAC_FAN.get(g(9))},
        "vacuum_attr": {"status": status, "activate": g(1), "pause": g(2),
                        "command": VAC_CMD.get(g(4), g(4)), "fault_code": fault,
                        "device_info": g(34)},
        "battery": g(8), "cleaning_time": g(6), "cleaning_area": g(7),
        "edge_brush_lifetime": g(17), "rolling_brush_lifetime": g(19), "filter_lifetime": g(21),
        "duster_cloth_lifetime": g(23), "total_cleaning_area": g(29), "total_cleaning_times": g(30),
        "total_cleaning_time": g(31), "volume": g(26),
        "water_tank_adjustment": VAC_MOP.get(g(10)), "cleaning_mode": VAC_MODE.get(g(41)),
        "mop_installed": None if g(40) is None else onoff(g(40) == "installed"),
        "problem": onoff(bool(fault)), "fault": VAC_FAULTS.get(fault, str(fault)),
    }
    for k, dp in VAC_SWITCHES.items():
        out[k] = onoff(g(dp))
    return out


def command_vacuum(what, val):
    truth = {"ON": True, "OFF": False}
    if what == "command":
        return {"start": {1: True, 2: False}, "pause": {2: True}, "stop": {1: False},
                "return_to_base": {4: "goto_charge"}, "clean_spot": {4: "pose"},
                "locate": {11: True}}.get(val.lower())
    if what == "fan_speed" and val in rev(VAC_FAN):
        return {9: rev(VAC_FAN)[val]}
    if what == "send_command":
        # raw Tuya command: "smart", "goto_charge", "zone", "part", "select_room", ...
        return {4: val} if val in VAC_CMD else None
    if what == "water_tank_adjustment" and val in rev(VAC_MOP):
        return {10: rev(VAC_MOP)[val]}
    if what == "cleaning_mode" and val in rev(VAC_MODE):
        return {41: rev(VAC_MODE)[val]}
    if what == "volume":
        return {26: max(0, min(100, int(float(val))))}
    if what in VAC_SWITCHES and val in truth:
        return {VAC_SWITCHES[what]: truth[val]}
    if what in VAC_BUTTONS and val == "PRESS":
        return {VAC_BUTTONS[what]: True}
    return None


def entities_vacuum(dev):
    k = dev["key"]
    diag = {"entity_category": "diagnostic"}
    cfg = {"entity_category": "config"}

    def sensor(key, name, dp, extra):
        return ("sensor", key, f"sensor.{k}_{key}", name, {**diag, **extra}, [dp])

    out = [
        ("vacuum", "vacuum", f"vacuum.{k}", None,
         {"fan_speed_list": list(VAC_FAN.values()),
          "supported_features": ["start", "stop", "pause", "return_home", "fan_speed",
                                 "send_command", "locate", "clean_spot", "status"]}, [5]),
        ("sensor", "battery", f"sensor.{k}_battery", "Battery",
         {"device_class": "battery", "unit_of_measurement": "%", "state_class": "measurement"}, [8]),
        sensor("cleaning_time", "Cleaning time", 6,
               {"device_class": "duration", "unit_of_measurement": "min", "icon": "mdi:progress-clock"}),
        sensor("cleaning_area", "Cleaning area", 7, {"device_class": "area", "unit_of_measurement": "m²"}),
        sensor("edge_brush_lifetime", "Edge brush lifetime", 17,
               {"device_class": "duration", "unit_of_measurement": "h", "icon": "mdi:broom"}),
        sensor("rolling_brush_lifetime", "Rolling brush lifetime", 19,
               {"device_class": "duration", "unit_of_measurement": "h", "icon": "mdi:broom"}),
        sensor("filter_lifetime", "Filter life", 21, {"device_class": "duration", "unit_of_measurement": "h"}),
        sensor("duster_cloth_lifetime", "Rag lifetime", 23, {"device_class": "duration", "unit_of_measurement": "h"}),
        sensor("total_cleaning_area", "Total cleaning area", 29,
               {"device_class": "area", "unit_of_measurement": "m²", "state_class": "total_increasing"}),
        sensor("total_cleaning_times", "Total cleaning times", 30,
               {"icon": "mdi:counter", "state_class": "total_increasing"}),
        sensor("total_cleaning_time", "Total cleaning time", 31,
               {"device_class": "duration", "unit_of_measurement": "min", "icon": "mdi:history",
                "state_class": "total_increasing"}),
        ("binary_sensor", "mop_installed", f"binary_sensor.{k}_mop_installed", "Mop installed",
         {**diag, "icon": "mdi:water-plus", "payload_on": "ON", "payload_off": "OFF"}, [40]),
        ("binary_sensor", "problem", f"binary_sensor.{k}_problem", "Problem",
         {**diag, "device_class": "problem", "payload_on": "ON", "payload_off": "OFF"}, [28]),
        ("select", "water_tank_adjustment", f"select.{k}_water_tank_adjustment", "Mopping",
         {**cfg, "options": list(VAC_MOP.values())}, [10]),
        ("select", "cleaning_mode", f"select.{k}_cleaning_mode", "Cleaning mode",
         {**cfg, "options": list(VAC_MODE.values())}, [41]),
        ("number", "volume", f"number.{k}_volume", "Volume",
         {**cfg, "min": 0, "max": 100, "step": 1, "unit_of_measurement": "%"}, [26]),
        ("switch", "do_not_disturb", f"switch.{k}_do_not_disturb", "Do not disturb", cfg, [25]),
        ("switch", "edge_cleaning", f"switch.{k}_edge_cleaning", "Edge cleaning", {**cfg, "icon": "mdi:wall"}, [101]),
        ("switch", "spiral_cleaning", f"switch.{k}_spiral_cleaning", "Spiral cleaning",
         {**cfg, "icon": "mdi:rotate-right"}, [102]),
        ("button", "reset_map", f"button.{k}_reset_map", "Reset map", {**cfg, "icon": "mdi:map-marker-remove"}, []),
        ("button", "reset_edge_brush", f"button.{k}_reset_edge_brush", "Reset edge brush",
         {**cfg, "device_class": "restart"}, []),
        ("button", "reset_roll_brush", f"button.{k}_reset_roll_brush", "Reset roll brush",
         {**cfg, "device_class": "restart"}, []),
        ("button", "reset_filter", f"button.{k}_reset_filter", "Reset filter", {**cfg, "icon": "mdi:air-filter"}, []),
        ("button", "reset_duster_cloth", f"button.{k}_reset_duster_cloth", "Reset rag life",
         {**cfg, "device_class": "restart"}, []),
    ]
    return out


# ---- House thermostat (Vine TJ550, Tuya Local's vine_tj550_thermostat profile).
# Moved here from the shop IPC bridge (Dec 2026). It keeps that bridge's unique IDs
# (uid "house_thermostat_bridge"), entity IDs and state layout, so Home Assistant updates
# the existing entities in place instead of making new ones.
T_MODE_FROM = {"off": "off", "cool": "cool", "heat": "heat", "auto": "heat_cool", "emheat": "heat"}
T_MODE_TO = {"off": "off", "cool": "cool", "heat": "heat", "heat_cool": "auto"}
T_ACTION = {"idle": "idle", "heating": "heating", "cooling": "cooling", "aux_heating": "preheating",
            "em_heating": "heating", "dehumidifier": "drying", "fan": "fan", "ventilation": "fan"}
T_FAN = {"low": "low", "middle": "medium", "high": "high"}
T_SWITCHES = [  # key, name, dp, category, icon
    ("power", "Power", 1, None, "mdi:power"),
    ("keytone", "Key tone", 7, "config", "mdi:volume-high"),
    ("sleep", "Sleep", 9, "config", "mdi:power-sleep"),
    ("anti_frost", "Anti-frost", 10, "config", "mdi:snowflake-alert"),
    ("valve_check", "Valve check", 11, "config", "mdi:valve"),
    ("child_lock", "Child lock", 40, "config", "mdi:lock"),
    ("alarm", "Alarm", 101, "config", "mdi:alarm-light"),
]
T_TEMP_NUMBERS = [  # key, name, dp (C), dp (F), min, max
    ("max_temperature", "Maximum temperature", 19, 18, 10, 40),
    ("min_temperature", "Minimum temperature", 26, 20, 0, 30),
    ("heat_temperature", "Heat temperature", 54, 55, 5, 37),
    ("cool_temperature", "Cool temperature", 57, 59, 5, 37),
]
T_SELECTS = [  # key, name, dp, {dp value: label}, icon
    ("presence", "Presence", 21, {"enter": "Home", "exit": "Away"}, "mdi:account-group"),
    ("temperature_unit", "Temperature unit", 23, {"c": "Celsius", "f": "Fahrenheit"}, "mdi:thermometer"),
    ("backlight_timeout", "Backlight timeout", 52, {"20s": "20 seconds", "1minute": "1 minute",
                                                    "3minutes": "3 minutes"}, "mdi:clock-digital"),
    ("fault_handling", "Fault handling", 58, {"close": "Turn off", "short": "Fuse", "permanent": "Brick"}, "mdi:fuse"),
    ("ventilation", "Ventilation", 64, {"auto": "Auto", "on": "On", "circulation": "Circulate"}, "mdi:hvac"),
]
T_SENSORS = [  # key, name, dp, unit, device class, icon
    ("time_remaining", "Time remaining", 42, "min", "duration", None),
    ("fault_code", "Fault code", 45, None, None, "mdi:alert-circle-outline"),
    ("average_temperature", "Average temperature", 107, "°F", "temperature", None),
    ("average_heating", "Average heating", 108, "°F", "temperature", None),
    ("average_cooling", "Average cooling", 109, "°F", "temperature", None),
    ("heating_per_hour", "Heating per hour", 110, "min", "duration", None),
    ("cooling_per_hour", "Cooling per hour", 111, "min", "duration", None),
    ("emergency_heating_per_hour", "Emergency heating per hour", 112, "min", "duration", None),
    ("aux_heating_per_hour", "Aux heating per hour", 113, "min", "duration", None),
]


def f_to_c(f):
    return round((f - 32) * 5 / 9, 1)


def c_to_f(c):
    return c * 9 / 5 + 32


def state_thermostat(dps, dev):
    g = lambda k: dps.get(str(k))
    fahrenheit = g(23) == "f"
    mode = T_MODE_FROM.get(g(2))
    if fahrenheit:
        target = f_to_c(g(17) / 10) if g(17) is not None else None
        current = f_to_c(g(29)) if g(29) is not None else None
    else:
        target = g(16) / 10 if g(16) is not None else None
        current = g(24)
    st = {"mode": mode, "action": "off" if mode == "off" else T_ACTION.get(g(3), "idle"),
          "target": target, "current": current, "humidity": g(34), "fan": T_FAN.get(g(28))}
    for key, _n, dp, _c, _i in T_SWITCHES:
        st[key] = onoff(g(dp))
    st["emergency_heat"] = None if g(2) is None else onoff(g(2) == "emheat")
    st["aux_heat"] = None if g(3) is None else onoff(g(3) in ("aux_heating", "em_heating"))
    st["problem"] = None if g(45) is None else onoff(g(45) != 0)
    st["display"], st["display_brightness"] = onoff(g(6)), g(44)
    for key, _n, dp_c, dp_f, _lo, _hi in T_TEMP_NUMBERS:
        if fahrenheit:
            st[key] = f_to_c(g(dp_f)) if g(dp_f) is not None else None
        else:
            st[key] = g(dp_c)
    st["filter_lifetime"] = g(56)
    for key, _n, dp, labels, _i in T_SELECTS:
        st[key] = labels.get(g(dp))
    for key, _n, dp, _u, _c, _i in T_SENSORS:
        st[key] = g(dp)
    return st


def command_thermostat(what, val, dps=None):
    dps = dps or {}
    fahrenheit = dps.get("23") == "f"
    truth = {"ON": True, "OFF": False}
    if what == "mode":
        return {2: T_MODE_TO[val]} if val in T_MODE_TO else None
    if what == "temperature":
        c = float(val)
        return {17: int(round(c_to_f(c) * 10))} if fahrenheit else {16: int(round(c * 10))}
    if what == "fan_mode":
        return {28: rev(T_FAN)[val]} if val in rev(T_FAN) else None
    if what == "emergency_heat":
        return {2: "emheat" if truth[val] else "heat"} if val in truth else None
    if what == "display":
        return {6: truth[val]} if val in truth else None
    if what == "display_brightness":
        return {44: max(0, min(255, int(float(val))))}
    if what == "filter_lifetime":
        return {56: int(float(val))}
    for key, _n, dp, _c, _i in T_SWITCHES:
        if what == key:
            return {dp: truth[val]} if val in truth else None
    for key, _n, dp_c, dp_f, _lo, _hi in T_TEMP_NUMBERS:
        if what == key:
            c = float(val)
            return {dp_f: int(round(c_to_f(c)))} if fahrenheit else {dp_c: int(round(c))}
    for key, _n, dp, labels, _i in T_SELECTS:
        if what == key:
            return {dp: rev(labels)[val]} if val in rev(labels) else None
    return None  # the factory-reset data point (39) is left out on purpose


def entities_thermostat(dev):
    out = [("climate", "climate", "climate.thermostat", None, {}, [2])]
    for key, name, dp, cat, icon in T_SWITCHES:
        extra = {"icon": icon}
        if cat:
            extra["entity_category"] = cat
        out.append(("switch", key, f"switch.thermostat_{key}", name, extra, [dp]))
    out.append(("switch", "emergency_heat", "switch.thermostat_emergency_heat", "Emergency heat",
                {"icon": "mdi:fire-alert"}, [2]))
    out.append(("light", "display", "light.thermostat_display", "Display",
                {"entity_category": "config", "icon": "mdi:monitor-shimmer"}, [6]))
    for key, name, dp_c, dp_f, lo, hi in T_TEMP_NUMBERS:
        out.append(("number", key, f"number.thermostat_{key}", name,
                    {"entity_category": "config", "min": lo, "max": hi, "step": 1, "mode": "box",
                     "unit_of_measurement": "°C", "device_class": "temperature"}, [dp_c, dp_f]))
    out.append(("number", "filter_lifetime", "number.thermostat_filter_lifetime", "Filter lifetime",
                {"entity_category": "config", "icon": "mdi:air-filter", "min": 15, "max": 360, "step": 1,
                 "mode": "box", "unit_of_measurement": "d", "device_class": "duration"}, [56]))
    for key, name, dp, labels, icon in T_SELECTS:
        out.append(("select", key, f"select.thermostat_{key}", name,
                    {"entity_category": "config", "icon": icon, "options": list(labels.values())}, [dp]))
    for key, name, dp, unit, dclass, icon in T_SENSORS:
        extra = {"entity_category": "diagnostic"}
        if unit:
            extra.update({"unit_of_measurement": unit, "state_class": "measurement"})
        if dclass:
            extra["device_class"] = dclass
        if icon:
            extra["icon"] = icon
        out.append(("sensor", key, f"sensor.thermostat_{key}", name, extra, [dp]))
    out.append(("binary_sensor", "aux_heat", "binary_sensor.thermostat_aux_heat", "Aux heat",
                {"entity_category": "diagnostic", "device_class": "running"}, [3]))
    out.append(("binary_sensor", "problem", "binary_sensor.thermostat_problem", "Problem",
                {"entity_category": "diagnostic", "device_class": "problem"}, [45]))
    return out


# ---- Two-channel clamp power meter (ERZ04C, Tuya Local's erz04c_energy_meter profile): the
# hot tub meter. 1.6.0: its firmware can stop answering on the LAN while it still talks to
# the cloud, like the thermostat, so it uses cloud_fallback. Entity IDs match Tuya Local's.
METER_SENSORS = [  # key, name, dp, divisor, unit, device class, state class, diagnostic
    ("total_energy", "Total energy", 123, 1000, "kWh", "energy", "total_increasing", False),
    ("power_a", "Power A", 105, 10, "W", "power", "measurement", True),
    ("current_a", "Current A", 106, 1000, "A", "current", "measurement", True),
    ("voltage_a", "Voltage A", 107, 10, "V", "voltage", "measurement", True),
    ("total_energy_a", "Total energy A", 108, 1000, "kWh", "energy", "total_increasing", False),
    ("power_b", "Power B", 115, 10, "W", "power", "measurement", True),
    ("current_b", "Current B", 116, 1000, "A", "current", "measurement", True),
    ("voltage_b", "Voltage B", 117, 10, "V", "voltage", "measurement", True),
    ("total_energy_b", "Total energy B", 118, 1000, "kWh", "energy", "total_increasing", False),
]


def state_meter(dps, dev):
    out = {}
    for key, _n, dp, div, *_ in METER_SENSORS:
        v = dps.get(str(dp))
        out[key] = v / div if isinstance(v, (int, float)) and not isinstance(v, bool) else None
    return out


def entities_meter(dev):
    k = dev["key"]
    out = []
    for key, name, dp, _div, unit, dclass, sclass, diag in METER_SENSORS:
        # force_update: a steady reading still counts as a fresh report
        extra = {"device_class": dclass, "state_class": sclass, "unit_of_measurement": unit, "force_update": True}
        if diag:
            extra["entity_category"] = "diagnostic"
        out.append(("sensor", key, f"sensor.{k}_{key}", name, extra, [dp]))
    return out


PROFILES = {
    "lock": (entities_lock, lambda dps, dev: state_lock(dps), command_lock),
    "plug": (entities_plug, state_plug, command_plug),
    "vacuum": (entities_vacuum, state_vacuum, command_vacuum),
    "thermostat": (entities_thermostat, state_thermostat, command_thermostat),
    "meter": (entities_meter, state_meter, lambda what, val: None),  # read only
}


# --------------------------------------------------------------------------------------
class Device:
    """One logical device (a lock behind the gateway, or a plug)."""

    def __init__(self, cfg, creds, bridge):
        self.cfg, self.creds, self.bridge = cfg, creds, bridge
        # "uid" lets a device keep the unique IDs another bridge gave it (the thermostat)
        self.uid = cfg.get("uid") or ("tuya_bridge_" + cfg["key"])
        self.base = f"tuya_bridge/{cfg['key']}"
        self.dps = load_last_dps(cfg["key"])  # 1.5.7: last known state survives restarts
        self.last_contact = 0.0
        self.connected = False
        self.reconnects = 0
        self.pending = {}
        self.via = None  # 1.5: "local" or "cloud", the path the last data came by
        self.lock = threading.Lock()
        self.announced = set()
        self.last_event = {}
        ent, st, cmd = PROFILES[cfg["profile"]]
        self.entities, self.state_fn, self.command_fn = ent(cfg), st, cmd
        self.offline_after = float(cfg.get("offline_after", 600))
        self.started = time.time()

    def device_info(self):
        return {"identifiers": [self.uid], "name": self.cfg["name"],
                "manufacturer": self.cfg.get("manufacturer") or "Tuya",
                "model": self.cfg.get("model") or self.creds.get("type", ""), "sw_version": "Tuya bridge 1.4",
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
            elif comp == "vacuum":
                # MQTT vacuums read a JSON state ({"state", "fan_speed"}) with no template
                c["state_topic"] = f"{self.base}/vacuum"
                c["json_attributes_topic"] = f"{self.base}/vacuum_attr"
                c["command_topic"] = f"{self.base}/set/command"
                c["set_fan_speed_topic"] = f"{self.base}/set/fan_speed"
                c["send_command_topic"] = f"{self.base}/set/send_command"
            elif comp == "button":
                c["command_topic"] = f"{self.base}/set/{key}"
            elif comp == "climate":
                st, setp = f"{self.base}/state", f"{self.base}/set"
                c.update({
                    "modes": ["off", "heat", "cool", "heat_cool"],
                    "mode_state_topic": st, "mode_state_template": "{{ value_json.mode }}",
                    "mode_command_topic": f"{setp}/mode",
                    "action_topic": st, "action_template": "{{ value_json.action }}",
                    "temperature_state_topic": st, "temperature_state_template": "{{ value_json.target }}",
                    "temperature_command_topic": f"{setp}/temperature",
                    "current_temperature_topic": st, "current_temperature_template": "{{ value_json.current }}",
                    "current_humidity_topic": st, "current_humidity_template": "{{ value_json.humidity }}",
                    "fan_modes": ["low", "medium", "high"],
                    "fan_mode_state_topic": st, "fan_mode_state_template": "{{ value_json.fan }}",
                    "fan_mode_command_topic": f"{setp}/fan_mode",
                    "json_attributes_topic": f"{self.base}/attributes",
                    "temperature_unit": "C", "temp_step": 0.5, "precision": 0.5, "min_temp": 5, "max_temp": 37})
            elif comp == "light":
                st = f"{self.base}/state"
                c.update({"command_topic": f"{self.base}/set/{key}", "state_topic": st,
                          "state_value_template": "{{ value_json.%s }}" % key,
                          "brightness_command_topic": f"{self.base}/set/{key}_brightness",
                          "brightness_state_topic": st,
                          "brightness_value_template": "{{ value_json.%s_brightness }}" % key,
                          "brightness_scale": 255})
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
            st = self.state_fn(self.dps, self.cfg)
            for sub in ("vacuum", "vacuum_attr"):
                if sub in st:
                    mq.publish(f"{self.base}/{sub}", json.dumps(st.pop(sub)), retain=True)
            mq.publish(f"{self.base}/state", json.dumps(st), retain=True)
        # 1.3.1: a bridge (re)start is not the device going away. Until the first contact,
        # give it the same grace as a dropout instead of announcing "offline" at once:
        # that flip made the Matter bridge rebuild the locks, and Google Home then
        # reported the Garage side door as a newly added device.
        since = self.last_contact or self.started
        fresh = (time.time() - since) < self.offline_after
        mq.publish(f"{self.base}/availability", "online" if fresh else "offline", retain=True)
        mq.publish(f"{self.base}/link", "on" if self.connected else "off", retain=True)
        with self.lock:
            q = len(self.pending)
        attrs = {
            "last_contact": datetime.fromtimestamp(self.last_contact, timezone.utc).isoformat() if self.last_contact else None,
            "reconnects": self.reconnects, "queued_commands": q,
            "protocol": self.creds.get("protocol_version")}
        if self.cfg.get("cloud_fallback"):
            attrs["path"] = self.via  # "local", "cloud" or None before first contact
        mq.publish(f"{self.base}/attributes", json.dumps(attrs), retain=True)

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
        save_last_dps(self.cfg["key"], self.dps)
        self.last_contact = time.time()
        return True

    def touch(self):
        """The gateway reports this sub-device online, even though it sent no new data."""
        self.last_contact = time.time()

    def command(self, what, val):
        try:
            if self.cfg["profile"] == "thermostat":  # needs the unit the thermostat is set to
                todo = self.command_fn(what, val, self.dps)
            else:
                todo = self.command_fn(what, val)
        except (ValueError, TypeError, KeyError):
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


class Cloud:
    """1.5: Tuya cloud as a fallback path, through the same Smart Life login Home Assistant's
    own Tuya integration uses (user code + one-time QR scan). Used only for devices with
    cloud_fallback on, and only while they refuse local connections (Tuya firmware can
    stop answering on the LAN while still talking to the cloud)."""
    CLIENT_ID, SCHEMA = "HA_3y9q4ak7g4ephrvke", "haauthorize"

    def __init__(self, user_code, bridge):
        self.user_code, self.bridge = user_code, bridge
        self.manager = None
        self.strategy = {}       # device id -> {dp id: status code}
        self.lock = threading.Lock()
        self.status = "starting"

    def _say(self, status, qr=None):
        self.status = status
        log("cloud:", status)
        try:
            self.bridge.mq.publish("tuya_bridge/cloud/status", status, retain=True)
            self.bridge.mq.publish("tuya_bridge/cloud/login_qr", qr or "", retain=True)
        except Exception:  # noqa: BLE001
            pass

    def _save(self, data):
        fd = os.open(CLOUDFILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(data, f)

    def _start_manager(self, saved):
        from tuya_sharing import Manager, SharingTokenListener
        cloud = self

        class Saver(SharingTokenListener):
            def update_token(self, token_info):
                saved["token_info"] = token_info
                cloud._save(saved)

        self.manager = Manager(self.CLIENT_ID, saved["user_code"], saved["terminal_id"],
                               saved["endpoint"], saved["token_info"], Saver())

    def run(self):
        """Log in (QR the first time), then stay ready. Runs in its own thread."""
        try:
            saved = json.load(open(CLOUDFILE))
        except (OSError, ValueError):
            saved = None
        if saved and saved.get("user_code") == self.user_code:
            try:
                self._start_manager(saved)
                self._say("logged in")
                threading.Thread(target=self.check_gateway_cids, daemon=True).start()
                return
            except Exception as e:  # noqa: BLE001
                log("cloud: saved login not usable:", e)
        from tuya_sharing import LoginControl
        while not self.bridge.stop:
            try:
                lc = LoginControl()
                r = lc.qr_code(self.CLIENT_ID, self.SCHEMA, self.user_code)
                if not r.get("success"):
                    self._say(f"login request refused: {r.get('msg') or r}")
                    time.sleep(300)
                    continue
                token = r["result"]["qrcode"]
                qr = f"tuyaSmart--qrLogin?token={token}"
                self._say("waiting for the Smart Life QR scan", qr)
                log("cloud: CLOUD LOGIN QR:", qr)
                for _ in range(60):  # about 5 minutes per QR code
                    if self.bridge.stop:
                        return
                    time.sleep(5)
                    ok, info = lc.login_result(token, self.CLIENT_ID, self.user_code)
                    if ok:
                        saved = {"user_code": self.user_code, "terminal_id": info["terminal_id"],
                                 "endpoint": info["endpoint"],
                                 "token_info": {k: info.get(k) for k in
                                                ("t", "uid", "expire_time", "access_token", "refresh_token")}}
                        self._save(saved)
                        self._start_manager(saved)
                        self._say("logged in")
                        threading.Thread(target=self.check_gateway_cids, daemon=True).start()
                        return
            except Exception as e:  # noqa: BLE001
                self._say(f"login error: {e}")
                time.sleep(60)

    def ready(self):
        return self.manager is not None

    def check_gateway_cids(self):
        """1.5.6: a lock re-paired to its gateway gets a new sub-device id (node id). The
        gateway then answers requests for the old id with "json obj data unvalid" and the
        lock goes stale. Compare each gateway lock's saved id with the Smart Life account
        (matched by name) and switch to the account's id when they differ."""
        try:
            with self.lock:
                self.manager.update_device_cache()
                devs = list(self.manager.device_map.values())
            # 1.6.1: say which cloud_fallback devices this Smart Life login can really see
            for link in self.bridge.links:
                if getattr(link, "cloud_on", False):
                    hit = self.manager.device_map.get(link.dev_id)
                    log("cloud:", link.devices[0].cfg["name"],
                        f"is in this account as '{hit.name}' ({'online' if hit.online else 'offline'})" if hit
                        else "is NOT in this Smart Life account, so there is no cloud fallback for it")
            log("cloud: devices in the account:", ", ".join(sorted(
                f"{getattr(d, 'name', '')} ({'online' if getattr(d, 'online', False) else 'offline'})" for d in devs)))
            subs = [(getattr(d, "name", "") or "", getattr(d, "node_id", "") or "", bool(getattr(d, "online", False)))
                    for d in devs if getattr(d, "node_id", None)]
            log("cloud: gateway sub-devices in the account:",
                ", ".join(f"{n} (id {c}, {'online' if o else 'offline'})" for n, c, o in subs) or "none")
            for link in self.bridge.links:
                if not isinstance(link, GatewayLink):
                    continue
                changed = False
                for dv in link.devices:
                    match = [c for n, c, _ in subs if n.strip().lower() == dv.cfg["name"].strip().lower()]
                    if len(match) == 1 and match[0] != dv.creds.get("device_cid"):
                        log(dv.cfg["key"], "sub-device id changed in the gateway:", dv.creds.get("device_cid"),
                            "->", match[0], "- using the new id")
                        dv.creds["device_cid"] = match[0]
                        if dv.cfg.get("entry_id"):
                            save_key(dv.cfg["entry_id"], dict(dv.creds))
                        changed = True
                    elif not match:
                        log(dv.cfg["key"], "not found by name among the gateway's sub-devices in the account")
                if changed:
                    link.force_reconnect = True
        except Exception as e:  # noqa: BLE001
            log("cloud: sub-device id check failed:", e)

    def _strategy(self, dev_id):
        if dev_id not in self.strategy:
            devs = self.manager.device_repository.query_devices_by_ids([dev_id])
            if not devs:
                raise RuntimeError("device not found in the Smart Life account")
            ls = getattr(devs[0], "local_strategy", None) or {}
            self.strategy[dev_id] = {str(dp): s["status_code"] for dp, s in ls.items()}
            if not self.strategy[dev_id]:
                raise RuntimeError("no data point map for this device")
        return self.strategy[dev_id]

    def read(self, dev_id):
        """Current data points as {dp id: value}, plus whether the cloud sees it online."""
        with self.lock:
            dp_code = self._strategy(dev_id)
            r = self.manager.customer_api.get("/v1.0/m/life/ha/devices/detail", {"devIds": dev_id})
            if not r.get("success") or not r.get("result"):
                raise RuntimeError(f"cloud read failed: {r.get('msg') or r}")
            item = r["result"][0]
            status = {s["code"]: s["value"] for s in item.get("status", []) if "code" in s}
            code_dp = {c: dp for dp, c in dp_code.items()}
            return {code_dp[c]: v for c, v in status.items() if c in code_dp}, bool(item.get("online"))

    def send(self, dev_id, todo):
        with self.lock:
            dp_code = self._strategy(dev_id)
            cmds = [{"code": dp_code[str(dp)], "value": v} for dp, v in todo.items() if str(dp) in dp_code]
            if cmds:
                self.manager.send_commands(dev_id, cmds)
            return bool(cmds)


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
        # 1.4: per-device pacing. Polling a Tuya device every few seconds and retrying it
        # fast when it stops answering can tip weak firmware into refusing local
        # connections; the thermostat gets a slower poll and longer retry gaps.
        cfg = devices[0].cfg
        self.poll = float(cfg.get("poll_seconds") or POLL_SECONDS)
        self.max_backoff = float(cfg.get("max_backoff") or 30)
        # 1.5: cloud fallback while the device refuses local connections
        self.cloud_on = bool(cfg.get("cloud_fallback")) and not self.gateway
        self.fallback_after = float(cfg.get("cloud_after") or 180)
        self.down_since = None
        self.last_cloud = 0.0
        self.cloud_gap = 120.0

    def cloud_cycle(self):
        """While local is down: send queued commands and read state through the cloud."""
        cloud = self.bridge.cloud
        if not (self.cloud_on and cloud and cloud.ready()):
            return
        if self.down_since is None or time.time() - self.down_since < self.fallback_after:
            return
        dv = self.devices[0]
        sent = False
        todo = dv.take_pending()
        if todo:
            try:
                if cloud.send(self.dev_id, todo):
                    dv.done_pending(todo)
                    log(dv.cfg["key"], "sent through the cloud", todo)
                    sent = True
            except Exception as e:  # noqa: BLE001
                log(dv.cfg["key"], "cloud command failed:", e)
        if sent or time.time() - self.last_cloud >= self.cloud_gap:
            if sent:
                time.sleep(2)  # give the cloud a moment to reflect the change
            try:
                dps, online = cloud.read(self.dev_id)
                self.last_cloud = time.time()
                self.cloud_gap = 120  # 1.5.3: healthy pace (was 60 s)
                if online and dps:
                    if dv.via != "cloud":
                        log(dv.cfg["key"], "local connection refused; running through the cloud")
                    dv.via = "cloud"
                    dv.absorb(dps)
                    dv.publish()
            except Exception as e:  # noqa: BLE001
                self.last_cloud = time.time()
                # 1.5.3: back off on failures (Tuya answers API_QPS_LIMIT when asked too often)
                self.cloud_gap = min(self.cloud_gap * 2, 900)
                log(dv.cfg["key"], "cloud read failed:", e, f"- next try in {int(self.cloud_gap)} s")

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
                    for d in self.devices:
                        d.via = "local"
                    self.down_since = None
                    self.mark(True)
                    backoff = 3
                else:
                    if any(d.connected for d in self.devices):
                        log(names, "not answering; keeping last known state and retrying")
                    if self.down_since is None:
                        self.down_since = time.time()
                    self.mark(False)
                    # wait before the next local try; meanwhile keep the cloud path served
                    end = time.time() + backoff + random.uniform(0, backoff / 4)
                    while time.time() < end and not self.bridge.stop:
                        self.cloud_cycle()
                        self.bridge.wake.wait(min(5, max(0.1, end - time.time())))
                        self.bridge.wake.clear()
                    backoff = min(backoff * 2, self.max_backoff)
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
            end = time.time() + self.poll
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
    disabled = None            # 1.5.5: request kinds the gateway rejects (set per link)
    rejects = None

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
        if self.disabled is None:
            self.disabled, self.rejects = set(), {}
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
                # 1.5.1/1.5.2: a read timeout (902) only means nothing arrived in the 2 s
                # window, and an undecodable message (900, "Invalid JSON Response") is one
                # bad frame, not a dead link. Skip both; the keep-alive and SILENT_LIMIT
                # decide when the gateway is really gone. Dropping the connection on them
                # made the link reconnect every ~4 s.
                if str(r.get("Err")) in ("900", "902") or "timeout" in str(r.get("Error", "")).lower():
                    if str(r.get("Err")) == "900":
                        # 1.5.6: 1.5.5's auto-disable was removed: status requests for both
                        # locks go out together, so the rejected one cannot be told apart.
                        # 1.5.4: the unreadable frame is usually the gateway's sub-device
                        # report; a lock whose id appears in it is online, so count it as
                        # contact (otherwise the locks go "unavailable" after offline_after
                        # while the gateway link is perfectly healthy).
                        raw = str(r.get("Payload") or r.get("payload") or "")
                        hit = [dv for cid, dv in self.by_cid.items() if cid and cid in raw]
                        for dv in hit:
                            dv.touch()
                        if time.time() - getattr(self, "_last900", 0) > 600:
                            self._last900 = time.time()
                            log(", ".join(d.cfg["name"] for d in self.devices),
                                "gateway sent a message tinytuya could not read; skipped it"
                                + (f" (it names {', '.join(d.cfg['name'] for d in hit)}: counted as online)" if hit else "")
                                + f" - sample: {raw[:160]!r} (shown once per 10 min)")
                    continue
                log(", ".join(d.cfg["name"] for d in self.devices), "gateway read error:",
                    r.get("Err"), r.get("Error"))
                return False
            self.route(r)
        return True

    def send(self, what, fn):
        self.last_req = what  # 1.5.5: to tell which request the gateway rejects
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
                if ok and now >= self.next_online and "online query" not in self.disabled:
                    ok = self.send("online query", lambda: self.conn.subdev_query(nowait=True))
                    self.next_online = now + self.ONLINE_QUERY_SECONDS
                if ok and now >= self.next_status and "status request" not in self.disabled:
                    for dv in self.devices:
                        sub = self.target(dv)
                        if not self.send("status request", lambda: sub.status(nowait=True)):
                            ok = False
                            break
                    self.next_status = now + (60 if "online query" in self.disabled else self.STATUS_SECONDS)
                if ok:
                    waits = [self.next_hb]
                    if "online query" not in self.disabled:
                        waits.append(self.next_online)
                    if "status request" not in self.disabled:
                        waits.append(self.next_status)
                    ok = self.drain(min(waits))
                if ok and getattr(self, "force_reconnect", False):
                    self.force_reconnect = False
                    log(names, "reconnecting with the updated sub-device ids")
                    ok = False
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
        self.cloud = None
        for dc in devices_cfg:
            cr = storage.get(dc.get("entry_id") or "")
            okey = "opt:" + dc["key"]
            if dc.get("device_id") and dc.get("local_key") and dc.get("host"):
                # 1.5.3: remember option-supplied keys in the private cache, so the
                # local_key can be removed from the app's options afterwards
                save_key(okey, {"device_id": dc["device_id"], "local_key": dc["local_key"], "host": dc["host"],
                                "protocol_version": dc.get("protocol_version") or "3.4"})
            if not cr and not dc.get("local_key") and storage.get(okey):
                cr = storage[okey]
                cr = {**cr, "host": dc.get("host") or cr["host"], "device_id": dc.get("device_id") or cr["device_id"]}
            if not cr and dc.get("device_id") and dc.get("local_key") and dc.get("host"):
                # 1.4: a device with no Tuya Local entry (the thermostat) can carry its
                # connection details in this app's own private options instead
                cr = {"device_id": dc["device_id"], "local_key": dc["local_key"], "host": dc["host"],
                      "protocol_version": dc.get("protocol_version") or "3.4"}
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
        # 1.4: watch the discovery topics of devices that took over another bridge's
        # unique IDs, so if that bridge announces them again we take them back
        self.guard = {}
        for d in self.devices.values():
            if d.cfg.get("uid"):
                for comp, key in [(e[0], e[1]) for e in d.entities] + [("binary_sensor", "link")]:
                    t = f"homeassistant/{comp}/{d.uid}_{key}/config"
                    self.guard[t] = (d, key)
                    client.subscribe(t)
        for d in self.devices.values():
            d.announced = set()
            d.publish()

    def on_message(self, client, userdata, msg):
        if msg.topic in getattr(self, "guard", {}):
            d, key = self.guard[msg.topic]
            body = msg.payload.decode(errors="replace")
            if d.dps and d.base not in body:
                # 1.5.3: no second bridge has been seen on the broker; log what actually
                # arrived (an empty payload = a removal) so the source can be traced
                what = "an empty (removal) message" if not body.strip() else "a different config: " + body[:80]
                log(d.cfg["key"], key, "discovery topic received", what, "- re-announcing")
                d.announced.discard(key)
                d.publish()
            return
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
        # 1.3.1: leave availability as it is on shutdown (an app update or restart is
        # back within seconds); a device that really is gone goes offline after offline_after.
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


LASTDPS = os.environ.get("LAST_DPS", "/data/last_dps.json")
_last_dps_lock = threading.Lock()


def load_last_dps(key):
    """1.5.7: a sleeping lock only reports when used, so after a restart the bridge
    would show 'unknown' until then. Start from the last state it reported."""
    try:
        with open(LASTDPS) as f:
            return dict(json.load(f).get(key) or {})
    except (OSError, ValueError):
        return {}


def save_last_dps(key, dps):
    with _last_dps_lock:
        try:
            try:
                with open(LASTDPS) as f:
                    allv = json.load(f)
            except (OSError, ValueError):
                allv = {}
            if allv.get(key) == dps:
                return
            allv[key] = dps
            tmp = LASTDPS + ".tmp"
            with open(tmp, "w") as f:
                json.dump(allv, f)
            os.replace(tmp, LASTDPS)
        except (OSError, TypeError) as e:
            log("could not save last state:", e)


def save_key(name, creds, cache_path=KEYCACHE):
    """1.5.3: add one set of device keys to the private cache in /data."""
    try:
        try:
            with open(cache_path) as f:
                out = json.load(f)
        except (OSError, ValueError):
            out = {}
        if out.get(name) == creds:
            return
        out[name] = creds
        tmp = cache_path + ".tmp"
        with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
            json.dump(out, f)
        os.replace(tmp, cache_path)
    except OSError as e:
        log("could not save keys:", e)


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
    # 1.5: optional Tuya cloud fallback (Smart Life login), only if a device asks for it
    if opts.get("cloud_user_code") and any(d.cfg.get("cloud_fallback") for d in b.devices.values()):
        b.cloud = Cloud(opts["cloud_user_code"].strip(), b)
        threading.Thread(target=b.cloud.run, daemon=True).start()
    signal.signal(signal.SIGTERM, lambda *_: setattr(b, "stop", True))
    signal.signal(signal.SIGINT, lambda *_: setattr(b, "stop", True))
    b.run()


if __name__ == "__main__":
    sys.exit(main())
