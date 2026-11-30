"""Write test for the real inverter: find out which Modbus writes it accepts.

Stop the poller first (Ctrl+C in its terminal) - only one program can use the
RS-485 serial port at a time. Then, from the project folder:

    venv/bin/python tools/write_test.py              # safe tests only
    venv/bin/python tools/write_test.py --relay      # also click the relay closed/open
    venv/bin/python tools/write_test.py --ac         # also turn AC output off for 5 s, then on

The safe tests change nothing on the inverter:
  1. read the run state                        (FC 04 - proves the link works)
  2. "clear alarms" coil 0x0015                (FC 05 - a coil write)
  3. read the LVD/LVR/alarm settings 0xE003    (FC 03 - EEPROM read)
  4. write the LVD setting back unchanged      (FC 06 - EEPROM write, same value)

Each step prints OK or FAILED with the reason the inverter gave.
"""

import json
import sys
import time
from pathlib import Path

from pymodbus.client import ModbusSerialClient, ModbusTcpClient

ROOT = Path(__file__).resolve().parent.parent
INV = json.loads((ROOT / "config.json").read_text())["inverter"]
DEV = INV["device_id"]

REASONS = {
    1: "illegal function - this function code is not supported",
    2: "illegal data address - this address does not accept that operation",
    3: "illegal data value - the value was rejected",
    4: "device failure",
    6: "device busy",
}

RUN_STATE, RELAY_STATE = 0x005C, 0x005F
COIL_OFF, COIL_ON, COIL_CLEAR_ALARMS, COIL_RELAY = 0x0010, 0x0011, 0x0015, 0x0019
EEPROM_LVD = 0xE003


def client():
    if INV.get("mode", "tcp") == "serial":
        s = INV["serial"]
        print(f"Connecting: RS-485 on {s['port']} @ {s['baudrate']} baud {s['bytesize']}{s['parity']}{s['stopbits']}, device id {DEV}")
        return ModbusSerialClient(port=s["port"], baudrate=s["baudrate"], parity=s["parity"],
                                  stopbits=s["stopbits"], bytesize=s["bytesize"], timeout=3)
    print(f"Connecting: Modbus TCP {INV['host']}:{INV['port']}, device id {DEV}")
    return ModbusTcpClient(INV["host"], port=INV["port"], timeout=3)


def step(title, fn):
    """Run one Modbus call and print OK / FAILED with the reason."""
    print(f"\n{title}")
    try:
        rr = fn()
    except Exception as exc:
        print(f"  FAILED: {exc}")
        return None
    if rr.isError():
        code = getattr(rr, "exception_code", None)
        reason = f"Modbus exception {code}: {REASONS.get(code, 'unknown')}" if code else str(rr)
        print(f"  FAILED: {reason}")
        return None
    print("  OK")
    return rr


def read_reg(c, address):
    rr = c.read_input_registers(address, count=1, device_id=DEV)
    return None if rr.isError() else rr.registers[0]


def main():
    args = set(sys.argv[1:])
    c = client()
    if not c.connect():
        sys.exit("Could not open the connection. Is the poller still running? Stop it first (Ctrl+C).")

    rr = step("1. Read run state (FC 04, 0x005C)",
              lambda: c.read_input_registers(RUN_STATE, count=1, device_id=DEV))
    if rr is None:
        sys.exit("\nReading failed, so writes can't be tested. Check wiring and config.json.")
    print(f"  run_state = {rr.registers[0]} ({'AC on' if rr.registers[0] else 'AC off'})")

    step("2. Coil write: clear alarms (FC 05, 0x0015 = ON)",
         lambda: c.write_coil(COIL_CLEAR_ALARMS, True, device_id=DEV))

    rr = step("3. Read EEPROM settings (FC 03, 0xE003-0xE005)",
              lambda: c.read_holding_registers(EEPROM_LVD, count=3, device_id=DEV))
    if rr is not None:
        lvd, lvr, alarm = rr.registers
        print(f"  LVD = {lvd / 100:.2f} V, LVR = {lvr / 100:.2f} V, alarm = {alarm / 100:.2f} V")
        step(f"4. EEPROM write: LVD back to its current value {lvd / 100:.2f} V (FC 06, 0xE003)",
             lambda: c.write_register(EEPROM_LVD, lvd, device_id=DEV))
    else:
        print("\n4. EEPROM write skipped (the current value couldn't be read, so nothing safe to write back)")

    if "--relay" in args:
        if step("5a. Relay close (FC 05, 0x0019 = ON)", lambda: c.write_coil(COIL_RELAY, True, device_id=DEV)):
            time.sleep(1)
            print(f"  relay_state = {read_reg(c, RELAY_STATE)}")
        if step("5b. Relay open (FC 05, 0x0019 = OFF)", lambda: c.write_coil(COIL_RELAY, False, device_id=DEV)):
            time.sleep(1)
            print(f"  relay_state = {read_reg(c, RELAY_STATE)}")

    if "--ac" in args:
        if step("6a. AC output OFF (FC 05, 0x0010 = ON)", lambda: c.write_coil(COIL_OFF, True, device_id=DEV)):
            time.sleep(5)
            print(f"  run_state after 5 s = {read_reg(c, RUN_STATE)} (expect 0)")
        if step("6b. AC output ON (FC 05, 0x0011 = ON)", lambda: c.write_coil(COIL_ON, True, device_id=DEV)):
            time.sleep(5)
            print(f"  run_state after 5 s = {read_reg(c, RUN_STATE)} (expect 1)")

    c.close()
    print("\nDone. Send a photo of this output if anything says FAILED.")


if __name__ == "__main__":
    main()
