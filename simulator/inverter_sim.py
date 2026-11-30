"""Morningstar SureSine 2 inverter simulator.

Stands in for a real SureSine 2 by answering the same Modbus registers and
coils its MODBUS specification (MS-003763) defines, so the poller can be
developed and demonstrated before the RS-485 wiring is done. The real unit
speaks Modbus RTU over RS-485; this simulator speaks Modbus TCP, which carries
the identical request/response PDUs - only the framing differs - so switching
to the real inverter is a config.json change.

Supported function codes (as on the real unit):
  FC 03 / FC 04  read RAM registers (0x0000-0x005F); FC 03 also reads the
                 EEPROM settings (0xE000-0xE14F)
  FC 05          write single coil: turn inverter off/on, reset kWh, reset
                 hourmeter, clear faults/alarms, restore defaults, relay
  FC 06 / FC 16  write EEPROM settings (only the ones the spec marks writable)

The model simulates a 300 W / 12 V / 120 V 60 Hz SureSine running AC loads
from a 12 V battery that a solar charger tops up during the day:
  - AC loads (base load + appliances switching on and off),
  - battery voltage that follows state of charge, load current and charging,
  - DC input current = AC power / efficiency + idle draw,
  - low-voltage alarm and low-voltage disconnect/reconnect using the LVD, LVR
    and alarm voltages from the EEPROM settings (so writing them matters),
  - heatsink and internal temperatures that track load,
  - kWh counters and the AC-on hourmeter, LED state, run state, relay.

Run:  python3 simulator/inverter_sim.py
"""

import json
import logging
import math
import random
import socketserver
import struct
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CONFIG = json.loads((ROOT / "config.json").read_text())["simulator"]
_MAP = json.loads((ROOT / "register_map.json").read_text())


def addr(value):
    return int(value, 0) if isinstance(value, str) else int(value)


REGISTER_MAP = _MAP["registers"]
for _r in REGISTER_MAP:
    _r["address"] = addr(_r["address"])

RAM_BASE, RAM_SIZE = 0x0000, 0x0060
EEPROM_BASE, EEPROM_SIZE = 0xE000, 0x0150

# EEPROM addresses (from the spec's EEPROM table)
E_LVD_WARN_TIME, E_LVD, E_LVR, E_LVD_ALARM = 0xE002, 0xE003, 0xE004, 0xE005
E_HVD_WARN_TIME, E_HVD, E_HVR, E_HVD_ALARM = 0xE007, 0xE008, 0xE009, 0xE00A
E_START_LVD, E_START_HVD = 0xE00C, 0xE00D
E_RELAY_DELAY, E_RELAY_OPEN, E_RELAY_CLOSE = 0xE031, 0xE032, 0xE033
E_MODBUS_ID = 0xE117
# Writable per the spec ("Write Allowed = yes")
EEPROM_WRITABLE = {0xE002, 0xE003, 0xE004, 0xE005, 0xE00C, 0xE00D,
                   0xE02D, 0xE02E, 0xE031, 0xE032, 0xE033, 0xE03B, 0xE117}
EEPROM_DEFAULTS = {  # 12 V model
    E_LVD_WARN_TIME: 30, E_LVD: 1150, E_LVR: 1260, E_LVD_ALARM: 1180,
    E_HVD_WARN_TIME: 30, E_HVD: 1550, E_HVR: 1450, E_HVD_ALARM: 1500,
    E_START_LVD: 1050, E_START_HVD: 1600,
    E_RELAY_DELAY: 10, E_RELAY_OPEN: 1150, E_RELAY_CLOSE: 1280,
    0xE03B: 502, E_MODBUS_ID: 1,
}

# Coils (from the spec's Write Single Coil table)
C_OFF, C_ON, C_RESET_KWH, C_RESET_HOURS = 0x0010, 0x0011, 0x0012, 0x0013
C_CLEAR_FAULTS, C_CLEAR_ALARMS, C_FACTORY, C_RELAY, C_RESET_CONTROL = 0x0014, 0x0015, 0x0016, 0x0019, 0x00FF

