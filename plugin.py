"""
<plugin key="ShellyGen2Switch" name="Shelly Gen2+ Switch" author="lemassykoi" version="2.2" externallink="https://github.com/lemassykoi/Domoticz-Shelly-Plugin">
    <description>
        <h2>Shelly Gen2+ Plugin</h2><br/>
        WebSocket-based integration for Shelly Gen2+ devices with switch and/or energy metering.<br/>
        <br/>
        <h3>Supported devices</h3>
        <ul style="list-style-type:square">
            <li>Shelly Pro 1PM (1 switch)</li>
            <li>Shelly Outdoor Plug S Gen3 (1 switch + temperature)</li>
            <li>Shelly Power Strip Gen4 (4 switches)</li>
            <li>Shelly Pro EM-50 (2 EM channels + dry-contact relay)</li>
            <li>Any other Shelly Gen2+ device with switch and/or EM1 components</li>
        </ul>
        <h3>Features</h3>
        <ul style="list-style-type:square">
            <li>Switch (On/Off/Toggle control)</li>
            <li>Energy (W + Wh)</li>
            <li>Voltage (V)</li>
            <li>Current (A)</li>
            <li>Frequency (Hz)</li>
            <li>Temperature (if reported by device)</li>
        </ul>
    </description>
    <params>
        <param field="Address" label="IP Address" width="130px" required="true" default="192.168.0.10"/>
        <param field="Password" label="Shelly Password" width="200px" password="true" required="false" default=""/>
        <param field="Mode1" label="Friendly Name" width="120px" required="true" default="Shelly"/>
        <param field="Mode6" label="Debug" width="150px">
            <options>
                <option label="None" value="0" default="true"/>
                <option label="Plugin Debug" value="2"/>
                <option label="All" value="1"/>
            </options>
        </param>
    </params>
</plugin>
"""

import DomoticzEx as Domoticz
import base64
import hashlib
import json
import math
import re
import secrets
import time
import uuid

SHA256_HA2 = hashlib.sha256(b"dummy_method:dummy_uri").hexdigest()

UNITS_PER_CHANNEL = 4
UNIT_OFFSET_SWITCH = 0
UNIT_OFFSET_ENERGY = 1
UNIT_OFFSET_FREQUENCY = 2
UNIT_OFFSET_TEMPERATURE = 3

EM_BASE_OFFSET = 100
UNITS_PER_EM_CHANNEL = 4
EM_UNIT_OFFSET_POWER = 0
EM_UNIT_OFFSET_VOLTAGE = 1
EM_UNIT_OFFSET_CURRENT = 2
EM_UNIT_OFFSET_FREQUENCY = 3

CONNECT_TIMEOUT = 20
DISCOVERY_TIMEOUT = 15
COMMAND_TIMEOUT = 10
PENDING_COMMAND_TIMEOUT = 300
PONG_TIMEOUT = 30
RECONNECT_GRACE_SECONDS = 30
RECONNECT_STABLE_UPTIME = 30
MAX_PENDING_COMMANDS = 100
MAX_AUTH_RETRIES = 2
MAX_DISCOVERY_RETRIES = 3
MAX_NONCE_COUNT = 30000


def _is_number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _new_switch_cache():
    return {"output": None, "power": None, "energy_wh": None, "freq": None, "temp": None}


def _new_em_cache():
    return {
        "act_power": None,
        "voltage": None,
        "current": None,
        "freq": None,
        "total_act_energy": None,
    }


def _redact_sensitive(value):
    if isinstance(value, dict):
        redacted = {}
        for key, item in value.items():
            if str(key).lower() in {"auth", "pass", "password", "token", "secret"}:
                redacted[key] = "***HIDDEN***"
            else:
                redacted[key] = _redact_sensitive(item)
        return redacted
    if isinstance(value, list):
        return [_redact_sensitive(item) for item in value]
    return value


