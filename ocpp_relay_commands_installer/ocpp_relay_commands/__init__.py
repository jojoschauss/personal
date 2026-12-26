"""Charger commands for the OCPP Relay integration (ha_ocpp_relay).

Lives in its own folder, so updating OCPP Relay does not remove it. It wraps
two methods of the relay's OCPPRelay class: one sees every charger frame with
its socket, the other sees every frame in both directions. Relay files are
never modified. If a relay update changes those methods, setup fails with a
clear error and the relay itself keeps working untouched.
"""

from __future__ import annotations

import inspect
import json
import logging
import uuid

import voluptuous as vol

from homeassistant.exceptions import ConfigEntryError, HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.importlib import async_import_module
from homeassistant.helpers.storage import Store

DOMAIN = "ocpp_relay_commands"
RELAY = "ha_ocpp_relay"  # action domain, kept so existing scripts still work
EVENT_REPLY = "ha_ocpp_relay_reply"
PREFIX = "ha-cmd-"
PROFILE_ID = 9001
CONNECTOR = 1
PLATFORMS = ["binary_sensor"]
SERVICES = ("send_command", "remote_start", "remote_stop", "pause_charging", "resume_charging")

_LOGGER = logging.getLogger(__name__)


class Commands:
    """Tracks the connected charger and sends commands to it."""

    def __init__(self, hass, saved):
        self.hass = hass
        self.ws = None
        self.cp_id = None
        self.pending = {}  # message id -> action
        self.starts = {}  # StartTransaction message id
        self.id_tag = saved.get("id_tag")
        self.transaction = saved.get("transaction")
        self.store = Store(hass, 1, DOMAIN, private=True)

    def _save(self):
        self.store.async_delay_save(
            lambda: {"id_tag": self.id_tag, "transaction": self.transaction}, 1
        )

    def on_charger_frame(self, frame, cp_id, ws):
        """Return True when the frame answers one of our commands."""
        self.ws, self.cp_id = ws, cp_id
        if frame[0] not in (3, 4) or not isinstance(frame[1], str):
            return False
        action = self.pending.pop(frame[1], None)
        if action is None:
            # Late reply to our own command: still not DashSharing's business.
            return frame[1].startswith(PREFIX)
        reply = frame[2] if frame[0] == 3 else {"error": frame[2:4]}
        self.hass.bus.async_fire(
            EVENT_REPLY, {"action": action, "reply_type": frame[0], "reply": reply}
        )
        return True

    def on_any_frame(self, msg):
        """Learn the idTag and transaction id from normal traffic."""
        if msg.event == "Disconnection":
            if msg.cp_id == self.cp_id:
                self.ws = None
                self.pending.clear()
                self.starts.clear()
            return
        frame = msg.payload
        if not isinstance(frame, list) or len(frame) < 3:
            return
        before = (self.id_tag, self.transaction)
        if msg.sender == "CP" and frame[0] == 2 and len(frame) > 3 and isinstance(frame[3], dict):
            action, data = frame[2], frame[3]
            if action == "StartTransaction":
                self.id_tag = data.get("idTag") or self.id_tag
                self.starts[frame[1]] = True
            elif action == "MeterValues" and data.get("transactionId"):
                self.transaction = data["transactionId"]
            elif action == "StopTransaction" and data.get("transactionId") == self.transaction:
                self.transaction = None
        elif msg.sender == "CSMS" and frame[0] == 3 and self.starts.pop(frame[1], None):
            if isinstance(frame[2], dict) and frame[2].get("transactionId"):
                self.transaction = frame[2]["transactionId"]
        if before != (self.id_tag, self.transaction):
            self._save()

    async def send(self, action, payload):
        if self.ws is None:
            raise HomeAssistantError("The charger is not connected to the relay yet")
        msg_id = PREFIX + uuid.uuid4().hex[:28]  # OCPP limit: 36 characters
        self.pending[msg_id] = action
        try:
            await self.ws.send(json.dumps([2, msg_id, action, payload]))
        except Exception as err:
            self.pending.pop(msg_id, None)
            raise HomeAssistantError(f"Could not send {action} to the charger: {err}") from err

    def need_transaction(self):
        if self.transaction is None:
            raise HomeAssistantError("No active charging session is known")
        return self.transaction