# Bit positions (from the spec's bitfield tables)
LS_MANUAL_ON, LS_FAULT_OFF, LS_OVERLOAD, LS_LVD, LS_COMM_OFF, LS_COMM_ON = 0, 4, 9, 12, 14, 15
FAULT_AC_OVERCURRENT, FAULT_LVD = 1, 4
ALARM_LVD, ALARM_HEATSINK_HOT = 5, 8
LED_OFF, LED_AC_OFF, LED_AC_ON, LED_LVD_WARNING, LED_LVD, LED_FAULT = 0, 1, 2, 4, 5, 7

EFFICIENCY = 0.88
IDLE_CURRENT_A = 0.45
BATTERY_R_OHM = 0.015


class SureSineModel:
    """Produces a coherent set of SureSine readings and reacts to commands."""

    def __init__(self, cfg, eeprom):
        self.rated_w = cfg["rated_power_w"]
        self.ac_nominal_v = cfg["ac_voltage"]
        self.hz = cfg["frequency_hz"]
        self.capacity_ah = cfg["battery_capacity_ah"]
        self.charger_a = cfg["solar_charger_amps"]
        self.time_speed = cfg["time_speed"]
        self.sim_seconds = cfg["start_hour"] * 3600
        self.eeprom = eeprom
        self.last_tick = time.monotonic()

        self.soc = 80.0
        self.run_on = True          # commanded on/off
        self.lvd_tripped = False
        self.below_warn_since = None
        self.fault = 0
        self.alarm = 0
        self.load_state_cmd = 1 << LS_MANUAL_ON
        self.relay_closed = False
        self.heatsink_c = 28.0
        self.internal_c = 26.0
        self.appliance_w = 0.0
        self.appliance_until = 0.0
        self.kwh_total_wh = 184_300.0
        self.kwh_resettable_wh = 12_600.0
        self.hour_seconds = 1_316 * 3600.0
        self.battery_v = 12.6

    # --- commands (coils) ----------------------------------------------------
    def coil(self, address, value):
        """Apply a coil write. Returns False for an address the unit doesn't have."""
        if address == C_OFF and value:
            self.run_on = False
            self.load_state_cmd = 1 << LS_COMM_OFF
        elif address == C_ON and value:
            self.run_on = True
            self.load_state_cmd = 1 << LS_COMM_ON
        elif address == C_RESET_KWH and value:
            self.kwh_resettable_wh = 0.0
        elif address == C_RESET_HOURS and value:
            self.hour_seconds = 0.0
        elif address == C_CLEAR_FAULTS and value:
            self.fault = 0
            self.lvd_tripped = False
        elif address == C_CLEAR_ALARMS and value:
            self.alarm = 0
        elif address == C_FACTORY and value:
            self.eeprom.load(EEPROM_DEFAULTS)
        elif address == C_RELAY:
            self.relay_closed = bool(value)
        elif address == C_RESET_CONTROL:
            pass
        else:
            return False
        return True

    # --- simulation ----------------------------------------------------------
    def hour_of_day(self):
        return (self.sim_seconds % 86400) / 3600

    def _ac_load(self, dt_sim):
        if self.sim_seconds >= self.appliance_until and random.random() < 0.003 * dt_sim:
            # Something plugs in (laptop, fridge compressor, fan, TV...) for 3-25 sim minutes.
            self.appliance_w = random.choice([45, 60, 90, 120, 180])
            self.appliance_until = self.sim_seconds + random.uniform(180, 1500)
        if self.sim_seconds >= self.appliance_until:
            self.appliance_w = 0.0
        hour = self.hour_of_day()
        base = 25 + 20 * math.exp(-((hour - 20) ** 2) / 6)   # a bit more in the evening
        return base + self.appliance_w + random.uniform(-3, 3)

    def _charger_amps(self):
        hour = self.hour_of_day()
        if not 6.5 < hour < 19.5:
            return 0.0
        return self.charger_a * math.sin(math.pi * (hour - 6.5) / 13) * random.uniform(0.85, 1.0)

    def tick(self):
        now = time.monotonic()
        dt_sim = (now - self.last_tick) * self.time_speed
        self.last_tick = now
        self.sim_seconds += dt_sim
        dt_h = dt_sim / 3600

        lvd = self.eeprom.volts(E_LVD)
        lvr = self.eeprom.volts(E_LVR)
        lvd_alarm = self.eeprom.volts(E_LVD_ALARM)
        warn_time = self.eeprom.get(E_LVD_WARN_TIME)

        # Low-voltage reconnect once the battery has recovered.
        if self.lvd_tripped and self.battery_v >= lvr:
            self.lvd_tripped = False
            self.fault &= ~(1 << FAULT_LVD)

        ac_on = self.run_on and not self.lvd_tripped and self.fault == 0
        load_w = self._ac_load(dt_sim)
        ac_w = min(load_w, self.rated_w * 1.1) if ac_on else 0.0
        dc_a = (ac_w / EFFICIENCY / max(self.battery_v, 1) + IDLE_CURRENT_A) if self.run_on else 0.0
        charge_a = self._charger_amps()

        # Battery: lead-acid-ish open-circuit voltage from SOC, sag under load,
        # lift while charging.
        self.soc += (charge_a - dc_a) * dt_h / self.capacity_ah * 100
        self.soc = max(0.0, min(100.0, self.soc))
        ocv = 11.6 + 1.2 * (self.soc / 100)
        lift = 0.035 * charge_a if self.soc < 99 else 0.6 * min(1.0, charge_a / 5)
        self.battery_v = ocv - BATTERY_R_OHM * dc_a + lift + random.uniform(-0.01, 0.01)

        # Low-voltage alarm, then disconnect after the warning delay.
        if self.battery_v < lvd_alarm:
            self.alarm |= 1 << ALARM_LVD
        else:
            self.alarm &= ~(1 << ALARM_LVD)
        if ac_on and self.battery_v < lvd:
            if self.below_warn_since is None:
                self.below_warn_since = self.sim_seconds
            elif self.sim_seconds - self.below_warn_since >= warn_time:
                self.lvd_tripped = True
                self.fault |= 1 << FAULT_LVD
                logging.info("LVD: battery %.2f V < %.2f V - AC output disconnected", self.battery_v, lvd)
        else:
            self.below_warn_since = None

        # Temperatures relax toward ambient + a load-dependent rise.
        load_frac = ac_w / self.rated_w
        self.heatsink_c += (26 + 40 * load_frac - self.heatsink_c) * min(1.0, 0.002 * dt_sim)
        self.internal_c += (25 + 18 * load_frac - self.internal_c) * min(1.0, 0.0015 * dt_sim)
        if self.heatsink_c > 90:
            self.alarm |= 1 << ALARM_HEATSINK_HOT

        if ac_on:
            self.kwh_total_wh += ac_w * dt_h
            self.kwh_resettable_wh += ac_w * dt_h
            self.hour_seconds += dt_sim

        ac_v = self.ac_nominal_v + random.uniform(-0.6, 0.6) if ac_on else 0.0
        if self.fault:
            led = LED_FAULT if not self.lvd_tripped else LED_LVD
        elif not ac_on:
            led = LED_AC_OFF
        elif self.alarm & (1 << ALARM_LVD):
            led = LED_LVD_WARNING
        else:
            led = LED_AC_ON

        load_state = self.load_state_cmd
        if self.lvd_tripped:
            load_state |= (1 << LS_LVD) | (1 << LS_FAULT_OFF)

        return {
            "rated_power": self.rated_w,
            "rated_dc_voltage": 12.0,
            "rated_ac_voltage": self.ac_nominal_v,
            "rated_frequency": self.hz,
            "remote_switch": 0,
            "battery_voltage": self.battery_v,
            "battery_current": dc_a,
            "ac_voltage": ac_v,
            "ac_current": ac_w / ac_v if ac_v else 0.0,
            "heatsink_temp": self.heatsink_c,
            "internal_temp": self.internal_c,
            "dip_switch": 1,   # DIP 1 ON = Modbus on/off control enabled
            "load_state": load_state,
            "heatsink_temp_status": 1 if self.heatsink_c > 90 else 0,
            "internal_temp_status": 0,
            "fault": self.fault,
            "alarm": self.alarm,
            "hourmeter": self.hour_seconds / 3600,
            "kwh_resettable": self.kwh_resettable_wh / 1000,
            "ac_mode_switch": 1,
            "kwh_total": self.kwh_total_wh / 1000,
            "run_state": 1 if ac_on else 0,
            "led_state": led,
            "ac_power": ac_w,
            "relay_state": 1 if self.relay_closed else 0,
            # extra, for the console log only
            "_charge_a": charge_a,
            "_soc": self.soc,
        }


