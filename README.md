# SureSine Inverter Monitor (with simulator)

Poll live data from a **Morningstar SureSine 2** inverter over Modbus, show it
on a web dashboard, and send it commands. The register map comes from
Morningstar's *SureSine 2 Inverter MODBUS Specification v1* (MS-003763).
The repo also includes a **simulator** that answers the same registers and
coils as the real unit, so everything can be tested before the RS-485 wiring
is done. Switching to the real inverter is a `config.json` change.

## Architecture

The inverter exposes its data as scaled 16-bit **Modbus** registers, and an
edge client (the Raspberry Pi) acts as the Modbus *master*: the inverter never
volunteers data, so the client has to ask for it. The poller then fans the
data out three ways: it **stores** it in SQLite, **publishes** it over MQTT,
and **serves** it to the dashboard.

It also works the **other way**, which is *Cloud Control*. The poller
subscribes to an MQTT command topic. When the cloud (or the dashboard) sends a
command, the poller turns it into a Modbus **write**: coils (FC 05) to turn
the inverter on or off, switch the relay, or clear faults, and EEPROM
registers (FC 06) for the battery-protection settings.

```
┌──────────────────────┐  Modbus FC 04 read     ┌──────────────────────────┐  HTTP/JSON  ┌───────────┐
│ SureSine 2           │ <── poll every 3s ─────│ poller/                   │ ─────────── │  Browser   │
│  (RS-485, RTU)       │  16-bit registers ────>│  poller.py (edge gateway) │ /api/live   │  dashboard │
│ or simulator/        │                        │   decode + scale          │ /api/history│  + controls│
│  inverter_sim.py     │ <── FC 05 / FC 06 ─────│        │        │         │ /api/command└───────────┘
│  (Modbus TCP :5020)  │   (commands)           │        ▼        ▼         │
└──────────────────────┘                        │   SQLite DB   MQTT pub/sub │<─> MQTT broker <─> cloud / HA / …
                                                │   (history)  (solar/...)   │   (Mosquitto)   data out + cmd in
                                                └──────────────────────────┘
```

