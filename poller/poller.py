"""Inverter poller and dashboard server.

Acts as the "edge gateway" from the API overview document: it is the Modbus
master/client - the inverter never volunteers data, so this process asks for
it on an interval (FC 04, Read Input Registers), applies the scaling factors
from register_map.json to turn raw 16-bit registers into engineering units,
then fans the data out three ways:

  - stores it in SQLite               (database.py  - persistent history)
  - publishes it to an MQTT broker    (mqtt_publisher.py - pub/sub push)
  - serves a live web dashboard + JSON API:
        GET  /              dashboard
        GET  /api/live      latest decoded reading
        GET  /api/history   rolling buffer of decoded readings (from SQLite)
        GET  /api/controls  control definitions + current values
        POST /api/command   {name: value} -> Modbus write (Cloud Control)

The register map is laid out for the Morningstar SureSine 2. Its registers are
scattered (0x0003-0x0027, then 0x0050-0x005F), so they are read in a few
contiguous blocks rather than one big read.

Controls come in three kinds (see register_map.json):
  "switch"  - on/off, written as coils (FC 05), state read from a live register
  "action"  - a one-shot button (clear faults...), written as a coil (FC 05)
  "setting" - an EEPROM holding register, read FC 03 / written FC 06

The Modbus connection is chosen by config.json's inverter.mode:
  "tcp"    -> ModbusTcpClient  (networked inverter, or the simulator)
  "serial" -> ModbusSerialClient (RS-485 via a USB adapter)
so switching to real hardware is a config change, not a code change.

Run:  python3 poller/poller.py
"""

import json
import logging
import threading
import time
from collections import deque
from pathlib import Path

from flask import Flask, jsonify, request, send_from_directory
from pymodbus.client import ModbusSerialClient, ModbusTcpClient

from database import ReadingStore
from mqtt_publisher import MqttPublisher

ROOT = Path(__file__).resolve().parent.parent
CONFIG = json.loads((ROOT / "config.json").read_text())
_MAP = json.loads((ROOT / "register_map.json").read_text())


def addr(value):
    """Register addresses may be written as ints or hex strings ("0x005E")."""
    return int(value, 0) if isinstance(value, str) else int(value)


REGISTER_MAP = _MAP["registers"]
for _r in REGISTER_MAP:
    _r["address"] = addr(_r["address"])
READ_FUNCTION = int(_MAP.get("read_function", 4))

CONTROLS = _MAP.get("controls", [])
for _c in CONTROLS:
    _c.setdefault("kind", "setting")
    if "address" in _c:
        _c["address"] = addr(_c["address"])
    if "coil" in _c:
        _c["coil"] = addr(_c["coil"])
    for _side in ("on", "off"):
        if _side in _c:
            _c[_side]["coil"] = addr(_c[_side]["coil"])
CONTROL_BY_NAME = {c["name"]: c for c in CONTROLS}
SETTINGS = [c for c in CONTROLS if c["kind"] == "setting"]

SETTINGS_REFRESH_SECONDS = 60   # EEPROM settings rarely change; don't re-read every poll


def plan_blocks(regs, max_gap=8, max_len=120):
    """Group registers into contiguous read blocks [(start, count), ...].
    Small gaps (reserved registers) are read through; big gaps start a new block."""
    blocks = []
    for r in sorted(regs, key=lambda r: r["address"]):
        start, end = r["address"], r["address"] + r["words"]
        if blocks and start - blocks[-1][1] <= max_gap and end - blocks[-1][0] <= max_len:
            blocks[-1][1] = max(blocks[-1][1], end)
        else:
            blocks.append([start, end])
    return [(s, e - s) for s, e in blocks]


READ_BLOCKS = plan_blocks(REGISTER_MAP)
SETTING_BLOCKS = plan_blocks(SETTINGS)

# In-memory fallback history, used when the SQLite store is disabled.
history = deque(maxlen=CONFIG["poller"]["history_samples"])
latest = {"connected": False}
settings_latest = {}   # last-read EEPROM setting values
settings_read_at = 0.0
settings_error = None  # why the last EEPROM settings read failed, for the dashboard
lock = threading.Lock()

# One Modbus client is shared by the poll loop (reads) and command handling
# (writes); client_lock serializes access so the two threads never overlap on
# the wire. On RS-485 especially, a transaction must finish before the next.
client = None
client_lock = threading.Lock()

store = None      # ReadingStore, set up in main() if database.enabled
mqtt_pub = None   # MqttPublisher, set up in main()


def build_client():
    """Create the right Modbus client for the configured connection mode."""
    inv = CONFIG["inverter"]
    if inv.get("mode", "tcp") == "serial":
        s = inv["serial"]
        logging.info("Modbus RTU (serial) on %s @ %s baud, %s%s%s",
                     s["port"], s["baudrate"], s["bytesize"], s["parity"], s["stopbits"])
        return ModbusSerialClient(
            port=s["port"], baudrate=s["baudrate"], parity=s["parity"],
            stopbits=s["stopbits"], bytesize=s["bytesize"], timeout=3,
        )
    logging.info("Modbus TCP to %s:%s", inv["host"], inv["port"])
    return ModbusTcpClient(inv["host"], port=inv["port"], timeout=3)


