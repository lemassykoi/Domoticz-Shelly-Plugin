import hashlib
import importlib.util
import json
import sys
import time
import types
import unittest
from pathlib import Path


PLUGIN_PATH = Path(__file__).parents[1] / "plugin.py"


class FakeDevice:
    def __init__(self, device_id):
        self.DeviceID = device_id
        self.Units = {}


class FakeUnit:
    def __init__(self, factory, **kwargs):
        self.factory = factory
        self.__dict__.update(kwargs)
        self.nValue = 0
        self.sValue = ""
        self.updates = []

    def Create(self):
        if self.factory.fail_create:
            return None
        device = self.factory.devices.get(self.DeviceID)
        if device is None:
            device = FakeDevice(self.DeviceID)
            self.factory.devices[self.DeviceID] = device
        device.Units[self.Unit] = self
        return self

    def Update(self, Log=True):
        self.updates.append((self.nValue, self.sValue, Log))


class FakeConnection:
    def __init__(self, **kwargs):
        self.__dict__.update(kwargs)
        self.connected = False
        self.connecting = False
        self.sent = []

    def Connect(self):
        self.connecting = True

    def Connected(self):
        return self.connected

    def Connecting(self):
        return self.connecting

    def Send(self, data):
        self.sent.append(data)

    def Disconnect(self):
        self.connected = False
        self.connecting = False


class FakeDomoticz:
    def __init__(self):
        self.devices = {}
        self.connections = []
        self.logs = []
        self.fail_create = False
        self.module = types.ModuleType("DomoticzEx")
        self.module.Unit = self._unit
        self.module.Connection = self._connection
        self.module.Log = lambda message: self.logs.append(("Log", message))
        self.module.Debug = lambda message: self.logs.append(("Debug", message))
        self.module.Error = lambda message: self.logs.append(("Error", message))
        self.module.Debugging = lambda level: self.logs.append(("Debugging", level))

    def _unit(self, **kwargs):
        return FakeUnit(self, **kwargs)

    def _connection(self, **kwargs):
        connection = FakeConnection(**kwargs)
        self.connections.append(connection)
        return connection