- **`register_map.json`**: the SureSine 2 register map. `registers` are the
  live RAM values (addresses are the spec's *PDU Addr* column, written in hex).
  `controls` are what can be commanded: `switch` and `action` controls are
  coils, and `setting` controls are EEPROM registers.
- **`poller/poller.py`**: the edge gateway. It reads the registers in a few
  contiguous blocks (the SureSine's registers are spread out), applies the
  scaling, then stores, publishes and serves the data. Uses TCP or RS-485
  serial, chosen in `config.json`.
- **`poller/database.py`**: writes every reading to SQLite (`inverter_data.db`).
  If the register map changes, the old table is kept under a new name
  (`readings_old_<time>`) and a fresh one is created.
- **`poller/mqtt_publisher.py`**: publishes readings to MQTT and receives
  commands.
- **`poller/static/index.html`**: the dashboard. It has status (from the
  inverter's LED state), AC power, battery voltage and current, temperatures,
  energy and hours, decoded faults and alarms, the controls, and power and
  battery-voltage charts.
- **`simulator/inverter_sim.py`**: a SureSine 2 300 W / 12 V / 120 V 60 Hz
  stand-in. It models AC loads, a 12 V battery topped up by a solar charger
  during the day, and the low-voltage alarm and disconnect (using the LVD,
  LVR and alarm voltages written to its EEPROM). It also models temperatures,
  kWh counters, the hourmeter and the relay. It answers FC 03/04/05/06/16.
  Simulated time runs at 60× by default.
- **`tools/send_command.py`** and **`tools/mqtt_subscriber.py`**: the "cloud"
  end of MQTT, for sending commands and watching the data.

## What is read (every 3 s)

| Name | PDU addr | Scale | Meaning |
|---|---|---|---|
| `battery_voltage` | 0x0008 | ×0.01 V | Battery voltage |
| `battery_current` | 0x0009 | ×0.01 A | DC current drawn from the battery |
| `ac_voltage` / `ac_current` | 0x000A / 0x000B | ×0.1 V / ×0.01 A | AC output |
| `heatsink_temp` / `internal_temp` | 0x000C / 0x000E | °C (signed) | Temperatures |
| `dip_switch` | 0x000F | bits | DIP switch positions |
| `load_state`, `fault`, `alarm` | 0x0010, 0x0015, 0x0016 | bitfields | Decoded on the dashboard |
| `hourmeter` | 0x0022–23 | h (32-bit) | Hours with AC on |
| `kwh_resettable` / `kwh_total` | 0x0024–25 / 0x0051–52 | ×0.1 kWh (32-bit) | Energy delivered |
| `run_state`, `led_state`, `relay_state` | 0x005C, 0x005D, 0x005F | | AC on/off, LED status 0–7, relay |
| `ac_power` | 0x005E | ×0.1 W | AC instantaneous power |
| `rated_*` | 0x0003–0x0006 | | Model ratings (W, DC V, AC V, Hz) |

The spec's descriptions section also lists `kwh_total` at 0x0025, which
conflicts with its own table. This map follows the table (0x0051–0x0052).
If the dashboard's lifetime kWh looks wrong on the real unit, that's the
register to check.

## Commands (Cloud Control)

| Name | Kind | Modbus | Effect |
|---|---|---|---|
| `inverter_on` | switch | coil 0x0011 on / 0x0010 off (FC 05) | Turn the AC output on (1) or off (0) |
| `relay_closed` | switch | coil 0x0019 (FC 05) | Close (1) or open (0) the auxiliary relay |
| `clear_faults` | action | coil 0x0014 (FC 05) | Clear faults |
| `clear_alarms` | action | coil 0x0015 (FC 05) | Clear alarms |
| `reset_kwh` | action | coil 0x0012 (FC 05) | Reset the resettable kWh counter |
| `low_voltage_disconnect` | setting | EEPROM 0xE003 (FC 06), ×0.01 V | LVD |
| `low_voltage_reconnect` | setting | EEPROM 0xE004 (FC 06), ×0.01 V | LVR |
| `lvd_warning_voltage` | setting | EEPROM 0xE005 (FC 06), ×0.01 V | Low-voltage alarm (beep) |

Setting limits (min/max in `register_map.json`) are for the **12 V** model.
Double them for a 24 V model and quadruple them for 48 V. Out-of-range values
are clamped, and unknown names are ignored. "Restore factory settings" and
"reset control" are deliberately left out.

From the dashboard, the switches and actions send immediately, and the
settings are sent with **Apply settings**. From MQTT (needs a broker):

```bash
python3 tools/send_command.py inverter_on 0             # AC output off
python3 tools/send_command.py clear_faults 1
python3 tools/send_command.py low_voltage_disconnect 11.5
```

### Inverter switches that affect control

**Working setup (tested on the SI-300-12-120-60-B):** mode switch on
**REMOTE (II)**, **DIP 1 ON** (Digital Control), all other DIP switches OFF,
and nothing wired to the REMOTE pins. With that, the dashboard's and MQTT's
On/Off commands control the AC output.

From the SureSine quick-start sheet (MS-003785) and testing on an
SI-300-12-120-60-B. The dashboard's **Inverter setup** card shows all of
them, read from registers 0x000F (DIP) and 0x0050 (mode switch), and warns
when one blocks a control.

| Switch | Setting | Effect on the software |
|---|---|---|
| **DIP 1** | **ON = Digital Control** (needed) | OFF = Switch Control: the on/off commands are answered OK but ignored, in any mode-switch position. |
| DIP 4 | OFF = Custom LVD (default) | ON = presets from DIP 5 (12 V: 10.5 / 11.5 V), and the LVD slider has no effect. |
| DIP 6 | OFF = AC always on (default) | ON = standby: AC turns off by itself when the load is under 8 W. |
| DIP 2 / 8 | alarm sound / Bluetooth | No effect on Modbus. DIP 8 needs a power cycle. |
| DIP 7 | Ethernet write | 700 W models only (Modbus TCP). |
| Mode switch | I = ON, O = OFF, II = REMOTE | II follows the REMOTE pins (open = off, closed = on). |

If a command fails, the dashboard shows the reason the inverter gave (for
example "Modbus exception 2: illegal data address" or "no response"). The
settings sliders stay locked until the inverter's current values have been
read, so **Apply settings** can never write a placeholder value.

**Write test.** To check which writes the real inverter accepts, stop the
poller (only one program can use the serial port), then run:

```bash
venv/bin/python tools/write_test.py           # safe: link check, clear alarms, EEPROM read, LVD written back unchanged
venv/bin/python tools/write_test.py --relay   # also close/open the relay
venv/bin/python tools/write_test.py --ac      # also AC off for 5 s, then on
```

## Data outputs: SQL and MQTT

**SQLite.** Every reading goes to `inverter_data.db`, one column per register:

```bash
sqlite3 inverter_data.db "SELECT MAX(ac_power), MIN(battery_voltage) FROM readings;"
```

**MQTT.** Expects a broker (e.g. Mosquitto) on `127.0.0.1:1883`:

| Topic | Direction | Payload |
|---|---|---|
| `solar/inverter/data` | out | full reading as JSON, every poll |
| `solar/inverter/<name>` | out | each value on its own topic (e.g. `.../battery_voltage`) |
| `solar/inverter/status` | out | `online` / `offline` (retained) |
| `solar/inverter/controls` | out | switch states and settings as JSON (retained) |
| `solar/inverter/cmd` | **in** | `{"inverter_on": 0, ...}`, several commands at once |
| `solar/inverter/cmd/<name>` | **in** | one command; payload is the value |

If no broker is running, the poller keeps working and reconnects
automatically. Set `mqtt.enabled` to `false` to turn MQTT off, or
`mqtt.accept_commands` to `false` to make it publish-only.

## Run it (simulator)

```bash
python3 -m venv venv
venv/bin/pip install -r requirements.txt
venv/bin/python simulator/inverter_sim.py   # terminal 1 - the "inverter"
venv/bin/python poller/poller.py            # terminal 2 - poller + dashboard
```

Then open **http://localhost:8080**.

## Connect the real SureSine 2 (Raspberry Pi)

1. **Wiring:** use a USB-to-RS485 adapter. Connect the adapter's **A** to the
   SureSine's EIA-485 **A** terminal and **B** to **B**, then plug the adapter
   into the Pi. It shows up as `/dev/ttyUSB0` (check with `ls /dev/ttyUSB*`).
   If the poller gets no response, swap A and B. Adapter makers don't all
   label them the same way.
2. **`config.json` → `inverter`:** set `"mode": "serial"`. The `serial` block
   is already set to the spec's fixed settings: 9600 baud, 8 data bits, no
   parity, **2 stop bits**, port `/dev/ttyUSB0`. `device_id` is 1 (the
   SureSine default).
3. **Serial-port permission:** run `sudo usermod -aG dialout $USER`, then log
   out and back in.
4. Stop the simulator and run only `venv/bin/python poller/poller.py`.

Only the 700–2500 W SureSine 2 models have Modbus TCP over Ethernet (port 502,
default IP 192.168.1.253). For those, `"mode": "tcp"` with that host and port
works too.

Notes:

- Poll every 2–5 s. Polling too fast can overload some inverters' interfaces.
- If several devices share one RS-485 bus, each needs a unique Modbus ID.