def encode_ram(readings):
    """Encode scaled readings into the RAM register image, per register_map.json."""
    regs = [0] * RAM_SIZE
    regs[0x0030] = 1   # Modbus_ID (read only)
    for reg in REGISTER_MAP:
        raw = round(readings.get(reg["name"], 0) / reg["scale"])
        a = reg["address"]
        if reg["words"] == 2:
            raw = max(0, min(0xFFFFFFFF, raw))
            regs[a], regs[a + 1] = (raw >> 16) & 0xFFFF, raw & 0xFFFF
        elif reg["signed"]:
            regs[a] = max(-32768, min(32767, raw)) & 0xFFFF
        else:
            regs[a] = max(0, min(0xFFFF, raw))
    return regs


class RegisterBank:
    """Thread-safe register image at a base address."""

    def __init__(self, base, size):
        self.base = base
        self._regs = [0] * size
        self._lock = threading.Lock()

    def contains(self, address, count):
        return self.base <= address and address + count <= self.base + len(self._regs)

    def write_all(self, regs):
        with self._lock:
            self._regs = list(regs)

    def load(self, values):
        with self._lock:
            for a, v in values.items():
                self._regs[a - self.base] = v & 0xFFFF

    def write(self, address, values):
        with self._lock:
            for i, v in enumerate(values):
                self._regs[address - self.base + i] = v & 0xFFFF

    def read(self, address, count):
        with self._lock:
            return self._regs[address - self.base:address - self.base + count]

    def get(self, address):
        return self.read(address, 1)[0]

    def volts(self, address):
        return self.get(address) * 0.01