def scale_value(raw, reg):
    if reg.get("signed") and reg["words"] == 1 and raw >= 0x8000:
        raw -= 0x10000
    value = raw * reg["scale"]
    return round(value, 3) if reg["scale"] < 1 else value


def decode(image, regs):
    """Turn {address: raw word} into scaled engineering values for `regs`."""
    out = {}
    for reg in regs:
        a = reg["address"]
        raw = (image[a] << 16) | image[a + 1] if reg["words"] == 2 else image[a]
        out[reg["name"]] = scale_value(raw, reg)
    return out


def read_blocks(c, blocks, function):
    """Read each block and return one {address: raw word} image. Caller holds client_lock."""
    device_id = CONFIG["inverter"]["device_id"]
    reader = c.read_input_registers if function == 4 else c.read_holding_registers
    image = {}
    for start, count in blocks:
        rr = reader(start, count=count, device_id=device_id)
        if rr.isError():
            raise IOError(f"FC{function:02d} read of 0x{start:04X}+{count} failed: {describe_error(rr)}")
        image.update(zip(range(start, start + count), rr.registers))
    return image


def store_reading(sample):
    """Save a good reading to SQLite (if enabled) and the in-memory buffer."""
    if store is not None:
        try:
            store.insert(sample)
        except Exception as exc:
            logging.warning("DB insert failed: %s", exc)
    with lock:
        history.append(sample)
        latest.clear()
        latest.update(sample, connected=True)


def _ensure_client():
    """Return the shared Modbus client, building and connecting it on demand.
    The caller must hold client_lock."""
    global client
    if client is None:
        client = build_client()
    if not client.connected:
        client.connect()
    return client


def _reset_client():
    """Drop the shared client after an error so the next call rebuilds it."""
    global client
    with client_lock:
        if client is not None:
            try:
                client.close()
            except Exception:
                pass
            client = None


def read_settings():
    """Read the EEPROM settings (FC 03) and cache them."""
    global settings_read_at, settings_error
    if not SETTINGS:
        return {}
    try:
        with client_lock:
            image = read_blocks(_ensure_client(), SETTING_BLOCKS, 3)
    except Exception as exc:
        settings_error = describe_error(exc)
        raise
    values = decode(image, SETTINGS)
    with lock:
        settings_latest.clear()
        settings_latest.update(values)
        settings_read_at = time.monotonic()
        settings_error = None
    return values


def control_values():
    """Current value of every switch and setting, for the dashboard and MQTT."""
    with lock:
        values = dict(settings_latest)
        for ctl in CONTROLS:
            if ctl["kind"] == "switch" and ctl["state_register"] in latest:
                values[ctl["name"]] = 1 if latest[ctl["state_register"]] else 0
    return values


MODBUS_EXCEPTIONS = {
    1: "illegal function - the inverter does not accept this function code",
    2: "illegal data address - the inverter does not allow this operation at this address",
    3: "illegal data value - the inverter rejected this value",
    4: "device failure - the inverter could not carry out the command",
    6: "device busy - try again in a moment",
}


def describe_error(result):
    """Turn a pymodbus error response or exception into a readable reason."""
    code = getattr(result, "exception_code", None)
    if code is not None:
        return f"Modbus exception {code}: {MODBUS_EXCEPTIONS.get(code, 'unknown')}"
    text = str(result)
    if "No response" in text or "timeout" in text.lower():
        return "no response from the inverter (timed out)"
    return text


def write_controls(updates):
    """Apply {name: value} commands to the inverter - the "Cloud Control" path.

      switch:  truthy -> write the "on" coil, falsy -> the "off" coil (FC 05)
      action:  truthy -> pulse the action coil (FC 05); falsy is ignored
      setting: number, clamped to min/max, written to EEPROM (FC 06)

    Returns (applied, errors): the commands the inverter accepted, and a
    readable reason for each one that failed."""
    device_id = CONFIG["inverter"]["device_id"]
    applied, errors = {}, {}
    wrote_setting = False
    try:
        with client_lock:
            c = _ensure_client()
            for name, value in updates.items():
                ctl = CONTROL_BY_NAME.get(name)
                if ctl is None:
                    errors[name] = "unknown control"
                    logging.warning("Ignoring unknown control '%s'", name)
                    continue
                try:
                    value = float(value)
                except (TypeError, ValueError):
                    errors[name] = f"value must be a number, got {value!r}"
                    logging.warning("Ignoring non-numeric value for '%s': %r", name, value)
                    continue

                if ctl["kind"] == "setting":
                    value = max(ctl.get("min", 0), min(ctl.get("max", 0xFFFF), value))
                    raw = round(value / ctl["scale"]) & 0xFFFF
                    rr = c.write_register(ctl["address"], raw, device_id=device_id)
                    shown = round(value, 3) if ctl["scale"] < 1 else int(value)
                    wrote_setting = True
                elif ctl["kind"] == "switch":
                    side = ctl["on"] if value else ctl["off"]
                    rr = c.write_coil(side["coil"], bool(side["value"]), device_id=device_id)
                    shown = 1 if value else 0
                elif ctl["kind"] == "action":
                    if not value:
                        continue
                    rr = c.write_coil(ctl["coil"], True, device_id=device_id)
                    shown = 1
                else:
                    logging.warning("Control '%s' has unknown kind '%s'", name, ctl["kind"])
                    continue

                if rr.isError():
                    errors[name] = describe_error(rr)
                    logging.warning("Modbus write failed for '%s': %s", name, errors[name])
                    continue
                applied[name] = shown
                logging.info("control write: %s <- %s", name, shown)
    except Exception as exc:
        for name in updates:
            if name not in applied and name not in errors:
                errors[name] = describe_error(exc)
        logging.warning("Control write failed: %s", exc)
        _reset_client()

    if applied:
        # Read back straight away so the dashboard/MQTT show the new state now,
        # not at the next poll.
        if wrote_setting:
            try:
                read_settings()
            except Exception as exc:
                logging.warning("Settings read-back failed: %s", exc)
        poll_once()
    return applied, errors