def _hook(cls, active):
    """Wrap the relay class once; `active` holds the current Commands object."""
    process, snoop = cls._process_cp_to_cpms_frame, cls._put_snoop

    def _process_cp_to_cpms_frame(self, json_message, cp_id, cp_ws):
        cmd = active.get("commands")
        try:
            if cmd is not None and cmd.on_charger_frame(json_message, cp_id, cp_ws):
                return False, False
        except Exception:  # never let this break the DashSharing link
            _LOGGER.exception("Charger command hook failed")
        return process(self, json_message, cp_id, cp_ws)

    def _put_snoop(self, msg):
        cmd = active.get("commands")
        try:
            if cmd is not None:
                cmd.on_any_frame(msg)
        except Exception:
            _LOGGER.exception("Charger command hook failed")
        return snoop(self, msg)

    cls._process_cp_to_cpms_frame = _process_cp_to_cpms_frame
    cls._put_snoop = _put_snoop
    cls._ha_commands_active = active


async def async_setup_entry(hass, entry):
    try:
        core = await async_import_module(hass, f"custom_components.{RELAY}.relay.core")
        cls = core.OCPPRelay
        if not hasattr(cls, "_ha_commands_active"):
            args = list(inspect.signature(cls._process_cp_to_cpms_frame).parameters)
            if args != ["self", "json_message", "cp_id", "cp_ws"]:
                raise AttributeError(f"unexpected arguments {args}")
            if list(inspect.signature(cls._put_snoop).parameters) != ["self", "msg"]:
                raise AttributeError("unexpected _put_snoop arguments")
            _hook(cls, {})
    except (ImportError, AttributeError) as err:
        raise ConfigEntryError(
            f"This OCPP Relay version changed how it works; commands are off: {err}"
        ) from err

    saved = await Store(hass, 1, DOMAIN, private=True).async_load() or {}
    cmd = cls._ha_commands_active["commands"] = Commands(hass, saved)

    def _detach():
        cls._ha_commands_active.pop("commands", None)

    entry.async_on_unload(_detach)

    async def send_command(call):
        await cmd.send(call.data["action"], call.data["payload"])

    async def remote_start(call):
        tag = call.data.get("id_tag") or cmd.id_tag
        if not tag:
            raise HomeAssistantError(
                "No card ID known yet: start one session normally first"
            )
        await cmd.send("RemoteStartTransaction", {"connectorId": CONNECTOR, "idTag": tag})

    async def remote_stop(call):
        await cmd.send("RemoteStopTransaction", {"transactionId": cmd.need_transaction()})

    async def pause_charging(call):
        await cmd.send(
            "SetChargingProfile",
            {
                "connectorId": CONNECTOR,
                "csChargingProfiles": {
                    "chargingProfileId": PROFILE_ID,
                    "transactionId": cmd.need_transaction(),
                    "stackLevel": 0,
                    "chargingProfilePurpose": "TxProfile",
                    "chargingProfileKind": "Relative",
                    "chargingSchedule": {
                        "chargingRateUnit": "A",
                        "chargingSchedulePeriod": [{"startPeriod": 0, "limit": 0}],
                    },
                },
            },
        )

    async def resume_charging(call):
        await cmd.send("ClearChargingProfile", {"id": PROFILE_ID})

    empty = vol.Schema({})
    schemas = {
        "send_command": vol.Schema(
            {vol.Required("action"): cv.string, vol.Optional("payload", default=dict): dict}
        ),
        "remote_start": vol.Schema({vol.Optional("id_tag"): cv.string}),
    }
    handlers = (send_command, remote_start, remote_stop, pause_charging, resume_charging)
    for name, handler in zip(SERVICES, handlers, strict=True):
        hass.services.async_register(RELAY, name, handler, schemas.get(name, empty))

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass, entry):
    for name in SERVICES:
        hass.services.async_remove(RELAY, name)
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