RAM = RegisterBank(RAM_BASE, RAM_SIZE)
EEPROM = RegisterBank(EEPROM_BASE, EEPROM_SIZE)
EEPROM.load(EEPROM_DEFAULTS)
MODEL = None   # set in main()
MODEL_LOCK = threading.Lock()

ILLEGAL_FUNCTION, ILLEGAL_DATA_ADDRESS, ILLEGAL_DATA_VALUE = 0x01, 0x02, 0x03
EEPROM_NAMES = {E_LVD: "LVD", E_LVR: "LVR", E_LVD_ALARM: "LVD alarm", E_LVD_WARN_TIME: "LVD warn time",
                E_START_LVD: "start LVD", E_START_HVD: "start HVD", E_RELAY_OPEN: "relay open V",
                E_RELAY_CLOSE: "relay close V", E_RELAY_DELAY: "relay delay"}
COIL_NAMES = {C_OFF: "turn off", C_ON: "turn on", C_RESET_KWH: "reset kWh", C_RESET_HOURS: "reset hours",
              C_CLEAR_FAULTS: "clear faults", C_CLEAR_ALARMS: "clear alarms", C_FACTORY: "factory defaults",
              C_RELAY: "relay", C_RESET_CONTROL: "reset control"}


class ModbusTCPHandler(socketserver.BaseRequestHandler):
    """Answers Modbus TCP requests with the SureSine's register/coil layout."""

    def handle(self):
        while True:
            header = self._recv_exact(7)
            if header is None:
                return
            transaction_id, protocol_id, length, unit_id = struct.unpack(">HHHB", header)
            pdu = self._recv_exact(length - 1)
            if pdu is None or protocol_id != 0:
                return
            response = self._dispatch(pdu)
            mbap = struct.pack(">HHHB", transaction_id, 0, len(response) + 1, unit_id)
            try:
                self.request.sendall(mbap + response)
            except OSError:
                return

    @staticmethod
    def _error(fc, code):
        return struct.pack(">BB", fc | 0x80, code)

    def _dispatch(self, pdu):
        fc = pdu[0]
        # FC 03/04: read registers (RAM via either; EEPROM via FC 03)
        if fc in (0x03, 0x04) and len(pdu) == 5:
            address, count = struct.unpack(">HH", pdu[1:5])
            if not 1 <= count <= 125:
                return self._error(fc, ILLEGAL_DATA_VALUE)
            bank = RAM if RAM.contains(address, count) else EEPROM if EEPROM.contains(address, count) else None
            if bank is None:
                return self._error(fc, ILLEGAL_DATA_ADDRESS)
            regs = bank.read(address, count)
            return struct.pack(">BB", fc, count * 2) + struct.pack(f">{count}H", *regs)
        # FC 05: write single coil (commands)
        if fc == 0x05 and len(pdu) == 5:
            address, value = struct.unpack(">HH", pdu[1:5])
            if value not in (0x0000, 0xFF00):
                return self._error(fc, ILLEGAL_DATA_VALUE)
            with MODEL_LOCK:
                ok = MODEL.coil(address, value == 0xFF00)
                if ok:
                    RAM.write_all(encode_ram(MODEL.tick()))   # reflect the command right away
            if not ok:
                return self._error(fc, ILLEGAL_DATA_ADDRESS)
            logging.info("coil 0x%04X (%s) <- %s", address, COIL_NAMES.get(address, "?"),
                         "ON" if value else "OFF")
            return pdu  # FC 05 echoes the request
        # FC 06: write single EEPROM register
        if fc == 0x06 and len(pdu) == 5:
            address, value = struct.unpack(">HH", pdu[1:5])
            if address not in EEPROM_WRITABLE:
                return self._error(fc, ILLEGAL_DATA_ADDRESS)
            EEPROM.write(address, [value])
            self._log_eeprom(address, [value])
            return pdu
        # FC 16: write multiple EEPROM registers
        if fc == 0x10 and len(pdu) >= 6:
            address, count, byte_count = struct.unpack(">HHB", pdu[1:6])
            if byte_count != count * 2 or len(pdu) != 6 + byte_count or not 1 <= count <= 123:
                return self._error(fc, ILLEGAL_DATA_VALUE)
            if not all(a in EEPROM_WRITABLE for a in range(address, address + count)):
                return self._error(fc, ILLEGAL_DATA_ADDRESS)
            values = list(struct.unpack(f">{count}H", pdu[6:6 + byte_count]))
            EEPROM.write(address, values)
            self._log_eeprom(address, values)
            return struct.pack(">BHH", fc, address, count)
        return self._error(fc, ILLEGAL_FUNCTION)

    @staticmethod
    def _log_eeprom(address, values):
        for i, v in enumerate(values):
            a = address + i
            logging.info("EEPROM 0x%04X (%s) <- %s", a, EEPROM_NAMES.get(a, "?"), v)

    def _recv_exact(self, n):
        data = b""
        while len(data) < n:
            try:
                chunk = self.request.recv(n - len(data))
            except OSError:
                return None
            if not chunk:
                return None
            data += chunk
        return data


class ThreadingTCPServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


def updater(period=1.0):
    while True:
        with MODEL_LOCK:
            r = MODEL.tick()
            hour = MODEL.hour_of_day()
        RAM.write_all(encode_ram(r))
        logging.info(
            "sim %02d:%02d  AC %s %3.0fW  batt %5.2fV %5.1fA  charger %4.1fA  SOC %3.0f%%  heatsink %2.0fC%s",
            int(hour), int(hour * 60) % 60, "ON " if r["run_state"] else "OFF", r["ac_power"],
            r["battery_voltage"], r["battery_current"], r["_charge_a"], r["_soc"], r["heatsink_temp"],
            "  FAULT" if r["fault"] else "",
        )
        time.sleep(period)


def main():
    global MODEL
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    MODEL = SureSineModel(CONFIG, EEPROM)
    RAM.write_all(encode_ram(MODEL.tick()))
    threading.Thread(target=updater, daemon=True).start()

    address = (CONFIG["listen_host"], CONFIG["listen_port"])
    logging.info("SureSine 2 simulator (%s W, 12 V): Modbus TCP on %s:%s (time x%s)",
                 CONFIG["rated_power_w"], *address, CONFIG["time_speed"])
    with ThreadingTCPServer(address, ModbusTCPHandler) as server:
        server.serve_forever()


if __name__ == "__main__":
    main()