def poll_once():
    """Read every live register block once and fan the result out."""
    global settings_read_at
    sample = None
    try:
        with client_lock:
            c = _ensure_client()
            if c.connected:
                sample = decode(read_blocks(c, READ_BLOCKS, READ_FUNCTION), REGISTER_MAP)
                sample["timestamp"] = time.time()
            else:
                logging.warning("Cannot connect to inverter (%s)",
                                CONFIG["inverter"].get("mode", "tcp"))
    except Exception as exc:
        logging.warning("Poll failed: %s", exc)
        _reset_client()

    if not sample:
        with lock:
            latest["connected"] = False
        return

    store_reading(sample)
    if mqtt_pub is not None:
        mqtt_pub.publish(sample)
    if SETTINGS and time.monotonic() - settings_read_at > SETTINGS_REFRESH_SECONDS:
        try:
            read_settings()
        except Exception as exc:
            logging.warning("Settings read failed: %s", exc)
            settings_read_at = time.monotonic()   # don't retry every poll
    if mqtt_pub is not None:
        mqtt_pub.publish_controls(control_values())


def poll_loop():
    interval = CONFIG["poller"]["interval_seconds"]
    while True:
        start = time.monotonic()
        poll_once()
        time.sleep(max(0.1, interval - (time.monotonic() - start)))


app = Flask(__name__, static_folder=str(Path(__file__).parent / "static"))


@app.get("/")
def index():
    return send_from_directory(app.static_folder, "index.html")


@app.get("/api/live")
def api_live():
    with lock:
        return jsonify(latest)


@app.get("/api/history")
def api_history():
    limit = CONFIG["poller"]["history_samples"]
    if store is not None:
        samples = store.recent(limit)
    else:
        with lock:
            samples = list(history)
    return jsonify({
        "interval_seconds": CONFIG["poller"]["interval_seconds"],
        "samples": samples,
    })


@app.get("/api/controls")
def api_controls():
    """Control definitions plus their current values, so the dashboard can
    build the control widgets and show live settings."""
    return jsonify({"controls": CONTROLS, "values": control_values(),
                    "settings_error": settings_error})


@app.post("/api/command")
def api_command():
    """Accept {name: value, ...} and write it to the inverter over Modbus.
    Same path as an MQTT command - the dashboard is just another cloud client."""
    updates = request.get_json(force=True, silent=True)
    if not isinstance(updates, dict):
        return jsonify({"error": "body must be a JSON object of {control: value}"}), 400
    applied, errors = write_controls(updates)
    status = 200 if applied and not errors else 207 if applied else 400
    return jsonify({"applied": applied, "errors": errors, "values": control_values()}), status


def main():
    global store, mqtt_pub
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    logging.info("Register map: %s (%d registers in %d read blocks: %s)",
                 _MAP.get("device", "inverter"), len(REGISTER_MAP), len(READ_BLOCKS),
                 ", ".join(f"0x{s:04X}+{n}" for s, n in READ_BLOCKS))

    if CONFIG.get("database", {}).get("enabled", False):
        db_path = ROOT / CONFIG["database"]["path"]
        store = ReadingStore(db_path, REGISTER_MAP)
        logging.info("History persists to SQLite (%s rows so far)", store.row_count())

    mqtt_pub = MqttPublisher(CONFIG.get("mqtt", {}), command_handler=write_controls)
    mqtt_pub.start()
    if CONTROLS:
        logging.info("Cloud Control enabled: %d controls (%s)",
                     len(CONTROLS), ", ".join(CONTROL_BY_NAME))

    threading.Thread(target=poll_loop, daemon=True).start()

    dash = CONFIG["dashboard"]
    logging.info("Dashboard on http://%s:%s (open http://localhost:%s in your browser)",
                 dash["host"], dash["port"], dash["port"])
    try:
        app.run(host=dash["host"], port=dash["port"], threaded=True)
    finally:
        if mqtt_pub is not None:
            mqtt_pub.stop()


if __name__ == "__main__":
    main()