class PluginTest(unittest.TestCase):
    def setUp(self):
        self.fake = FakeDomoticz()
        self.old_domoticz = sys.modules.get("DomoticzEx")
        sys.modules["DomoticzEx"] = self.fake.module
        spec = importlib.util.spec_from_file_location(f"shelly_plugin_test_{id(self)}", PLUGIN_PATH)
        self.plugin = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.plugin)
        self.plugin.Parameters = {
            "Address": "127.0.0.1",
            "Password": "",
            "Mode1": "Shelly",
            "Mode6": "0",
        }
        self.plugin.Devices = self.fake.devices

    def tearDown(self):
        if self.old_domoticz is None:
            sys.modules.pop("DomoticzEx", None)
        else:
            sys.modules["DomoticzEx"] = self.old_domoticz

    def make_plugin(self, password=""):
        self.plugin.Parameters["Password"] = password
        plugin = self.plugin.BasePlugin()
        plugin.client_id = "test-client"
        connection = self.fake._connection(Name="ShellyWebSocket-test", Address="127.0.0.1", Port="80")
        connection.connected = True
        connection.connecting = False
        plugin.websocketConn = connection
        plugin.connection_name = connection.Name
        plugin.ws_ready = True
        plugin.ready = True
        plugin.names_ready = True
        return plugin

    def payloads(self, connection=None):
        connection = connection or self.fake.connections[-1]
        return [json.loads(item["Payload"]) for item in connection.sent if "Payload" in item]

    def test_unauthenticated_start_and_discovery_flow(self):
        plugin = self.plugin.BasePlugin()
        plugin.onStart()
        connection = self.fake.connections[-1]
        connection.connected = True
        connection.connecting = False
        plugin.onConnect(connection, 0, "")
        self.assertEqual(connection.sent[-1]["URL"], "/rpc")
        plugin.onMessage(connection, {"Status": "101"})
        self.assertEqual(self.payloads(connection)[-1]["method"], "Shelly.GetConfig")

        plugin.onMessage(connection, {"Payload": json.dumps({
            "id": 10,
            "dst": plugin.discovery_src,
            "result": {"switch:0": {"name": None}},
        })})
        plugin.onMessage(connection, {"Payload": json.dumps({
            "id": 11,
            "dst": plugin.discovery_src,
            "result": {"sys": {"uptime": 100}, "switch:0": {"output": True}},
        })})
        self.assertTrue(plugin.ready)
        self.assertIn("switch:0", self.fake.devices)

    def test_auth_includes_nc_and_increments_per_request(self):
        plugin = self.make_plugin(password="secret")
        plugin.auth = {"realm": "realm", "username": "admin", "nonce": "nonce", "cnonce": 123}
        plugin.auth_nonce_count = 0

        self.assertTrue(plugin._send_ws({"id": 10, "src": "x", "method": "Shelly.GetConfig", "params": {}}))
        self.assertTrue(plugin._send_ws({"id": 11, "src": "x", "method": "Shelly.GetStatus", "params": {}}))
        first, second = self.payloads()[-2:]
        self.assertEqual(first["auth"]["nc"], "00000001")
        self.assertEqual(second["auth"]["nc"], "00000002")
        ha1 = hashlib.sha256(b"admin:realm:secret").hexdigest()
        expected = hashlib.sha256(
            f"{ha1}:nonce:00000001:123:auth:{self.plugin.SHA256_HA2}".encode()
        ).hexdigest()
        self.assertEqual(first["auth"]["response"], expected)
        self.assertNotEqual(first["auth"]["response"], second["auth"]["response"])
        debug_text = "\n".join(message for level, message in self.fake.logs if level == "Debug")
        self.assertNotIn('"cnonce": 123', debug_text)

    def test_successful_probe_starts_discovery(self):
        plugin = self.make_plugin(password="secret")
        plugin.ready = False
        plugin.names_ready = False
        plugin.discovery_active = True
        plugin.probe_active = True
        plugin.probe_src = "probe-test"
        plugin.discovery_started = time.monotonic()
        plugin.onMessage(plugin.websocketConn, {"Payload": json.dumps({"id": 0, "dst": "probe-test", "result": {}})})
        self.assertTrue(any(item.get("method") == "Shelly.GetConfig" for item in self.payloads()))

    def test_auth_retries_are_bounded(self):
        plugin = self.make_plugin(password="wrong")
        plugin.ready = False
        plugin.names_ready = False
        plugin.discovery_active = True
        plugin.discovery_src = "test-discovery"
        challenge = {
            "id": 10,
            "dst": "test-discovery",
            "error": {
                "code": 401,
                "message": json.dumps({
                    "auth_type": "digest",
                    "nonce": "nonce",
                    "realm": "realm",
                    "algorithm": "SHA-256",
                }),
            },
        }
        for _ in range(3):
            plugin._handle_rpc_error(challenge)
        config_requests = [item for item in self.payloads() if item.get("method") == "Shelly.GetConfig"]
        self.assertEqual(len(config_requests), 2)
        self.assertGreater(plugin.discovery_retry_at, time.monotonic())
        self.assertEqual(plugin.discovery_retry_count, 1)

    def test_non_401_command_error_clears_inflight(self):
        plugin = self.make_plugin()
        plugin.onCommand("switch:0", 1, "ON", 0, None)
        request_id = plugin.next_cmd_id
        self.assertIn(request_id, plugin.inflight_commands)
        plugin._handle_rpc_error({"id": request_id, "error": {"code": -105, "message": "bad id"}})
        self.assertNotIn(request_id, plugin.inflight_commands)
        self.assertEqual(plugin.pending_commands, [])

    def test_offline_command_is_queued_then_sent(self):
        plugin = self.make_plugin()
        plugin.ready = False
        plugin.ws_ready = False
        plugin.websocketConn.connected = False
        plugin.onCommand("switch:0", 1, "ON", 0, None)
        self.assertEqual(len(plugin.pending_commands), 1)
        self.assertEqual(plugin.inflight_commands, {})
        self.assertEqual(self.payloads(), [])

        plugin.ready = True
        plugin.ws_ready = True
        plugin.websocketConn.connected = True
        plugin._flush_pending_commands()
        self.assertEqual(len(plugin.inflight_commands), 1)
        self.assertEqual(self.payloads()[-1]["method"], "Switch.Set")

    def test_toggle_and_unsupported_command(self):
        plugin = self.make_plugin()
        plugin.onCommand("switch:0", 1, "TOGGLE", 0, None)
        self.assertEqual(self.payloads()[-1]["method"], "Switch.Toggle")
        self.assertEqual(self.payloads()[-1]["params"], {"id": 0})
        count = len(plugin.pending_commands) + len(plugin.inflight_commands)
        plugin.onCommand("switch:0", 1, "SET LEVEL", 50, None)
        self.assertEqual(count, len(plugin.pending_commands) + len(plugin.inflight_commands))

    def test_null_em_values_are_ignored(self):
        plugin = self.make_plugin()
        plugin._ensure_em_devices(0, force=True)
        power = self.fake.devices["em1:0:power"].Units[100]
        before = len(power.updates)
        plugin._process_em1_data(0, {"act_power": None, "voltage": None, "current": None, "freq": None})
        self.assertEqual(len(power.updates), before)

        plugin._process_em1data(0, {"total_act_energy": 100})
        plugin._process_em1_data(0, {"act_power": 25, "voltage": 230, "current": 1.2, "freq": 50})
        self.assertEqual(power.sValue, "25.0;100.0")

    def test_partial_switch_energy_waits_for_total(self):
        plugin = self.make_plugin()
        plugin._ensure_channel_devices(0, force=True)
        energy = self.fake.devices["switch:0:energy"].Units[2]
        before = len(energy.updates)
        plugin._process_switch_data(0, {"apower": 12.5})
        self.assertEqual(len(energy.updates), before)
        plugin._process_switch_data(0, {"aenergy": {"total": 100}})
        self.assertEqual(energy.sValue, "12.5;100.0")

    def test_temperature_uses_celsius_and_only_new_temperature_updates(self):
        plugin = self.make_plugin()
        plugin._ensure_channel_devices(0, has_temp=True, force=True)
        temperature = self.fake.devices["switch:0:temp"].Units[4]
        plugin._process_switch_data(0, {"temperature": {"tF": 68}})
        self.assertAlmostEqual(float(temperature.sValue), 20.0)
        before = len(temperature.updates)
        plugin._process_switch_data(0, {"apower": 1, "aenergy": {"total": 2}})
        self.assertEqual(len(temperature.updates), before)
        plugin._process_switch_data(0, {"output": None})
        self.assertEqual(self.fake.devices["switch:0"].Units[1].nValue, 0)

    def test_reconnect_output_is_deferred_then_synchronized(self):
        plugin = self.make_plugin()
        plugin._ensure_channel_devices(0, force=True)
        switch = self.fake.devices["switch:0"].Units[1]
        plugin.is_reconnect = True
        plugin.reconnect_started = time.monotonic()
        stable = plugin._discover_channels({"sys": {"uptime": 0}, "switch:0": {"output": True}})
        self.assertFalse(stable)
        self.assertEqual(switch.nValue, 0)

        plugin.reconnect_started = time.monotonic() - 31
        stable = plugin._discover_channels({"sys": {"uptime": 40}, "switch:0": {"output": True}})
        self.assertTrue(stable)
        self.assertEqual(switch.nValue, 1)

    def test_removed_unit_is_recreated(self):
        plugin = self.make_plugin()
        plugin._ensure_channel_devices(0, force=True)
        del self.fake.devices["switch:0"].Units[1]
        plugin._process_switch_data(0, {"output": True})
        plugin._ensure_channel_devices(0, force=True)
        self.assertIn(1, self.fake.devices["switch:0"].Units)

    def test_em1data_only_discovers_devices(self):
        plugin = self.make_plugin()
        plugin._discover_channels({"em1data:0": {"total_act_energy": 123}})
        self.assertIn("em1:0:power", self.fake.devices)
        self.assertEqual(plugin.em_cache[0]["total_act_energy"], 123)

    def test_unconfirmed_create_is_not_logged_as_success_and_can_retry(self):
        plugin = self.make_plugin()
        self.fake.fail_create = True
        plugin._ensure_channel_devices(0, force=True)
        self.assertNotIn("switch:0", self.fake.devices)
        errors = "\n".join(message for level, message in self.fake.logs if level == "Error")
        self.assertIn("not confirmed", errors)
        self.assertNotIn("Created Shelly Switch", errors)

        self.fake.fail_create = False
        plugin._ensure_channel_devices(0, force=True)
        self.assertIn("switch:0", self.fake.devices)

    def test_authenticated_discovery_creates_devices_and_becomes_ready(self):
        plugin = self.make_plugin(password="secret")
        plugin.ready = False
        plugin.names_ready = False
        plugin.discovery_active = False
        plugin.onMessage(plugin.websocketConn, {"Status": "101"})
        challenge = {
            "id": 0,
            "dst": plugin.probe_src,
            "error": {
                "code": 401,
                "message": json.dumps({
                    "auth_type": "digest",
                    "nonce": "nonce",
                    "realm": "realm",
                    "algorithm": "SHA-256",
                }),
            },
        }
        plugin.onMessage(plugin.websocketConn, {"Payload": json.dumps(challenge)})
        config_request = self.payloads()[-1]
        self.assertEqual(config_request["method"], "Shelly.GetConfig")
        self.assertEqual(config_request["auth"]["nc"], "00000001")

        plugin.onMessage(plugin.websocketConn, {"Payload": json.dumps({
            "id": 10,
            "dst": plugin.discovery_src,
            "result": {"switch:0": {"name": "Relay"}},
        })})
        status_request = self.payloads()[-1]
        self.assertEqual(status_request["method"], "Shelly.GetStatus")
        self.assertEqual(status_request["auth"]["nc"], "00000002")
        plugin.onMessage(plugin.websocketConn, {"Payload": json.dumps({
            "id": 11,
            "dst": plugin.discovery_src,
            "result": {
                "sys": {"uptime": 100},
                "switch:0": {
                    "output": True,
                    "apower": 10,
                    "aenergy": {"total": 100},
                    "temperature": {"tC": 20},
                },
            },
        })})

        self.assertTrue(plugin.ready)
        self.assertIn("switch:0", self.fake.devices)
        self.assertEqual(self.fake.devices["switch:0"].Units[1].nValue, 1)
        self.assertEqual(self.fake.devices["switch:0:energy"].Units[2].sValue, "10.0;100.0")
        self.assertEqual(float(self.fake.devices["switch:0:temp"].Units[4].sValue), 20.0)

    def test_early_notification_then_named_discovery(self):
        plugin = self.make_plugin()
        plugin.ready = False
        plugin.names_ready = False
        plugin.onMessage(plugin.websocketConn, {"Payload": json.dumps({
            "method": "NotifyStatus",
            "params": {"switch:0": {"output": True, "apower": 4, "aenergy": {"total": 8}}},
        })})
        self.assertNotIn("switch:0", self.fake.devices)

        plugin.pending_config = {
            "switch:0": {"name": "Relay"},
            "switch:1": {"name": None},
        }
        plugin.pending_status = {
            "sys": {"uptime": 100},
            "switch:0": {"output": True},
            "switch:1": {"output": False},
        }
        plugin._try_complete_discovery()
        self.assertEqual(self.fake.devices["switch:0"].Units[1].Name, "Shelly Relay Switch")
        self.assertEqual(self.fake.devices["switch:1"].Units[5].Name, "Shelly Plug 2 Switch")
        self.assertEqual(self.fake.devices["switch:0:energy"].Units[2].sValue, "4.0;8.0")

    def test_late_temperature_is_created_with_cached_value(self):
        plugin = self.make_plugin()
        plugin.ready = False
        plugin.names_ready = False
        plugin.onMessage(plugin.websocketConn, {"Payload": json.dumps({
            "method": "NotifyStatus",
            "params": {"switch:0": {"temperature": {"tC": 21}}},
        })})
        self.assertNotIn("switch:0:temp", self.fake.devices)

        plugin.pending_config = {"switch:0": {"name": None}}
        plugin.pending_status = {"sys": {"uptime": 100}, "switch:0": {"output": False}}
        plugin._try_complete_discovery()
        self.assertIn("switch:0:temp", self.fake.devices)
        self.assertEqual(float(self.fake.devices["switch:0:temp"].Units[4].sValue), 21.0)

    def test_notification_output_is_suppressed_only_while_reconnecting(self):
        plugin = self.make_plugin()
        plugin._ensure_channel_devices(0, force=True)
        switch = self.fake.devices["switch:0"].Units[1]
        plugin.is_reconnect = True
        plugin.reconnect_started = time.monotonic()
        plugin.last_uptime = 0
        plugin._handle_notification({
            "method": "NotifyStatus",
            "params": {"switch:0": {"output": True}},
        })
        self.assertEqual(switch.nValue, 0)
        plugin.is_reconnect = False
        plugin._handle_notification({
            "method": "NotifyStatus",
            "params": {"switch:0": {"output": True}},
        })
        self.assertEqual(switch.nValue, 1)

    def test_reconnect_preserves_unsent_commands_but_not_inflight(self):
        plugin = self.make_plugin()
        plugin.onCommand("switch:0", 1, "ON", 0, None)
        inflight_id = plugin.next_cmd_id
        plugin.ready = False
        plugin.onCommand("switch:0", 1, "OFF", 0, None)
        pending_id = plugin.next_cmd_id
        plugin._reconnect()
        self.assertNotIn(inflight_id, plugin.inflight_commands)
        self.assertEqual([command["id"] for command in plugin.pending_commands], [pending_id])
        errors = "\n".join(message for level, message in self.fake.logs if level == "Error")
        self.assertIn("not replayed", errors)

    def test_full_status_notification_reconciles_devices(self):
        plugin = self.make_plugin()
        plugin._handle_notification({
            "method": "NotifyFullStatus",
            "params": {
                "sys": {"uptime": 100},
                "switch:0": {"output": True, "apower": 2, "aenergy": {"total": 3}},
            },
        })
        self.assertIn("switch:0", self.fake.devices)
        self.assertEqual(self.fake.devices["switch:0"].Units[1].nValue, 1)
        self.assertEqual(self.fake.devices["switch:0:energy"].Units[2].sValue, "2.0;3.0")

    def test_discovery_retry_limit_backs_off_and_recovers(self):
        plugin = self.make_plugin()
        plugin.ready = False
        for _ in range(5):
            plugin._fail_discovery("temporary discovery failure")
        self.assertTrue(plugin.discovery_failed)
        self.assertGreater(plugin.discovery_retry_count, self.plugin.MAX_DISCOVERY_RETRIES)
        self.assertGreater(plugin.discovery_retry_at, time.monotonic())

        plugin.discovery_retry_at = time.monotonic() - 1
        plugin.onHeartbeat()
        self.assertFalse(plugin.discovery_failed)
        self.assertTrue(any(item.get("method") == "Shelly.GetConfig" for item in self.payloads()))

    def test_nonce_limit_schedules_unauthenticated_rediscovery(self):
        plugin = self.make_plugin(password="secret")
        plugin.auth = {"realm": "realm", "username": "admin", "nonce": "nonce", "cnonce": 123}
        plugin.auth_nonce_count = self.plugin.MAX_NONCE_COUNT
        self.assertFalse(plugin._send_ws({"id": 10, "src": "x", "method": "Shelly.GetConfig", "params": {}}))
        self.assertIsNone(plugin.auth)
        self.assertFalse(plugin.ready)
        self.assertLessEqual(plugin.discovery_retry_at, time.monotonic())

        plugin.onHeartbeat()
        self.assertEqual(self.payloads()[-1]["method"], "Shelly.GetConfig")
        self.assertNotIn("auth", self.payloads()[-1])

    def test_non_object_status_payloads_are_ignored(self):
        plugin = self.make_plugin()
        plugin._process_switch_data(0, None)
        plugin._process_em1_data(0, None)
        plugin._process_em1data(0, None)
        self.assertEqual(plugin.channel_cache, {})
        self.assertEqual(plugin.em_cache, {})

    def test_pong_watchdog_reconnects_only_after_timeout(self):
        plugin = self.make_plugin()
        connection = plugin.websocketConn
        plugin.awaiting_pong = True
        plugin.last_ping = time.monotonic() - 10
        sent_before = len(connection.sent)
        plugin.onHeartbeat()
        self.assertIs(plugin.websocketConn, connection)
        self.assertEqual(len(connection.sent), sent_before)

        plugin.last_ping = time.monotonic() - 31
        plugin.onHeartbeat()
        self.assertIsNot(plugin.websocketConn, connection)
        self.assertFalse(connection.connected)

    def test_notification_output_resumes_after_reconnect_grace(self):
        plugin = self.make_plugin()
        plugin._ensure_channel_devices(0, force=True)
        switch = self.fake.devices["switch:0"].Units[1]
        plugin.is_reconnect = True
        plugin.reconnect_started = time.monotonic() - 31
        plugin.last_uptime = 0
        plugin._handle_notification({
            "method": "NotifyStatus",
            "params": {"switch:0": {"output": True}},
        })
        self.assertEqual(switch.nValue, 1)

    def test_recreated_units_restore_cached_switch_and_em_values(self):
        plugin = self.make_plugin()
        plugin._ensure_channel_devices(0, force=True)
        plugin._process_switch_data(0, {"output": True, "freq": 50})
        del self.fake.devices["switch:0"].Units[1]
        del self.fake.devices["switch:0:freq"].Units[3]
        plugin._ensure_channel_devices(0, force=True)
        self.assertEqual(self.fake.devices["switch:0"].Units[1].nValue, 1)
        self.assertEqual(self.fake.devices["switch:0:freq"].Units[3].sValue, "50")

        plugin._ensure_em_devices(0, force=True)
        plugin._process_em1_data(0, {"act_power": 10, "voltage": 230, "current": 1.2, "freq": 50})
        plugin._process_em1data(0, {"total_act_energy": 100})
        for device_id, unit in (("em1:0:power", 100), ("em1:0:voltage", 101),
                                ("em1:0:current", 102), ("em1:0:freq", 103)):
            del self.fake.devices[device_id].Units[unit]
        plugin._ensure_em_devices(0, force=True)
        self.assertEqual(self.fake.devices["em1:0:power"].Units[100].sValue, "10.0;100.0")
        self.assertEqual(self.fake.devices["em1:0:voltage"].Units[101].sValue, "230.0")
        self.assertEqual(self.fake.devices["em1:0:current"].Units[102].sValue, "1.200")
        self.assertEqual(self.fake.devices["em1:0:freq"].Units[103].sValue, "50")

    def test_probe_timeout_is_retried(self):
        plugin = self.make_plugin(password="secret")
        plugin.ready = False
        plugin.names_ready = False
        plugin.onMessage(plugin.websocketConn, {"Status": "101"})
        self.assertTrue(plugin.probe_active)
        self.assertTrue(plugin.discovery_active)

        plugin.discovery_started = time.monotonic() - 16
        plugin.onHeartbeat()
        self.assertFalse(plugin.probe_active)
        self.assertGreater(plugin.discovery_retry_at, time.monotonic())

        plugin.discovery_retry_at = time.monotonic() - 1
        plugin.onHeartbeat()
        self.assertTrue(any(item.get("method") == "Shelly.GetConfig" for item in self.payloads()))

    def test_late_discovery_response_is_ignored(self):
        plugin = self.make_plugin()
        plugin.ready = False
        plugin.names_ready = False
        plugin._start_discovery()
        old_source = plugin.discovery_src
        plugin._start_discovery()
        new_source = plugin.discovery_src
        self.assertNotEqual(old_source, new_source)

        plugin._handle_result({"id": 10, "dst": old_source, "result": {"switch:0": {}}})
        self.assertIsNone(plugin.pending_config)
        plugin._handle_result({"id": 10, "dst": new_source, "result": {"switch:0": {}}})
        self.assertIsNotNone(plugin.pending_config)
        self.assertEqual(self.payloads()[-1]["src"], new_source)

    def test_command_burst_is_serialized_and_capped(self):
        plugin = self.make_plugin()
        for index in range(150):
            plugin.onCommand("switch:0", 1, "ON" if index % 2 else "OFF", 0, None)
        self.assertEqual(len(plugin.inflight_commands), 1)
        self.assertEqual(
            len(plugin.pending_commands) + len(plugin.inflight_commands),
            self.plugin.MAX_PENDING_COMMANDS,
        )
        request_id = next(iter(plugin.inflight_commands))
        plugin._handle_result({"id": request_id, "result": {}})
        self.assertEqual(len(plugin.inflight_commands), 1)

    def test_throttled_discovery_recovers_after_backoff(self):
        plugin = self.make_plugin()
        plugin.ready = False
        plugin.discovery_active = True
        plugin.discovery_src = "test-discovery"
        plugin._handle_rpc_error({"id": 10, "dst": "test-discovery", "error": {"code": 429, "message": "throttled"}})
        self.assertGreater(plugin.discovery_retry_at, time.monotonic())
        plugin.discovery_retry_at = time.monotonic() - 1
        plugin.onHeartbeat()
        self.assertTrue(any(item.get("method") == "Shelly.GetConfig" for item in self.payloads()))

    def test_auth_failure_clears_state_for_fresh_challenge(self):
        plugin = self.make_plugin(password="wrong")
        plugin.auth = {"realm": "realm", "username": "admin", "nonce": "old", "cnonce": 1}
        plugin.auth_nonce_count = 4
        plugin.auth_attempts = {10: 3}
        plugin._fail_discovery("authentication failed", auth_failure=True)
        self.assertIsNone(plugin.auth)
        self.assertEqual(plugin.auth_nonce_count, 0)
        self.assertEqual(plugin.auth_attempts, {})

    def test_late_probe_result_does_not_start_discovery(self):
        plugin = self.make_plugin(password="secret")
        plugin.ready = False
        plugin.discovery_active = False
        plugin.probe_active = False
        plugin.onMessage(plugin.websocketConn, {"Payload": json.dumps({"id": 0, "result": {}})})
        self.assertEqual(self.payloads(), [])
        self.assertFalse(plugin.discovery_active)

    def test_device_removal_schedules_reconciliation(self):
        plugin = self.make_plugin()
        plugin._ensure_channel_devices(0, force=True)
        plugin.onDeviceRemoved("switch:0", 1)
        del self.fake.devices["switch:0"].Units[1]
        self.assertTrue(plugin.units_dirty)

        plugin.onHeartbeat()
        self.assertTrue(plugin.units_dirty)
        self.assertTrue(any(item.get("method") == "Shelly.GetConfig" for item in self.payloads()))
        source = plugin.discovery_src
        plugin._handle_result({
            "id": 10,
            "dst": source,
            "result": {"switch:0": {"name": None}},
        })
        plugin._handle_result({
            "id": 11,
            "dst": source,
            "result": {"sys": {"uptime": 100}, "switch:0": {"output": True}},
        })
        self.assertFalse(plugin.units_dirty)
        self.assertTrue(plugin.ready)
        self.assertIn(1, self.fake.devices["switch:0"].Units)

    def test_reconnect_retry_deadline_has_priority(self):
        plugin = self.make_plugin()
        plugin.ready = False
        plugin.is_reconnect = True
        plugin.reconnect_started = time.monotonic() - 31
        plugin.discovery_retry_at = time.monotonic() + 60
        plugin.onHeartbeat()
        self.assertEqual(self.payloads(), [])

        plugin.discovery_retry_at = time.monotonic() - 1
        plugin.onHeartbeat()
        self.assertTrue(any(item.get("method") == "Shelly.GetConfig" for item in self.payloads()))

    def test_command_auth_exhaustion_pauses_queue(self):
        plugin = self.make_plugin(password="secret")
        plugin.onCommand("switch:0", 1, "ON", 0, None)
        first_id = plugin.next_cmd_id
        plugin.onCommand("switch:0", 1, "OFF", 0, None)
        second_id = plugin.next_cmd_id
        plugin.auth_attempts[first_id] = self.plugin.MAX_AUTH_RETRIES
        sent_before = len(self.payloads())
        challenge = {
            "id": first_id,
            "error": {
                "code": 401,
                "message": json.dumps({
                    "auth_type": "digest", "nonce": "nonce", "realm": "realm", "algorithm": "SHA-256",
                }),
            },
        }
        plugin._handle_auth_challenge(challenge)
        self.assertFalse(plugin.ready)
        self.assertIn(second_id, [command["id"] for command in plugin.pending_commands])
        self.assertEqual(len(self.payloads()), sent_before)
        self.assertNotIn(first_id, plugin.auth_attempts)

    def test_429_pauses_command_queue(self):
        plugin = self.make_plugin()
        plugin.onCommand("switch:0", 1, "ON", 0, None)
        first_id = plugin.next_cmd_id
        plugin.onCommand("switch:0", 1, "OFF", 0, None)
        second_id = plugin.next_cmd_id
        sent_before = len(self.payloads())
        plugin._handle_rpc_error({"id": first_id, "error": {"code": 429, "message": "slow down"}})
        self.assertFalse(plugin.ready)
        self.assertIn(second_id, [command["id"] for command in plugin.pending_commands])
        self.assertEqual(len(self.payloads()), sent_before)

    def test_command_timeout_clears_auth_attempts(self):
        plugin = self.make_plugin()
        plugin.onCommand("switch:0", 1, "ON", 0, None)
        request_id = plugin.next_cmd_id
        plugin.auth_attempts[request_id] = 2
        plugin.command_times[request_id] = time.monotonic() - 11
        plugin._expire_commands(time.monotonic())
        self.assertNotIn(request_id, plugin.auth_attempts)
        self.assertNotIn(request_id, plugin.inflight_commands)

    def test_failed_reconciliation_stays_pending(self):
        plugin = self.make_plugin()
        plugin._ensure_channel_devices(0, force=True)
        plugin.onDeviceRemoved("switch:0", 1)
        del self.fake.devices["switch:0"].Units[1]
        self.fake.fail_create = True
        plugin.onHeartbeat()
        source = plugin.discovery_src
        plugin._handle_result({"id": 10, "dst": source, "result": {"switch:0": {}}})
        plugin._handle_result({
            "id": 11, "dst": source, "result": {"sys": {"uptime": 100}, "switch:0": {"output": True}},
        })
        self.assertTrue(plugin.units_dirty)
        self.assertFalse(plugin.ready)
        self.assertNotIn(1, self.fake.devices["switch:0"].Units)
        self.assertGreater(plugin.discovery_retry_at, time.monotonic())

    def test_reconciliation_for_absent_channel_is_cleared(self):
        plugin = self.make_plugin()
        plugin._mark_unit_reconcile("switch:0", 1)
        plugin._discover_channels({"sys": {"uptime": 100}})
        self.assertFalse(plugin.units_dirty)
        self.assertEqual(plugin.reconcile_units, set())

    def test_late_probe_error_is_ignored(self):
        plugin = self.make_plugin(password="secret")
        plugin.ready = False
        plugin.discovery_active = True
        plugin.probe_active = True
        plugin.probe_src = "new-probe"
        plugin.pending_config = {"keep": True}
        plugin.pending_status = {"keep": True}
        plugin._handle_rpc_error({"id": 0, "dst": "old-probe", "error": {"code": 500, "message": "late"}})
        self.assertEqual(plugin.pending_config, {"keep": True})
        self.assertEqual(plugin.pending_status, {"keep": True})
        self.assertTrue(plugin.discovery_active)

    def test_missing_dst_discovery_response_is_ignored(self):
        plugin = self.make_plugin()
        plugin.ready = False
        plugin._start_discovery()
        source = plugin.discovery_src
        plugin._handle_result({"id": 10, "result": {"switch:0": {}}})
        self.assertIsNone(plugin.pending_config)
        plugin._handle_result({"id": 10, "dst": source, "result": {"switch:0": {}}})
        self.assertIsNotNone(plugin.pending_config)

    def test_unit_reconciliation_pauses_command_flush(self):
        plugin = self.make_plugin()
        plugin._mark_unit_reconcile("switch:0", 1)
        plugin.onCommand("switch:0", 1, "ON", 0, None)
        self.assertEqual(len(plugin.pending_commands), 1)
        self.assertEqual(plugin.inflight_commands, {})
        self.assertEqual(self.payloads(), [])


if __name__ == "__main__":
    unittest.main()