class BasePlugin:
    def __init__(self):
        self.client_id = None
        self.websocketConn = None
        self.reconAgain = 3
        self.channel_cache = {}
        self.discovered_channels = set()
        self.channel_has_temp = set()
        self.channel_names = {}
        self.total_channels = 0
        self.pending_config = None
        self.pending_status = None
        self.auth = None
        self.auth_nonce_count = 0
        self.auth_attempts = {}
        self.pending_commands = []
        self.inflight_commands = {}
        self.command_times = {}
        self.queued_times = {}
        self.next_cmd_id = 100
        self.is_reconnect = False
        self.reconnect_started = 0.0
        self.em_cache = {}
        self.discovered_em_channels = set()
        self.em_channel_names = {}
        self.last_uptime = None
        self.connection_generation = 0
        self.connection_name = ""
        self.connection_started = 0.0
        self.ws_ready = False
        self.ready = False
        self.names_ready = False
        self.discovery_active = False
        self.probe_active = False
        self.probe_generation = 0
        self.probe_src = ""
        self.discovery_started = 0.0
        self.discovery_generation = 0
        self.discovery_src = ""
        self.discovery_failed = False
        self.discovery_retry_at = 0.0
        self.discovery_retry_count = 0
        self.last_ping = 0.0
        self.last_pong = 0.0
        self.awaiting_pong = False
        self.create_retry_after = {}
        self.published_values = set()
        self.units_dirty = False
        self.reconcile_units = set()

    # ------------------------------------------------------------------
    # Domoticz device helpers
    # ------------------------------------------------------------------
    def _base_unit(self, ch):
        return 1 + ch * UNITS_PER_CHANNEL

    def _device_ids(self, ch):
        return {
            "switch": f"switch:{ch}",
            "energy": f"switch:{ch}:energy",
            "freq": f"switch:{ch}:freq",
            "temp": f"switch:{ch}:temp",
        }

    def _channel_label(self, ch, suffix):
        friendly = str(Parameters.get("Mode1", "Shelly"))
        if self.total_channels > 1:
            shelly_name = self.channel_names.get(ch)
            if shelly_name:
                return f"{friendly} {shelly_name} {suffix}"
            return f"{friendly} Plug {ch + 1} {suffix}"
        return f"{friendly} {suffix}"

    def _em_base_unit(self, ch):
        return EM_BASE_OFFSET + ch * UNITS_PER_EM_CHANNEL

    def _em_device_ids(self, ch):
        return {
            "power": f"em1:{ch}:power",
            "voltage": f"em1:{ch}:voltage",
            "current": f"em1:{ch}:current",
            "freq": f"em1:{ch}:freq",
        }

    def _em_channel_label(self, ch, suffix):
        friendly = str(Parameters.get("Mode1", "Shelly"))
        name = self.em_channel_names.get(ch)
        if name:
            return f"{friendly} {name} {suffix}"
        return f"{friendly} EM {ch + 1} {suffix}"

    def _unit_exists(self, device_id, unit):
        if device_id not in Devices:
            return False
        device = Devices[device_id]
        return device is not None and unit in device.Units

    def _mark_unit_reconcile(self, device_id, unit):
        self.reconcile_units.add((device_id, unit))
        self.units_dirty = True

    def _mark_unit_reconciled(self, device_id, unit):
        self.reconcile_units.discard((device_id, unit))
        self.units_dirty = bool(self.reconcile_units)

    def _reconciliation_complete(self):
        return all(self._unit_exists(device_id, unit) for device_id, unit in self.reconcile_units)

    def _update_unit(self, device_id, unit, n_value, s_value):
        if not self._unit_exists(device_id, unit):
            return False
        target = Devices[device_id].Units[unit]
        target.nValue = n_value
        target.sValue = s_value
        target.Update(Log=True)
        self.published_values.add((device_id, unit))
        return True

    def _create_unit(self, device_id, unit, name, force=False, **kwargs):
        if self._unit_exists(device_id, unit):
            self._mark_unit_reconciled(device_id, unit)
            return True

        retry_key = (device_id, unit)
        now = time.monotonic()
        if not force and retry_key in self.create_retry_after and now < self.create_retry_after[retry_key]:
            return False

        try:
            Domoticz.Unit(Name=name, DeviceID=device_id, Unit=unit, **kwargs).Create()
        except Exception as e:
            Domoticz.Error(f"Device creation failed for {device_id} unit {unit}: {e}")
            self.create_retry_after[retry_key] = now + 5
            self._mark_unit_reconcile(device_id, unit)
            self.discovery_retry_at = max(self.discovery_retry_at, now + 5)
            return False

        if self._unit_exists(device_id, unit):
            self.create_retry_after.pop(retry_key, None)
            self.published_values.discard((device_id, unit))
            self._mark_unit_reconciled(device_id, unit)
            Domoticz.Log(f"Created {name} ({device_id}, unit {unit})")
            return True

        Domoticz.Error(f"Device creation was not confirmed for {device_id} unit {unit}")
        self.create_retry_after[retry_key] = now + 5
        self._mark_unit_reconcile(device_id, unit)
        self.discovery_retry_at = max(self.discovery_retry_at, now + 5)
        return False

    def _ensure_channel_devices(self, ch, has_temp=False, force=False, restore_output=True):
        cache = self.channel_cache.setdefault(ch, _new_switch_cache())
        for key, value in _new_switch_cache().items():
            cache.setdefault(key, value)
        if has_temp:
            self.channel_has_temp.add(ch)
        self.discovered_channels.add(ch)

        base = self._base_unit(ch)
        ids = self._device_ids(ch)
        self._create_unit(
            ids["switch"], base + UNIT_OFFSET_SWITCH, self._channel_label(ch, "Switch"),
            force=force, Type=244, Subtype=73, Used=1, Switchtype=0,
        )
        self._create_unit(
            ids["energy"], base + UNIT_OFFSET_ENERGY, self._channel_label(ch, "Energy"),
            force=force, Type=243, Subtype=29, Used=1,
        )
        self._create_unit(
            ids["freq"], base + UNIT_OFFSET_FREQUENCY, self._channel_label(ch, "Frequency"),
            force=force, Type=243, Subtype=31, Used=0, Options={"Custom": "1;Hz"},
        )

        wants_temp = has_temp or ch in self.channel_has_temp or self._unit_exists(
            ids["temp"], base + UNIT_OFFSET_TEMPERATURE
        )
        if wants_temp:
            self._create_unit(
                ids["temp"], base + UNIT_OFFSET_TEMPERATURE, self._channel_label(ch, "Temperature"),
                force=force, Type=80, Subtype=5, Used=1,
            )

        energy_key = (ids["energy"], base + UNIT_OFFSET_ENERGY)
        if (
            energy_key not in self.published_values
            and _is_number(cache["power"])
            and _is_number(cache["energy_wh"])
        ):
            self._update_unit(ids["energy"], base + UNIT_OFFSET_ENERGY, 0, f"{cache['power']:.1f};{cache['energy_wh']:.1f}")
        temp_key = (ids["temp"], base + UNIT_OFFSET_TEMPERATURE)
        if wants_temp and temp_key not in self.published_values and _is_number(cache["temp"]):
            self._update_unit(ids["temp"], base + UNIT_OFFSET_TEMPERATURE, 0, str(cache["temp"]))
        switch_key = (ids["switch"], base + UNIT_OFFSET_SWITCH)
        if restore_output and isinstance(cache["output"], bool) and switch_key not in self.published_values:
            is_on = cache["output"]
            self._update_unit(ids["switch"], base + UNIT_OFFSET_SWITCH, 1 if is_on else 0, "On" if is_on else "Off")
        freq_key = (ids["freq"], base + UNIT_OFFSET_FREQUENCY)
        if _is_number(cache["freq"]) and freq_key not in self.published_values:
            self._update_unit(ids["freq"], base + UNIT_OFFSET_FREQUENCY, 0, str(cache["freq"]))

    def _ensure_em_devices(self, ch, force=False):
        cache = self.em_cache.setdefault(ch, _new_em_cache())
        for key, value in _new_em_cache().items():
            cache.setdefault(key, value)
        self.discovered_em_channels.add(ch)

        base = self._em_base_unit(ch)
        ids = self._em_device_ids(ch)
        self._create_unit(
            ids["power"], base + EM_UNIT_OFFSET_POWER, self._em_channel_label(ch, "Energy"),
            force=force, Type=243, Subtype=29, Used=1,
        )
        self._create_unit(
            ids["voltage"], base + EM_UNIT_OFFSET_VOLTAGE, self._em_channel_label(ch, "Voltage"),
            force=force, Type=243, Subtype=31, Used=1, Options={"Custom": "1;V"},
        )
        self._create_unit(
            ids["current"], base + EM_UNIT_OFFSET_CURRENT, self._em_channel_label(ch, "Current"),
            force=force, Type=243, Subtype=31, Used=1, Options={"Custom": "1;A"},
        )
        self._create_unit(
            ids["freq"], base + EM_UNIT_OFFSET_FREQUENCY, self._em_channel_label(ch, "Frequency"),
            force=force, Type=243, Subtype=31, Used=0, Options={"Custom": "1;Hz"},
        )
        power_key = (ids["power"], base + EM_UNIT_OFFSET_POWER)
        if power_key not in self.published_values:
            self._update_em_power(ch)
        voltage_key = (ids["voltage"], base + EM_UNIT_OFFSET_VOLTAGE)
        if _is_number(cache["voltage"]) and voltage_key not in self.published_values:
            self._update_unit(ids["voltage"], base + EM_UNIT_OFFSET_VOLTAGE, 0, f"{cache['voltage']:.1f}")
        current_key = (ids["current"], base + EM_UNIT_OFFSET_CURRENT)
        if _is_number(cache["current"]) and current_key not in self.published_values:
            self._update_unit(ids["current"], base + EM_UNIT_OFFSET_CURRENT, 0, f"{cache['current']:.3f}")
        freq_key = (ids["freq"], base + EM_UNIT_OFFSET_FREQUENCY)
        if _is_number(cache["freq"]) and freq_key not in self.published_values:
            self._update_unit(ids["freq"], base + EM_UNIT_OFFSET_FREQUENCY, 0, str(cache["freq"]))

    # ------------------------------------------------------------------
    # Status processing
    # ------------------------------------------------------------------
    def _process_switch_data(self, ch, data, skip_output=False):
        if not isinstance(data, dict):
            return
        Domoticz.Debug(f"Processing switch:{ch} data: {json.dumps(_redact_sensitive(data))}")
        cache = self.channel_cache.setdefault(ch, _new_switch_cache())
        for key, value in _new_switch_cache().items():
            cache.setdefault(key, value)
        ids = self._device_ids(ch)
        base = self._base_unit(ch)

        power_updated = False
        power = data.get("apower")
        if _is_number(power):
            cache["power"] = abs(power)
            power_updated = True

        energy_updated = False
        aenergy = data.get("aenergy")
        energy_total = aenergy.get("total") if isinstance(aenergy, dict) else None
        if _is_number(energy_total):
            cache["energy_wh"] = energy_total
            energy_updated = True

        frequency_updated = False
        frequency = data.get("freq")
        if _is_number(frequency):
            cache["freq"] = frequency
            frequency_updated = True

        temp_updated = False
        if "temperature" in data:
            temperature = data["temperature"]
            if isinstance(temperature, dict):
                if _is_number(temperature.get("tC")):
                    cache["temp"] = temperature["tC"]
                    temp_updated = True
                elif _is_number(temperature.get("tF")):
                    cache["temp"] = (temperature["tF"] - 32) * 5 / 9
                    temp_updated = True
            elif _is_number(temperature):
                cache["temp"] = temperature
                temp_updated = True

        if isinstance(data.get("output"), bool):
            is_on = data["output"]
            cache["output"] = is_on
            if not skip_output and self._update_unit(
                ids["switch"], base + UNIT_OFFSET_SWITCH, 1 if is_on else 0, "On" if is_on else "Off"
            ):
                Domoticz.Log(f"Switch:{ch} updated: {'On' if is_on else 'Off'}")

        if (power_updated or energy_updated) and _is_number(cache["power"]) and _is_number(cache["energy_wh"]):
            s_value = f"{cache['power']:.1f};{cache['energy_wh']:.1f}"
            if self._update_unit(ids["energy"], base + UNIT_OFFSET_ENERGY, 0, s_value):
                Domoticz.Debug(f"Energy:{ch} updated: {s_value}")

        if frequency_updated and _is_number(cache["freq"]):
            self._update_unit(ids["freq"], base + UNIT_OFFSET_FREQUENCY, 0, str(cache["freq"]))
            Domoticz.Debug(f"Frequency:{ch} updated: {cache['freq']}")

        if temp_updated and _is_number(cache["temp"]):
            self._update_unit(ids["temp"], base + UNIT_OFFSET_TEMPERATURE, 0, str(cache["temp"]))
            Domoticz.Debug(f"Temperature:{ch} updated: {cache['temp']}")

    def _update_em_power(self, ch):
        cache = self.em_cache[ch]
        if not _is_number(cache["act_power"]) or not _is_number(cache["total_act_energy"]):
            return
        ids = self._em_device_ids(ch)
        base = self._em_base_unit(ch)
        s_value = f"{cache['act_power']:.1f};{cache['total_act_energy']:.1f}"
        if self._update_unit(ids["power"], base + EM_UNIT_OFFSET_POWER, 0, s_value):
            Domoticz.Debug(f"EM Power em1:{ch} updated: {s_value}")

    def _process_em1_data(self, ch, data):
        if not isinstance(data, dict):
            return
        Domoticz.Debug(f"Processing em1:{ch} data: {json.dumps(_redact_sensitive(data))}")
        cache = self.em_cache.setdefault(ch, _new_em_cache())
        for key, value in _new_em_cache().items():
            cache.setdefault(key, value)
        ids = self._em_device_ids(ch)
        base = self._em_base_unit(ch)

        updated = set()
        for field in ("act_power", "voltage", "current", "freq"):
            if _is_number(data.get(field)):
                cache[field] = data[field]
                updated.add(field)

        if "act_power" in updated:
            self._update_em_power(ch)
        if "voltage" in updated and _is_number(cache["voltage"]):
            self._update_unit(ids["voltage"], base + EM_UNIT_OFFSET_VOLTAGE, 0, f"{cache['voltage']:.1f}")
            Domoticz.Debug(f"EM Voltage em1:{ch} updated: {cache['voltage']}")
        if "current" in updated and _is_number(cache["current"]):
            self._update_unit(ids["current"], base + EM_UNIT_OFFSET_CURRENT, 0, f"{cache['current']:.3f}")
            Domoticz.Debug(f"EM Current em1:{ch} updated: {cache['current']}")
        if "freq" in updated and _is_number(cache["freq"]):
            self._update_unit(ids["freq"], base + EM_UNIT_OFFSET_FREQUENCY, 0, str(cache["freq"]))
            Domoticz.Debug(f"EM Frequency em1:{ch} updated: {cache['freq']}")

    def _process_em1data(self, ch, data):
        if not isinstance(data, dict):
            return
        Domoticz.Debug(f"Processing em1data:{ch} data: {json.dumps(_redact_sensitive(data))}")
        cache = self.em_cache.setdefault(ch, _new_em_cache())
        for key, value in _new_em_cache().items():
            cache.setdefault(key, value)
        if _is_number(data.get("total_act_energy")):
            cache["total_act_energy"] = data["total_act_energy"]
            self._update_em_power(ch)

    def _process_sys_data(self, data):
        if not isinstance(data, dict):
            return
        uptime = data.get("uptime")
        if _is_number(uptime):
            if self.last_uptime is not None and uptime + 5 < self.last_uptime:
                Domoticz.Log(
                    f"Shelly uptime reset from {int(self.last_uptime)}s to {int(uptime)}s - device reboot/reset detected"
                )
            self.last_uptime = uptime

    # ------------------------------------------------------------------
    # Discovery
    # ------------------------------------------------------------------
    def _extract_channel_names(self, config):
        if not isinstance(config, dict):
            return
        for key, value in config.items():
            if not isinstance(value, dict):
                continue
            match = re.match(r"^switch:(\d+)$", key)
            if match:
                ch = int(match.group(1))
                name = value.get("name")
                if name:
                    self.channel_names[ch] = str(name)
                else:
                    self.channel_names.pop(ch, None)
                continue
            match = re.match(r"^em1:(\d+)$", key)
            if match:
                ch = int(match.group(1))
                name = value.get("name")
                if name:
                    self.em_channel_names[ch] = str(name)
                else:
                    self.em_channel_names.pop(ch, None)

    def _prune_reconcile_units(self, status):
        switch_channels = set()
        em_channels = set()
        for key in status:
            match = re.match(r"^switch:(\d+)$", key)
            if match:
                switch_channels.add(int(match.group(1)))
            match = re.match(r"^em1(?:data)?:(\d+)$", key)
            if match:
                em_channels.add(int(match.group(1)))

        for device_id, unit in list(self.reconcile_units):
            match = re.match(r"^switch:(\d+)(?::|$)", device_id)
            if match:
                if int(match.group(1)) not in switch_channels:
                    self.reconcile_units.discard((device_id, unit))
                continue
            match = re.match(r"^em1:(\d+)(?::|$)", device_id)
            if match:
                if int(match.group(1)) not in em_channels:
                    self.reconcile_units.discard((device_id, unit))
                continue
            self.reconcile_units.discard((device_id, unit))
        self.units_dirty = bool(self.reconcile_units)

    def _should_defer_output(self):
        if not self.is_reconnect:
            return False
        if time.monotonic() - self.reconnect_started >= RECONNECT_GRACE_SECONDS:
            return False
        return self.last_uptime is None or self.last_uptime < RECONNECT_STABLE_UPTIME

    def _discover_channels(self, status):
        if not isinstance(status, dict):
            return False
        self._prune_reconcile_units(status)
        self._process_sys_data(status.get("sys"))
        channels = []
        for key, value in status.items():
            match = re.match(r"^switch:(\d+)$", key)
            if match and isinstance(value, dict):
                channels.append((int(match.group(1)), value))
        self.total_channels = len(channels)
        defer_output = self._should_defer_output()

        for ch, value in channels:
            self._ensure_channel_devices(
                ch, has_temp="temperature" in value, force=True, restore_output=not defer_output
            )
            self._process_switch_data(ch, value, skip_output=defer_output)

        # Initialize perpetual energy counters before publishing EM power values.
        for key, value in status.items():
            match = re.match(r"^em1data:(\d+)$", key)
            if match and isinstance(value, dict):
                ch = int(match.group(1))
                self._ensure_em_devices(ch, force=True)
                self._process_em1data(ch, value)

        for key, value in status.items():
            match = re.match(r"^em1:(\d+)$", key)
            if match and isinstance(value, dict):
                ch = int(match.group(1))
                self._ensure_em_devices(ch, force=True)
                self._process_em1_data(ch, value)

        return not defer_output

    def _start_discovery(self):
        if not self.ws_ready:
            return False
        if self.inflight_commands:
            self.discovery_retry_at = time.monotonic() + 1
            return False
        self.discovery_generation += 1
        self.discovery_src = f"{self.client_id}-discovery-{self.discovery_generation}"
        self.pending_config = None
        self.pending_status = None
        self.discovery_active = True
        self.discovery_started = time.monotonic()
        self.discovery_retry_at = 0.0
        self.discovery_failed = False
        self.names_ready = False
        self.probe_active = False
        self.auth_attempts.pop(10, None)
        self.auth_attempts.pop(11, None)
        config_msg = {"id": 10, "src": self.discovery_src, "method": "Shelly.GetConfig", "params": {}}
        if self._send_ws(config_msg):
            return True
        self._fail_discovery("Could not send Shelly discovery request")
        return False

    def _fail_discovery(self, message, auth_failure=False):
        Domoticz.Error(message)
        self.discovery_active = False
        self.pending_config = None
        self.pending_status = None
        self.ready = False
        self.names_ready = False
        self.probe_active = False
        if auth_failure:
            self.auth = None
            self.auth_nonce_count = 0
            self.auth_attempts = {}
        self.discovery_retry_count += 1
        exponent = min(self.discovery_retry_count - 1, 5)
        base_delay = 30 if auth_failure else 10
        delay = min(base_delay * (2 ** exponent), 300)
        self.discovery_retry_at = time.monotonic() + delay
        self.discovery_failed = self.discovery_retry_count > MAX_DISCOVERY_RETRIES
        if self.discovery_failed:
            Domoticz.Error(f"Shelly discovery retries are backing off for {delay}s")

    def _try_complete_discovery(self):
        if self.pending_status is None:
            return
        if self.pending_config is not None:
            if not isinstance(self.pending_config, dict):
                self._fail_discovery("Shelly.GetConfig returned a non-object result", auth_failure=True)
                return
            self._extract_channel_names(self.pending_config)
            self.names_ready = True
        elif not self.names_ready:
            return

        if not isinstance(self.pending_status, dict):
            self._fail_discovery("Shelly.GetStatus returned a non-object result")
            return

        stable = self._discover_channels(self.pending_status)
        self.pending_config = None
        self.pending_status = None
        self.discovery_active = False
        if stable:
            self.is_reconnect = False
            reconciliation_done = self._reconciliation_complete()
            self.units_dirty = not reconciliation_done
            self.ready = reconciliation_done
            if reconciliation_done:
                self.reconcile_units.clear()
                self.discovery_failed = False
                self.discovery_retry_at = 0.0
                self.discovery_retry_count = 0
            else:
                self._fail_discovery("Shelly device reconciliation incomplete")
            self._flush_pending_commands()
        else:
            self.ready = False

    # ------------------------------------------------------------------
    # Authentication and WebSocket sending
    # ------------------------------------------------------------------
    def _build_auth(self, nonce, nc, realm, cnonce=None):
        if cnonce is None:
            cnonce = secrets.randbits(32)
        nc_text = nc if isinstance(nc, str) else f"{int(nc):08x}"
        password = Parameters.get("Password", "")
        ha1 = hashlib.sha256(f"admin:{realm}:{password}".encode("utf-8")).hexdigest()
        response = hashlib.sha256(
            f"{ha1}:{nonce}:{nc_text}:{cnonce}:auth:{SHA256_HA2}".encode("utf-8")
        ).hexdigest()
        return {
            "realm": realm,
            "username": "admin",
            "nonce": nonce,
            "cnonce": cnonce,
            "nc": nc_text,
            "response": response,
            "algorithm": "SHA-256",
        }

    def _send_ws(self, payload):
        if not self.ws_ready or not self.websocketConn or not self.websocketConn.Connected():
            return False

        outgoing = dict(payload)
        if self.auth and "method" in outgoing:
            if self.auth_nonce_count >= MAX_NONCE_COUNT:
                Domoticz.Error("Shelly nonce limit reached; refreshing authentication")
                self.auth = None
                self.auth_nonce_count = 0
                self.ready = False
                self.discovery_active = False
                self.discovery_retry_at = time.monotonic()
                self.discovery_retry_count = 0
                return False
            self.auth_nonce_count += 1
            nc = f"{self.auth_nonce_count:08x}"
            outgoing["auth"] = self._build_auth(
                self.auth["nonce"], nc, self.auth["realm"], self.auth["cnonce"]
            )

        raw = json.dumps(outgoing)
        Domoticz.Debug(f"WS send ({len(raw)}b): {json.dumps(_redact_sensitive(outgoing))}")
        try:
            self.websocketConn.Send({"Payload": raw, "Mask": secrets.randbits(32)})
        except Exception as e:
            Domoticz.Error(f"WebSocket send failed: {e}")
            return False
        return True

    def _retry_discovery_request(self, request_id):
        if request_id == 0:
            return self._start_discovery()
        if request_id == 10:
            message = {"id": 10, "src": self.discovery_src, "method": "Shelly.GetConfig", "params": {}}
        elif request_id == 11:
            message = {"id": 11, "src": self.discovery_src, "method": "Shelly.GetStatus", "params": {}}
        else:
            return False
        if self._send_ws(message):
            self.discovery_active = True
            if not self.discovery_started:
                self.discovery_started = time.monotonic()
            return True
        return False

    def _drop_command(self, request_id):
        self.inflight_commands.pop(request_id, None)
        self.pending_commands = [command for command in self.pending_commands if command["id"] != request_id]
        self.command_times.pop(request_id, None)
        self.queued_times.pop(request_id, None)
        self.auth_attempts.pop(request_id, None)

    def _valid_discovery_response(self, payload, request_id):
        if request_id == 0:
            if not self.probe_active:
                Domoticz.Debug(f"Ignoring late probe response id={request_id}")
                return False
            expected_source = self.probe_src
        elif request_id in (10, 11):
            if not self.discovery_active:
                Domoticz.Debug(f"Ignoring late discovery response id={request_id}")
                return False
            expected_source = self.discovery_src
        else:
            return True

        if payload.get("dst") != expected_source:
            Domoticz.Debug(f"Ignoring stale or uncorrelated RPC response id={request_id}")
            return False
        return True

    def _handle_auth_challenge(self, payload):
        request_id = payload.get("id")
        if not self._valid_discovery_response(payload, request_id):
            return
        known_command = request_id in self.inflight_commands
        known_discovery = request_id in (10, 11) and self.discovery_active
        known_probe = request_id == 0 and self.probe_active
        if not (known_command or known_discovery or known_probe):
            Domoticz.Debug(f"Ignoring authentication challenge for unknown RPC id={request_id}")
            return
        try:
            error = payload["error"]
            message = error["message"]
            challenge = json.loads(message) if isinstance(message, str) else message
            if not isinstance(challenge, dict):
                raise ValueError("challenge is not an object")
            if str(challenge.get("auth_type", "digest")).lower() != "digest":
                raise ValueError("unsupported auth type")
            if str(challenge.get("algorithm", "SHA-256")).upper() != "SHA-256":
                raise ValueError("unsupported digest algorithm")
            nonce = challenge["nonce"]
            realm = challenge["realm"]
            if nonce is None or not realm:
                raise ValueError("missing nonce or realm")
        except Exception as e:
            Domoticz.Error(f"Failed to parse 401 challenge: {e}")
            self._drop_command(request_id)
            self._fail_discovery("Authentication challenge was invalid", auth_failure=True)
            self._flush_pending_commands()
            return

        attempt = self.auth_attempts.get(request_id, 0) + 1
        self.auth_attempts[request_id] = attempt
        if attempt > MAX_AUTH_RETRIES:
            Domoticz.Error(f"Authentication failed repeatedly for RPC id={request_id}; stopping retries for this request")
            self.auth = None
            self.auth_nonce_count = 0
            self._drop_command(request_id)
            self._fail_discovery("Shelly authentication failed", auth_failure=True)
            self._flush_pending_commands()
            return

        self.auth = {
            "realm": realm,
            "username": "admin",
            "nonce": nonce,
            "cnonce": secrets.randbits(32),
        }
        self.auth_nonce_count = 0
        Domoticz.Debug(f"Auth challenge received for realm '{realm}', RPC id={request_id}")

        if request_id in self.inflight_commands:
            command = self.inflight_commands.pop(request_id)
            self.command_times.pop(request_id, None)
            self.pending_commands.insert(0, command)
            Domoticz.Log(f"Requeued switch command id={request_id} after auth refresh")
            self._flush_pending_commands()
        elif request_id in (0, 10, 11):
            if request_id == 0:
                self.probe_active = False
            if not self._retry_discovery_request(request_id):
                self._fail_discovery(f"Could not retry discovery request id={request_id}")
        else:
            Domoticz.Error(f"Unexpected authentication challenge for RPC id={request_id}")

    def _handle_rpc_error(self, payload):
        error = payload.get("error")
        request_id = payload.get("id")
        if not self._valid_discovery_response(payload, request_id):
            return
        if isinstance(error, dict) and error.get("code") == 401:
            self._handle_auth_challenge(payload)
            return
        if isinstance(error, dict) and error.get("code") == 429:
            Domoticz.Error(f"Shelly request throttled id={request_id}; pausing queued commands")
            self._drop_command(request_id)
            self._fail_discovery("Shelly authentication throttle reached", auth_failure=True)
            self._flush_pending_commands()
            return

        if isinstance(error, dict):
            Domoticz.Error(f"Shelly RPC error id={request_id} code={error.get('code')}: {error.get('message', '')}")
        else:
            Domoticz.Error(f"Shelly RPC error id={request_id}: {error}")
        self.auth_attempts.pop(request_id, None)
        self._drop_command(request_id)
        if request_id in (0, 10, 11):
            self._fail_discovery(f"Discovery request id={request_id} failed")
        self._flush_pending_commands()

    # ------------------------------------------------------------------
    # RPC result and notification handling
    # ------------------------------------------------------------------
    def _handle_result(self, payload):
        request_id = payload["id"]
        if not self._valid_discovery_response(payload, request_id):
            return
        self.auth_attempts.pop(request_id, None)

        if request_id == 0:
            was_probe = self.probe_active
            self.probe_active = False
            if was_probe:
                self._start_discovery()
            else:
                Domoticz.Debug("Ignoring late authentication probe response")
            return

        if request_id == 10:
            if not isinstance(payload["result"], dict):
                self._fail_discovery("Shelly.GetConfig returned a non-object result", auth_failure=True)
                return
            self.pending_config = payload["result"]
            if self.pending_status is None:
                status_msg = {"id": 11, "src": self.discovery_src, "method": "Shelly.GetStatus", "params": {}}
                if not self._send_ws(status_msg):
                    self._fail_discovery("Could not request Shelly status")
            else:
                self._try_complete_discovery()
            return

        if request_id == 11:
            if not isinstance(payload["result"], dict):
                self._fail_discovery("Shelly.GetStatus returned a non-object result")
                return
            self.pending_status = payload["result"]
            self._try_complete_discovery()
            return

        if request_id in self.inflight_commands:
            self.inflight_commands.pop(request_id, None)
            self.command_times.pop(request_id, None)
            self.queued_times.pop(request_id, None)
            Domoticz.Debug(f"Switch command acknowledged (id={request_id})")
            self._flush_pending_commands()

    def _handle_notification(self, payload):
        params = payload.get("params")
        if not isinstance(params, dict):
            return

        if payload.get("method") == "NotifyFullStatus" and self.names_ready:
            stable = self._discover_channels(params)
            self.pending_config = None
            self.pending_status = None
            self.discovery_active = False
            if stable:
                self.is_reconnect = False
                reconciliation_done = self._reconciliation_complete()
                self.units_dirty = not reconciliation_done
                self.ready = reconciliation_done
                if reconciliation_done:
                    self.reconcile_units.clear()
                    self.discovery_failed = False
                    self.discovery_retry_at = 0.0
                    self.discovery_retry_count = 0
                else:
                    self._fail_discovery("Shelly device reconciliation incomplete")
                self._flush_pending_commands()
            else:
                self.ready = False
            return

        defer_output = self._should_defer_output()
        for key, value in params.items():
            if not isinstance(value, dict):
                continue
            if key == "sys":
                self._process_sys_data(value)
                continue

            match = re.match(r"^switch:(\d+)$", key)
            if match:
                ch = int(match.group(1))
                if ch not in self.discovered_channels and not self.names_ready:
                    self.channel_cache.setdefault(ch, _new_switch_cache())
                    if "temperature" in value:
                        self.channel_has_temp.add(ch)
                    self._process_switch_data(ch, value, skip_output=defer_output)
                    continue
                self._ensure_channel_devices(
                    ch, has_temp="temperature" in value, restore_output=not defer_output
                )
                self.total_channels = len(self.discovered_channels)
                self._process_switch_data(ch, value, skip_output=defer_output)
                continue

            match = re.match(r"^em1:(\d+)$", key)
            if match:
                ch = int(match.group(1))
                if ch not in self.discovered_em_channels and not self.names_ready:
                    self.em_cache.setdefault(ch, _new_em_cache())
                    self._process_em1_data(ch, value)
                    continue
                self._ensure_em_devices(ch)
                self._process_em1_data(ch, value)
                continue

            match = re.match(r"^em1data:(\d+)$", key)
            if match:
                ch = int(match.group(1))
                if ch not in self.discovered_em_channels and not self.names_ready:
                    self.em_cache.setdefault(ch, _new_em_cache())
                    self._process_em1data(ch, value)
                    continue
                self._ensure_em_devices(ch)
                self._process_em1data(ch, value)

    # ------------------------------------------------------------------
    # Connection lifecycle
    # ------------------------------------------------------------------
    def _create_websocket(self):
        self.connection_generation += 1
        self.connection_name = f"ShellyWebSocket-{self.client_id}-{self.connection_generation}"
        self.websocketConn = Domoticz.Connection(
            Name=self.connection_name,
            Transport="TCP/IP",
            Protocol="WS",
            Address=Parameters["Address"],
            Port="80",
        )
        self.connection_started = time.monotonic()
        self.ws_ready = False
        self.ready = False
        self.auth = None
        self.auth_nonce_count = 0
        self.auth_attempts = {}
        self.discovery_active = False
        self.probe_active = False
        self.probe_src = ""
        self.discovery_src = ""
        self.discovery_failed = False
        self.discovery_retry_at = 0.0
        self.discovery_retry_count = 0
        self.pending_config = None
        self.pending_status = None
        self.last_uptime = None
        self.last_ping = 0.0
        self.last_pong = 0.0
        self.awaiting_pong = False
        self.websocketConn.Connect()

    def _current_connection(self, Connection):
        return self.websocketConn is not None and Connection.Name == self.connection_name

    def _disconnect_current(self):
        if self.websocketConn:
            try:
                self.websocketConn.Disconnect()
            except Exception as e:
                Domoticz.Debug(f"Error disconnecting WebSocket: {e}")

    def _reconnect(self):
        Domoticz.Log("Reconnecting...")
        self._disconnect_current()
        for request_id in list(self.inflight_commands):
            Domoticz.Error(
                f"Switch command id={request_id} was not acknowledged before reconnect; not replayed"
            )
            self._drop_command(request_id)
        self.inflight_commands = {}
        self.auth = None
        self.auth_nonce_count = 0
        self.auth_attempts = {}
        self.ws_ready = False
        self.ready = False
        self.names_ready = False
        self.last_uptime = None
        self.is_reconnect = True
        self.reconnect_started = time.monotonic()
        self._create_websocket()
        self.reconAgain = 3

    def onStart(self):
        self.client_id = str(uuid.uuid4())
        Domoticz.Log("onStart called")
        if Parameters["Mode6"] != "0":
            Domoticz.Debugging(int(Parameters["Mode6"]))
            DumpConfigToLog()
        Domoticz.Log("Available devices at start: " + str(list(Devices.keys())))
        self.is_reconnect = False
        self._create_websocket()

    def onConnect(self, Connection, Status, Description):
        if not self._current_connection(Connection):
            return True
        if Status == 0:
            Domoticz.Log("Connected to: " + Connection.Address + ":" + Connection.Port)
            self.connection_started = time.monotonic()
            self.reconAgain = 3
            Connection.Send({
                "URL": "/rpc",
                "Headers": {
                    "Host": Parameters["Address"],
                    "Origin": "http://" + Parameters["Address"],
                    "Sec-WebSocket-Key": base64.b64encode(secrets.token_bytes(16)).decode("utf-8"),
                },
            })
        else:
            Domoticz.Error(f"Failed to connect ({Status}) to: {Connection.Address}:{Connection.Port}: {Description}")
            self.ws_ready = False
            self.ready = False
        return True

    def onMessage(self, Connection, Data):
        if not self._current_connection(Connection):
            return
        self.last_pong = time.monotonic()
        self.awaiting_pong = False
        Domoticz.Debug("onMessage called")

        if "Status" in Data:
            if str(Data["Status"]) == "101":
                self.ws_ready = True
                self.last_pong = time.monotonic()
                self.awaiting_pong = False
                Domoticz.Log("WebSocket upgraded")
                if Parameters.get("Password", ""):
                    self.probe_generation += 1
                    self.probe_src = f"{self.client_id}-probe-{self.probe_generation}"
                    self.probe_active = True
                    self.discovery_active = True
                    self.discovery_started = time.monotonic()
                    self.discovery_retry_at = 0.0
                    self.pending_config = None
                    self.pending_status = None
                    self.names_ready = False
                    probe = {"id": 0, "src": self.probe_src, "method": "Shelly.GetStatus", "params": {}}
                    if not self._send_ws(probe):
                        self._fail_discovery("Could not send authentication probe")
                else:
                    self._start_discovery()
            else:
                Domoticz.Error(f"WebSocket upgrade failed: {Data}")
                self.ws_ready = False
                self.ready = False
                try:
                    Connection.Disconnect()
                except Exception:
                    pass
            return

        if "Operation" in Data:
            operation = Data["Operation"]
            if operation == "Ping":
                Connection.Send({"Operation": "Pong", "Payload": "Pong", "Mask": secrets.randbits(32)})
            elif operation == "Pong":
                self.last_pong = time.monotonic()
                Domoticz.Debug("Pong received")
            elif operation == "Close":
                Domoticz.Log("Close received")
                self.ws_ready = False
                self.ready = False
                try:
                    Connection.Disconnect()
                except Exception:
                    pass
            else:
                Domoticz.Debug("WebSocket operation: " + json.dumps(_redact_sensitive(Data)))
            return

        if "Payload" not in Data:
            return
        try:
            payload = json.loads(Data["Payload"])
            if not isinstance(payload, dict):
                Domoticz.Error("Shelly RPC payload is not an object")
                return
            Domoticz.Debug("Received: " + json.dumps(_redact_sensitive(payload)))
            if "error" in payload:
                self._handle_rpc_error(payload)
            elif payload.get("method") in ("NotifyStatus", "NotifyFullStatus"):
                self._handle_notification(payload)
            elif "result" in payload and "id" in payload:
                self._handle_result(payload)
            else:
                Domoticz.Debug("Unhandled Shelly RPC payload: " + json.dumps(_redact_sensitive(payload)))
        except json.JSONDecodeError as e:
            Domoticz.Error("Failed to parse JSON: " + str(e))
        except Exception as e:
            import traceback
            Domoticz.Error("Error processing message: " + str(e))
            Domoticz.Error("Traceback: " + traceback.format_exc())

    def onDisconnect(self, Connection):
        if not self._current_connection(Connection):
            return
        self.ws_ready = False
        self.ready = False
        Domoticz.Log("Shelly device disconnected")

    def _expire_commands(self, now):
        for request_id, sent_at in list(self.command_times.items()):
            if request_id in self.inflight_commands and now - sent_at > COMMAND_TIMEOUT:
                self._drop_command(request_id)
                Domoticz.Error(f"Switch command id={request_id} timed out; not replayed")

        remaining = []
        for command in self.pending_commands:
            request_id = command["id"]
            queued_at = self.queued_times.get(request_id, now)
            if now - queued_at > PENDING_COMMAND_TIMEOUT:
                self.queued_times.pop(request_id, None)
                self.command_times.pop(request_id, None)
                self.auth_attempts.pop(request_id, None)
                Domoticz.Error(f"Queued switch command id={request_id} expired; not sent")
            else:
                remaining.append(command)
        self.pending_commands = remaining
        self._flush_pending_commands()

    def onHeartbeat(self):
        Domoticz.Debug("onHeartbeat called")
        now = time.monotonic()
        self._expire_commands(now)
        connection = self.websocketConn

        if connection and connection.Connecting():
            if now - self.connection_started < CONNECT_TIMEOUT:
                return
            Domoticz.Error("WebSocket connection attempt timed out")
            self._reconnect()
            return

        if self.discovery_active and now - self.discovery_started > DISCOVERY_TIMEOUT:
            self._fail_discovery("Shelly discovery timed out")

        if self.ws_ready and connection and connection.Connected():
            if not self.discovery_active:
                reconnect_due = self.is_reconnect and now - self.reconnect_started >= RECONNECT_GRACE_SECONDS
                retry_due = self.discovery_retry_at and now >= self.discovery_retry_at
                retry_waiting = bool(self.discovery_retry_at and now < self.discovery_retry_at)
                if not retry_waiting:
                    if self.units_dirty:
                        self._start_discovery()
                    elif reconnect_due or retry_due:
                        self._start_discovery()

            if self.awaiting_pong:
                if now - self.last_ping >= PONG_TIMEOUT:
                    Domoticz.Error("No Pong received from Shelly; reconnecting")
                    self._reconnect()
                return
            connection.Send({"Operation": "Ping", "Mask": secrets.randbits(32)})
            self.last_ping = now
            self.awaiting_pong = True
            Domoticz.Debug("Ping sent")
            return

        self.reconAgain -= 1
        if self.reconAgain <= 0:
            self._reconnect()
        else:
            Domoticz.Debug(f"Reconnect in {self.reconAgain} heartbeats.")

    # ------------------------------------------------------------------
    # Commands
    # ------------------------------------------------------------------
    def _flush_pending_commands(self):
        if not self.ready or not self.ws_ready or self.discovery_active or self.inflight_commands or self.units_dirty:
            return
        if not self.pending_commands:
            return
        command = self.pending_commands[0]
        if not self._send_ws(command):
            return
        self.pending_commands.pop(0)
        request_id = command["id"]
        self.inflight_commands[request_id] = command
        self.command_times[request_id] = time.monotonic()
        Domoticz.Log(f"Sent {command['method']} for switch:{command['params'].get('id')} (id={request_id})")

    def onCommand(self, DeviceID, Unit, Command, Level, Hue):
        Domoticz.Log(f"onCommand: DeviceID={DeviceID}, Unit={Unit}, Command='{Command}', Level={Level}")
        match = re.match(r"^switch:(\d+)$", DeviceID or "")
        if not match:
            Domoticz.Error(f"Unsupported Shelly device command for {DeviceID}")
            return

        command = (Command or "").strip().upper()
        if command not in ("ON", "OFF", "TOGGLE"):
            Domoticz.Error(f"Unsupported switch command '{Command}' for {DeviceID}")
            return
        if len(self.pending_commands) + len(self.inflight_commands) >= MAX_PENDING_COMMANDS:
            Domoticz.Error("Too many outstanding Shelly commands; new command rejected")
            return

        ch = int(match.group(1))
        self.next_cmd_id += 1
        if command == "TOGGLE":
            method = "Switch.Toggle"
            params = {"id": ch}
        else:
            method = "Switch.Set"
            params = {"id": ch, "on": command == "ON"}
        rpc_command = {
            "id": self.next_cmd_id,
            "src": self.client_id,
            "method": method,
            "params": params,
        }
        self.pending_commands.append(rpc_command)
        self.queued_times[rpc_command["id"]] = time.monotonic()
        Domoticz.Log(f"Queued switch:{ch} command: {command}")
        self._flush_pending_commands()

    def onDeviceModified(self, DeviceID, Unit):
        Domoticz.Debug(f"onDeviceModified: DeviceID={DeviceID}, Unit={Unit}")

    def onDeviceRemoved(self, DeviceID, Unit):
        self._mark_unit_reconcile(DeviceID, Unit)
        Domoticz.Debug(f"onDeviceRemoved: DeviceID={DeviceID}, Unit={Unit}; reconciliation scheduled")

    def onStop(self):
        self.ws_ready = False
        self.ready = False
        self._disconnect_current()
        Domoticz.Log("onStop called")
        return True


