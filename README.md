# Domoticz-Shelly-Plugin

Domoticz plugin for Shelly Gen2+ devices with switch and/or EM1 energy metering.

## Supported devices

- Shelly Pro 1PM (1 switch + power metering)
- Shelly Outdoor Plug S Gen3 (1 switch + temperature when reported)
- Shelly Power Strip Gen4 (4 switches)
- Shelly Pro EM-50 (2 EM channels + dry-contact relay)
- Other Shelly Gen2+ devices with `switch` and/or `em1` components

## Features

- Automatically discovers switch and EM channels.
- Switch control with **On**, **Off**, and **Toggle** commands.
- Per-switch consumed-energy sensor (active power in W and total energy in Wh).
- Per-EM-channel power, voltage, current, and frequency sensors.
- Temperature sensor when temperature is reported inside a `switch:<id>` component.
- Uses Shelly channel names for multi-channel device naming.
- Real-time `NotifyStatus` and `NotifyFullStatus` updates.
- SHA-256 digest authentication, including firmware 2.0+ nonce-count handling.
- Reconnect handling with a short output-synchronization grace period.
- Queues unsent commands while disconnected; unacknowledged in-flight commands are not blindly replayed after reconnect.

## Devices created

For each switch channel, the plugin creates:

| Sensor | Type | Description |
|--------|------|-------------|
| Switch | On/Off | Controls the relay output |
| Energy | kWh | Consumed active power (W) and total consumed energy (Wh) |
| Frequency | Custom (Hz) | Mains frequency (created as unused by default) |
| Temperature | Temp | Device temperature, when reported by the switch component |

For each EM channel (for example, Shelly Pro EM-50), the plugin creates:

| Sensor | Type | Description |
|--------|------|-------------|
| Energy | kWh | Active power (W) and total active energy (Wh) |
| Voltage | Custom (V) | Mains voltage |
| Current | Custom (A) | Measured current |
| Frequency | Custom (Hz) | Mains frequency (created as unused by default) |

**Returned/produced energy is not currently mapped.** Shelly exposes separate returned-energy counters (`ret_aenergy` and `total_act_ret_energy`); this plugin does not create a separate returned-energy Domoticz sensor. Changing an existing sensor from “Usage” to “Return” does not make those counters available.

Temperature mapping currently covers temperature data inside `switch:<id>` components. Standalone `temperature:<id>` components are not mapped.

## Installation

```bash
cd /home/user/domoticz/plugins  # replace user with your actual username
git clone https://github.com/lemassykoi/Domoticz-Shelly-Plugin.git
```

Then add the plugin from **Setup > Hardware** and restart only its hardware entry. No additional Python packages are required.

## Configuration

1. In Domoticz, go to **Setup > Hardware**.
2. Add new hardware of type **Shelly Gen2+ Switch**.
3. Set the **IP Address** of the Shelly device.
4. Set a **Friendly Name**, used as the prefix for sensor names.
5. Optionally set the **Shelly Password** if authentication is enabled. The Shelly Gen2+ username is fixed to `admin`.

The plugin connects to port **80** using WebSocket (`/rpc`).

## Reconnect and command behavior

- During the first 30 seconds after a reconnect, switch-output updates are deferred while the device boots. A later full status synchronizes the output state.
- Unsent commands are queued while disconnected and sent after discovery completes. Queued commands expire after 300 seconds rather than being sent stale actions later.
- Commands already sent but not acknowledged when a reconnect occurs are logged as not replayed. This avoids duplicating non-idempotent operations such as `Toggle`.

## Tests

The test suite uses a local fake DomoticzEx/Shelly environment and does not require a device:

```bash
python3 -m unittest discover -s tests -v
```

For a syntax check:

```bash
python3 -m py_compile plugin.py
```

## API references

- [Shelly Gen2+ authentication](https://shelly-api-docs.shelly.cloud/gen2/General/Authentication/)
- [Shelly notifications](https://shelly-api-docs.shelly.cloud/gen2/General/Notifications/)
- [Shelly Switch component](https://shelly-api-docs.shelly.cloud/gen2/ComponentsAndServices/Switch/)
- [Shelly EM1 component](https://shelly-api-docs.shelly.cloud/gen2/ComponentsAndServices/EM1/)
- [Shelly EM1Data component](https://shelly-api-docs.shelly.cloud/gen2/ComponentsAndServices/EM1Data/)