global _plugin
_plugin = BasePlugin()


def onStart():
    global _plugin
    _plugin.onStart()


def onStop():
    global _plugin
    _plugin.onStop()


def onConnect(Connection, Status, Description):
    global _plugin
    _plugin.onConnect(Connection, Status, Description)


def onDisconnect(Connection):
    global _plugin
    _plugin.onDisconnect(Connection)


def onMessage(Connection, Data):
    global _plugin
    _plugin.onMessage(Connection, Data)


def onDeviceModified(DeviceID, Unit):
    global _plugin
    _plugin.onDeviceModified(DeviceID, Unit)


def onDeviceRemoved(DeviceID, Unit):
    global _plugin
    _plugin.onDeviceRemoved(DeviceID, Unit)


def onCommand(DeviceID, Unit, Command, Level, Hue):
    global _plugin
    _plugin.onCommand(DeviceID, Unit, Command, Level, Hue)


def onHeartbeat():
    global _plugin
    _plugin.onHeartbeat()


# Generic helper functions
def DumpConfigToLog():
    for x in Parameters:
        if Parameters[x] != "":
            if x == "Password":
                Domoticz.Debug("'" + x + "':'***HIDDEN***'")
            else:
                Domoticz.Debug(f"'{x}':'{str(Parameters[x])}'")

    Domoticz.Debug(f"Device count: {len(Devices)}")
    for devID in Devices:
        dev = Devices[devID]
        Domoticz.Debug(f"DeviceID: '{devID}' — Units: {len(dev.Units)}")
        for unit in dev.Units:
            u = dev.Units[unit]
            Domoticz.Debug(f"  Unit {unit}: Name='{u.Name}', nValue={u.nValue}, sValue='{u.sValue}'")


def DumpWSResponseToLog(httpDict):
    if isinstance(httpDict, dict):
        safe_dict = _redact_sensitive(httpDict)
        Domoticz.Log("WebSocket Details (" + str(len(safe_dict)) + "):")
        for x in safe_dict:
            if isinstance(safe_dict[x], dict):
                Domoticz.Log("--->'" + x + " (" + str(len(safe_dict[x])) + "):")
                for y in safe_dict[x]:
                    Domoticz.Log("------->'" + y + "':'" + str(safe_dict[x][y]) + "'")
            else:
                Domoticz.Log("--->'" + x + "':'" + str(safe_dict[x]) + "'")
