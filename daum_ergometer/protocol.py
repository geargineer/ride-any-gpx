"""Daum 8008 TRS / ergo_bike RS232 protocol.

This module implements the documented Daum serial protocol:

    RS232, 9600 baud, 8 data bits, no parity, 1 stop bit
    at least 50 ms between two packets

The command/response layout follows the official document
"RS232-Schnittstellen-Beschreibung fuer ergo_bike, Version 1.4.4,
Dezember 2003" and the run-data offsets used by the working
daumUSB2BLE / daum-bridge projects.

Only documented commands are sent.  The protocol implementation is
deliberately conservative: every command is acknowledged by the cockpit
and the minimum packet gap is enforced.

Author: generated for the user's DAUM 8008 TRS project.
License: MIT
"""

from __future__ import annotations

import logging
import math
import random
import threading
import time
from dataclasses import dataclass
from enum import IntEnum
from typing import Iterable, Optional

log = logging.getLogger(__name__)

BAUDRATE = 9600
MIN_PACKET_GAP_S = 0.055
DEFAULT_TIMEOUT_S = 0.7


class DaumError(RuntimeError):
    """Raised when the ergometer cannot be reached or answers unexpectedly."""


class Cmd(IntEnum):
    CHECK_COCKPIT = 0x10
    GET_ADDRESS = 0x11
    RESET_DEVICE = 0x12
    START_PROG = 0x21
    STOP_PROG = 0x22
    SET_PROG = 0x23
    SET_PERSON = 0x24
    START_RELAX = 0x25
    WAKEUP = 0x30
    SLEEP = 0x31
    GET_TEMPERATURE = 0x32
    RUN_DATA = 0x40
    RELAX_DATA = 0x42
    SET_WATT = 0x51
    SET_PULSE = 0x52
    SET_GEAR = 0x53
    SET_SPEED = 0x54
    SET_LANGUAGE = 0x60
    GET_LANGUAGE = 0x61
    SET_TIMER = 0x62
    GET_TIMER = 0x63
    SET_DATE = 0x64
    GET_DATE = 0x65
    GET_PROGRAM = 0x66
    GET_PERSON = 0x67
    SET_WATT_PROFILE = 0x68
    DEL_PERSON = 0x70
    DEL_IPROG = 0x71
    GET_VERSION = 0x73
    GET_PERSON_DATA = 0x74
    GET_PERSON_DATA1 = 0x75
    CTRL_TONE = 0xD3


# Number of bytes in the cockpit's answer (including command and address).
RESPONSE_LENGTH: dict[int, int] = {
    Cmd.CHECK_COCKPIT: 3,
    Cmd.GET_ADDRESS: 2,
    Cmd.RESET_DEVICE: 2,
    Cmd.START_PROG: 3,
    Cmd.STOP_PROG: 3,
    Cmd.SET_PROG: 4,
    Cmd.SET_PERSON: 16,
    Cmd.START_RELAX: 3,
    Cmd.WAKEUP: 2,
    Cmd.SLEEP: 0,
    Cmd.GET_TEMPERATURE: 4,
    Cmd.RUN_DATA: 19,
    0x41: 19,  # some firmwares answer Run_Data with 0x41
    Cmd.RELAX_DATA: 5,
    Cmd.SET_WATT: 3,
    Cmd.SET_PULSE: 3,
    Cmd.SET_GEAR: 3,
    Cmd.SET_SPEED: 3,
    Cmd.SET_LANGUAGE: 2,
    Cmd.GET_LANGUAGE: 3,
    Cmd.SET_TIMER: 2,
    Cmd.GET_TIMER: 5,
    Cmd.SET_DATE: 2,
    Cmd.GET_DATE: 5,
    Cmd.GET_PROGRAM: 3,
    Cmd.GET_PERSON: 3,
    Cmd.SET_WATT_PROFILE: 3,
    Cmd.DEL_PERSON: 3,
    Cmd.DEL_IPROG: 3,
    Cmd.GET_VERSION: 11,
    Cmd.GET_PERSON_DATA: 19,
    Cmd.GET_PERSON_DATA1: 19,
    Cmd.CTRL_TONE: 2,
}

# Program numbers from the official appendix.  Unknown numbers are still
# selectable, because the cockpit decides which programs are enabled.
_PROGRAM_LABELS = {
    0: "Free training / ERG (program 0)",
    19: "Watt program 1",
    28: "Watt program 2",
    38: "Pulse program",
    39: "Kona",
    40: "Roth",
    41: "Lanza",
    42: "Cool down 1",
    44: "Cool down 3",
    45: "Conconi 1",
    46: "Conconi 2",
    47: "Cardio",
    48: "Constant RPM",
    49: "Incline",
    50: "Cadence 15",
    51: "Cadence 19",
    73: "Therapy LT",
    77: "Individual watts",
    78: "Individual pulse",
    79: "Individual speed",
}
for _i in range(52, 73):
    _PROGRAM_LABELS[_i] = "Tour de France stage"

PROGRAM_NAMES = [
    f"{i:02d} - {_PROGRAM_LABELS.get(i, 'Program')}" for i in range(80)
]

PULSE_STATE_NAMES = {
    0: "no pulse / not processed",
    1: "pulse too low",
    2: "pulse OK",
    3: "pulse too high",
    4: "pulse warning (blinking)",
    5: "pulse alarm (power reduced)",
}

COCKPIT_TYPE_NAMES = {
    10: "Cardio",
    20: "Fitness",
    30: "Vita De Luxe",
    40: "8008",
    50: "8080",
    60: "Therapie",
}

# Gear ratios from the DAUM 8008 TRS drive train (used only by the simulator
# for a realistic speed display; the real speed comes from the cockpit).
GEAR_RATIOS = {
    1: 1.36,
    2: 1.48,
    3: 1.62,
    4: 1.79,
    5: 2.00,
    6: 2.17,
    7: 2.38,
    8: 2.63,
    9: 2.94,
    10: 3.33,
    11: 3.57,
    12: 3.85,
    13: 4.17,
    14: 4.55,
}


@dataclass
class RunData:
    """One decoded 0x40/0x41 Run_Data frame."""

    program: int = 0
    person: int = 0
    pedaling: bool = False
    power_w: float = 0.0
    cadence_rpm: float = 0.0
    speed_kmh: float = 0.0
    distance_km: float = 0.0
    time_s: int = 0
    energy_kj: float = 0.0
    heart_rate: int = 0
    pulse_state: int = 0
    gear: int = 0
    energy_real_kj: float = 0.0
    raw: bytes = b""
    received_at: float = 0.0

    @property
    def pulse_state_text(self) -> str:
        return PULSE_STATE_NAMES.get(self.pulse_state, f"state {self.pulse_state}")

    @property
    def time_text(self) -> str:
        return format_seconds(self.time_s)

    @property
    def raw_hex(self) -> str:
        return " ".join(f"{b:02X}" for b in self.raw)


def format_seconds(seconds: float) -> str:
    seconds = max(0, int(seconds))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    if h:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m:02d}:{s:02d}"


def parse_run_frame(frame: bytes) -> Optional[RunData]:
    """Decode a 19-byte Run_Data answer.

    Layout (official interface description, page 9):

        0  0x40 / 0x41
        1  cockpit address
        2  program
        3  person
        4  pedalling state (0/1, some firmwares add 0x80)
        5  power / 5 W
        6  cadence rpm
        7  speed km/h (integer)
        8  distance low byte   (100 m units)
        9  distance high byte
        10 time low byte       (seconds)
        11 time high byte
        12 physical energy low byte  (100 J units)
        13 physical energy high byte
        14 heart rate
        15 pulse state
        16 gear
        17 real energy low byte      (100 J units)
        18 real energy high byte
    """
    if len(frame) < 19 or frame[0] not in (0x40, 0x41):
        return None

    pedaling_raw = frame[4]
    pedaling = (pedaling_raw & 0x7F) == 1

    distance_raw = frame[8] | (frame[9] << 8)
    time_raw = frame[10] | (frame[11] << 8)
    energy_raw = frame[12] | (frame[13] << 8)
    energy_real_raw = frame[17] | (frame[18] << 8)

    cadence = float(frame[6])
    power_raw = frame[5]
    power = float(power_raw * 5) if pedaling and cadence > 0 else 0.0
    speed = float(frame[7]) if cadence > 0 else 0.0

    return RunData(
        program=int(frame[2]),
        person=int(frame[3]),
        pedaling=pedaling,
        power_w=power,
        cadence_rpm=cadence,
        speed_kmh=speed,
        distance_km=distance_raw / 10.0,
        time_s=int(time_raw),
        energy_kj=energy_raw / 10.0,
        heart_rate=int(frame[14]),
        pulse_state=int(frame[15]),
        gear=int(frame[16]),
        energy_real_kj=energy_real_raw / 10.0,
        raw=bytes(frame),
        received_at=time.time(),
    )


@dataclass
class PersonData:
    """User profile sent with Set_Person (0x24)."""

    person: int = 0
    age: int = 35
    gender: int = 2  # 0 male, 1 female, 2 unknown
    height_cm: int = 175
    weight_kg: int = 75
    body_fat_pct: int = 0
    performance_level: int = 0  # 0..3
    training_frequency: int = 3  # 3..7
    limit_watts: int = 0  # 0 or 25..800
    limit_pulse: int = 0  # 0 or 80..199
    limit_time_min: int = 0  # 0..99
    limit_distance_km: int = 0  # 0..99
    limit_kcal: int = 0  # 0..199

    def clamped(self) -> "PersonData":
        age = int(self.age)
        if age != 0:
            age = max(10, min(99, age))
        watts = int(self.limit_watts)
        if watts:
            watts = max(25, min(800, watts))
        return PersonData(
            person=max(0, min(4, int(self.person))),
            age=age,
            gender=max(0, min(2, int(self.gender))),
            height_cm=max(100, min(220, int(self.height_cm))),
            weight_kg=max(10, min(250, int(self.weight_kg))),
            body_fat_pct=max(0, min(110, int(self.body_fat_pct))),
            performance_level=max(0, min(3, int(self.performance_level))),
            training_frequency=max(3, min(7, int(self.training_frequency))),
            limit_watts=watts,
            limit_pulse=0 if not self.limit_pulse else max(80, min(199, int(self.limit_pulse))),
            limit_time_min=max(0, min(99, int(self.limit_time_min))),
            limit_distance_km=max(0, min(99, int(self.limit_distance_km))),
            limit_kcal=max(0, min(199, int(self.limit_kcal))),
        )

    def to_payload(self) -> bytes:
        """Return the 13 data bytes following command + address."""
        p = self.clamped()
        watt5 = 0 if p.limit_watts == 0 else int(p.limit_watts / 5.0 + 0.5)
        return bytes(
            [
                p.person,
                p.age,
                p.gender,
                p.height_cm,
                p.weight_kg,
                p.body_fat_pct,
                p.performance_level,
                p.training_frequency,
                max(0, min(160, watt5)),
                p.limit_pulse,
                p.limit_time_min,
                p.limit_distance_km,
                p.limit_kcal,
            ]
        )


class Transport:
    """Minimal byte transport used by :class:`DaumErgometer`."""

    def open(self) -> None:
        raise NotImplementedError

    def close(self) -> None:
        raise NotImplementedError

    def write(self, data: bytes) -> None:
        raise NotImplementedError

    def read(self, size: int = 1) -> bytes:
        raise NotImplementedError

    def flush_input(self) -> None:
        raise NotImplementedError

    @property
    def is_open(self) -> bool:
        raise NotImplementedError


class SerialTransport(Transport):
    """pyserial transport for a USB-to-RS232 adapter."""

    def __init__(self, port: str, baudrate: int = BAUDRATE) -> None:
        try:
            import serial  # type: ignore
        except ImportError as exc:  # pragma: no cover - depends on environment
            raise DaumError(
                "pyserial is not installed. Install it with: pip install pyserial "
                "(or: sudo apt install python3-serial)"
            ) from exc

        self._serial = serial.Serial(
            port=port,
            baudrate=baudrate,
            bytesize=serial.EIGHTBITS,
            parity=serial.PARITY_NONE,
            stopbits=serial.STOPBITS_ONE,
            timeout=0.05,
            write_timeout=1.0,
        )

    def open(self) -> None:
        if not self._serial.is_open:
            self._serial.open()

    def close(self) -> None:
        try:
            self._serial.close()
        except Exception:
            pass

    def write(self, data: bytes) -> None:
        self._serial.write(data)
        self._serial.flush()

    def read(self, size: int = 1) -> bytes:
        return self._serial.read(size)

    def flush_input(self) -> None:
        try:
            self._serial.reset_input_buffer()
        except Exception:
            pass

    @property
    def is_open(self) -> bool:
        return bool(self._serial.is_open)


class SimulatedTransport(Transport):
    """A small ergometer simulator for testing the GUI without hardware.

    It answers the same commands as a cockpit and produces a plausible
    Run_Data stream.  The simulation is intentionally simple; it is not a
    physical model.
    """

    def __init__(self, address: int = 0x00) -> None:
        self.address = address
        self._open = False
        self._incoming = bytearray()
        self._lock = threading.Lock()
        self._rng = random.Random(8008)
        self._last_update = time.monotonic()

        self.program = 0
        self.person = 0
        self.target_watts = 0
        self.gear = 1
        self.pedaling = False
        self.cadence = 0.0
        self.speed = 0.0
        self.distance_km = 0.0
        self.time_s = 0.0
        self.energy_kj = 0.0
        self.heart_rate = 65.0
        self.language = 1
        self.limit_pulse = 0
        self.limit_speed = 0
        self.watt_profile = 0

    def open(self) -> None:
        self._open = True
        self._last_update = time.monotonic()

    def close(self) -> None:
        self._open = False

    @property
    def is_open(self) -> bool:
        return self._open

    def flush_input(self) -> None:
        with self._lock:
            self._incoming.clear()

    def read(self, size: int = 1) -> bytes:
        with self._lock:
            if self._incoming:
                out = bytes(self._incoming[:size])
                del self._incoming[:size]
                return out
        time.sleep(0.01)
        return b""

    def _update(self) -> None:
        now = time.monotonic()
        dt = now - self._last_update
        if dt <= 0:
            return
        self._last_update = now
        dt = min(dt, 1.0)

        if self.pedaling:
            target_cadence = 82.0 + 3.0 * math.sin(now / 6.0) + self._rng.uniform(-1.5, 1.5)
            self.cadence += (target_cadence - self.cadence) * min(1.0, dt * 1.5)
            ratio = GEAR_RATIOS.get(min(self.gear, 14), 1.36)
            # cadence (1/min) * wheel circumference (2.115 m) * gear ratio
            self.speed = self.cadence * 2.115 * ratio * 0.06
            self.time_s += dt
            self.distance_km += self.speed * dt / 3600.0
            power = self._current_power()
            self.energy_kj += power * dt / 1000.0
            hr_target = 65.0 + power * 0.45
            self.heart_rate += (hr_target - self.heart_rate) * min(1.0, dt * 0.12)
        else:
            self.cadence = max(0.0, self.cadence - dt * 30.0)
            self.speed = max(0.0, self.speed - dt * 20.0)
            self.heart_rate += (65.0 - self.heart_rate) * min(1.0, dt * 0.03)

    def _current_power(self) -> float:
        if not self.pedaling or self.cadence < 5.0:
            return 0.0
        if self.program == 0:
            if self.target_watts <= 0:
                return 0.0
            return max(0.0, self.target_watts + self._rng.uniform(-3.0, 3.0))
        # A cockpit program is running; report a plausible constant load.
        return 120.0 + self._rng.uniform(-5.0, 5.0)

    def _run_frame(self) -> bytes:
        power = int(round(self._current_power()))
        power5 = max(0, min(255, int(round(power / 5.0))))
        cadence = (
            max(0, min(199, int(round(self.cadence)))) if self.pedaling else 0
        )
        speed = (
            max(0, min(99, int(round(self.speed)))) if self.pedaling else 0
        )
        distance = max(0, min(65535, int(round(self.distance_km * 10.0))))
        elapsed = max(0, min(65535, int(self.time_s)))
        energy = max(0, min(65535, int(round(self.energy_kj * 10.0))))
        hr = max(0, min(255, int(round(self.heart_rate))))
        if hr < 80:
            pulse_state = 1
        elif hr <= 160:
            pulse_state = 2
        else:
            pulse_state = 3
        pedaling = 1 if self.pedaling else 0
        return bytes(
            [
                0x40,
                self.address,
                self.program & 0xFF,
                self.person & 0xFF,
                pedaling,
                power5,
                cadence,
                speed,
                distance & 0xFF,
                (distance >> 8) & 0xFF,
                elapsed & 0xFF,
                (elapsed >> 8) & 0xFF,
                energy & 0xFF,
                (energy >> 8) & 0xFF,
                hr,
                pulse_state,
                self.gear & 0xFF,
                energy & 0xFF,
                (energy >> 8) & 0xFF,
            ]
        )

    def write(self, data: bytes) -> None:
        if not data:
            return
        with self._lock:
            self._update()
            cmd = data[0]
            address = self.address

            if cmd == Cmd.GET_ADDRESS:
                self._incoming += bytes([Cmd.GET_ADDRESS, address])
                return
            if cmd == Cmd.CHECK_COCKPIT:
                self._incoming += bytes([Cmd.CHECK_COCKPIT, address, 1])
                return
            if cmd in (Cmd.RUN_DATA, 0x41):
                self._incoming += self._run_frame()
                return
            if cmd == Cmd.SET_WATT and len(data) >= 3:
                self.target_watts = int(data[2]) * 5
                if self.target_watts > 0:
                    self.program = 0
                    self.pedaling = True
                self._incoming += bytes([Cmd.SET_WATT, address, data[2]])
                return
            if cmd == Cmd.SET_GEAR and len(data) >= 3:
                self.gear = max(1, min(28, int(data[2])))
                self._incoming += bytes([Cmd.SET_GEAR, address, self.gear])
                return
            if cmd == Cmd.SET_PROG and len(data) >= 3:
                self.program = max(0, min(79, int(data[2])))
                if self.program == 0:
                    self.pedaling = self.target_watts > 0
                else:
                    self.pedaling = True
                    self.target_watts = 0
                self._incoming += bytes(
                    [Cmd.SET_PROG, address, self.program, 1 if self.pedaling else 0]
                )
                return
            if cmd == Cmd.START_PROG:
                self.pedaling = True
                self._incoming += bytes([Cmd.START_PROG, address, 1])
                return
            if cmd == Cmd.STOP_PROG:
                self.pedaling = False
                self.target_watts = 0
                self._incoming += bytes([Cmd.STOP_PROG, address, 0])
                return
            if cmd == Cmd.SET_PERSON and len(data) >= 15:
                self.person = int(data[2])
                self._incoming += (
                    bytes([Cmd.SET_PERSON, address])
                    + bytes(data[2:15])
                    + bytes([1 if self.pedaling else 0])
                )
                return
            if cmd == Cmd.SET_PULSE and len(data) >= 3:
                self.limit_pulse = int(data[2])
                self._incoming += bytes([Cmd.SET_PULSE, address, data[2]])
                return
            if cmd == Cmd.SET_SPEED and len(data) >= 3:
                self.limit_speed = int(data[2])
                self._incoming += bytes([Cmd.SET_SPEED, address, data[2]])
                return
            if cmd == Cmd.SET_LANGUAGE and len(data) >= 3:
                self.language = int(data[2])
                self._incoming += bytes([Cmd.SET_LANGUAGE, address])
                return
            if cmd == Cmd.GET_LANGUAGE:
                self._incoming += bytes([Cmd.GET_LANGUAGE, address, self.language])
                return
            if cmd == Cmd.SET_TIMER and len(data) >= 5:
                self._incoming += bytes([Cmd.SET_TIMER, address])
                return
            if cmd == Cmd.GET_TIMER:
                now = time.localtime()
                self._incoming += bytes(
                    [Cmd.GET_TIMER, address, now.tm_sec, now.tm_min, now.tm_hour]
                )
                return
            if cmd == Cmd.SET_DATE and len(data) >= 5:
                self._incoming += bytes([Cmd.SET_DATE, address])
                return
            if cmd == Cmd.GET_DATE:
                now = time.localtime()
                self._incoming += bytes(
                    [Cmd.GET_DATE, address, now.tm_mday, now.tm_mon, now.tm_year % 100]
                )
                return
            if cmd == Cmd.GET_PROGRAM:
                self._incoming += bytes([Cmd.GET_PROGRAM, address, self.program])
                return
            if cmd == Cmd.GET_PERSON:
                self._incoming += bytes([Cmd.GET_PERSON, address, self.person])
                return
            if cmd == Cmd.SET_WATT_PROFILE and len(data) >= 3:
                if int(data[2]) == 0:
                    self.target_watts = min(800, self.target_watts + 5)
                else:
                    self.target_watts = max(0, self.target_watts - 5)
                self._incoming += bytes([Cmd.SET_WATT_PROFILE, address, data[2]])
                return
            if cmd in (Cmd.DEL_PERSON, Cmd.DEL_IPROG) and len(data) >= 3:
                self._incoming += bytes([cmd, address, data[2]])
                return
            if cmd == Cmd.GET_VERSION:
                self._incoming += (
                    bytes([Cmd.GET_VERSION, address])
                    + b"SIM8008!"
                    + bytes([40])
                )
                return
            if cmd in (Cmd.GET_PERSON_DATA, Cmd.GET_PERSON_DATA1) and len(data) >= 3:
                block = int(data[2])
                self._incoming += (
                    bytes([cmd, address, block]) + bytes(16)
                )
                return
            if cmd == Cmd.GET_TEMPERATURE:
                # (word - 2692) / 10 = 22.0 degC
                word = 2692 + 220
                self._incoming += bytes(
                    [Cmd.GET_TEMPERATURE, address, (word >> 8) & 0xFF, word & 0xFF]
                )
                return
            if cmd == Cmd.RESET_DEVICE:
                self.program = 0
                self.target_watts = 0
                self.pedaling = False
                self.cadence = 0
                self.speed = 0
                self._incoming += bytes([Cmd.RESET_DEVICE, address])
                return
            if cmd == Cmd.WAKEUP:
                self._incoming += bytes([Cmd.WAKEUP, address])
                return
            if cmd == Cmd.SLEEP:
                return
            if cmd == Cmd.CTRL_TONE:
                self._incoming += bytes([Cmd.CTRL_TONE, address])
                return

            # Unknown command: echo command + address, as the cockpit does for
            # most commands.
            self._incoming += bytes([cmd, address])


class DaumErgometer:
    """High-level access to a DAUM 8008 TRS cockpit."""

    def __init__(
        self,
        transport: Transport,
        address: Optional[int] = None,
        min_gap: float = MIN_PACKET_GAP_S,
        timeout: float = DEFAULT_TIMEOUT_S,
    ) -> None:
        self.transport = transport
        self.address = address
        self.min_gap = min_gap
        self.timeout = timeout
        self._last_write = 0.0

    # ------------------------------------------------------------------ link
    def open(self) -> int:
        self.transport.open()
        if self.address is None:
            self.address = self._discover_address()
        log.info("Connected to cockpit at address 0x%02X", self.address)
        return self.address

    def close(self) -> None:
        self.transport.close()

    def _write(self, payload: bytes) -> None:
        wait = self.min_gap - (time.monotonic() - self._last_write)
        if wait > 0:
            time.sleep(wait)
        self.transport.write(payload)
        self._last_write = time.monotonic()

    def _extract_frame(
        self, buf: bytearray, headers: Iterable[int], length: int
    ) -> Optional[bytes]:
        headers = set(headers)
        for i in range(len(buf)):
            if buf[i] not in headers:
                continue
            if i + 1 >= len(buf):
                return None
            if self.address is not None and buf[i + 1] != self.address:
                continue
            if len(buf) - i >= length:
                return bytes(buf[i : i + length])
        return None

    def _transaction(
        self,
        payload: bytes,
        headers: Iterable[int],
        length: int,
        timeout: Optional[float] = None,
    ) -> Optional[bytes]:
        timeout = self.timeout if timeout is None else timeout
        self.transport.flush_input()
        self._write(payload)
        buf = bytearray()
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            chunk = self.transport.read(64)
            if chunk:
                buf.extend(chunk)
                frame = self._extract_frame(buf, headers, length)
                if frame is not None:
                    return frame
            else:
                time.sleep(0.002)
        return self._extract_frame(buf, headers, length)

    def _discover_address(self) -> int:
        for _ in range(6):
            frame = self._transaction(
                bytes([Cmd.GET_ADDRESS]), {Cmd.GET_ADDRESS, 0xA1}, 2, timeout=0.5
            )
            if frame is not None:
                return int(frame[1])
            time.sleep(0.05)

        # Some cockpits use address 0 and do not answer Get_Adress reliably.
        self.address = 0x00
        frame = self._transaction(
            bytes([Cmd.RUN_DATA, 0x00]), {Cmd.RUN_DATA, 0x41}, 19, timeout=0.7
        )
        if frame is not None:
            log.info("Get_Adress failed; using default address 0x00")
            return 0x00

        raise DaumError(
            "No answer from the cockpit. Check the cable, the serial port, "
            "and that the ergometer is switched on and not in a menu."
        )

    def _send(
        self,
        cmd: int,
        data: bytes = b"",
        *,
        expect: bool = True,
        headers: Optional[Iterable[int]] = None,
        length: Optional[int] = None,
        timeout: Optional[float] = None,
    ) -> Optional[bytes]:
        if self.address is None:
            raise DaumError("Not connected (no cockpit address)")
        payload = bytes([cmd, self.address]) + bytes(data)
        hdrs = set(headers) if headers is not None else {cmd}
        expected = RESPONSE_LENGTH.get(cmd, 0) if length is None else length
        if not expect or expected <= 0:
            self._write(payload)
            return None
        frame = self._transaction(payload, hdrs, expected, timeout)
        if frame is None:
            log.warning(
                "No answer to command 0x%02X (expected %d bytes)", cmd, expected
            )
        return frame

    # --------------------------------------------------------------- reading
    def request_run_data(self, timeout: Optional[float] = None) -> Optional[RunData]:
        if self.address is None:
            return None
        frame = self._transaction(
            bytes([Cmd.RUN_DATA, self.address]),
            {Cmd.RUN_DATA, 0x41},
            19,
            timeout=timeout,
        )
        if frame is None:
            return None
        return parse_run_frame(frame)

    def ping(self) -> bool:
        frame = self._send(Cmd.CHECK_COCKPIT, length=3, timeout=0.5)
        return frame is not None

    def get_version(self) -> Optional[dict]:
        frame = self._send(Cmd.GET_VERSION, length=11)
        if frame is None:
            return None
        serial_bytes = frame[2:10]
        type_code = int(frame[10])
        return {
            "serial_hex": " ".join(f"{b:02X}" for b in serial_bytes),
            "serial_ascii": "".join(
                chr(b) if 32 <= b < 127 else "." for b in serial_bytes
            ),
            "type_code": type_code,
            "type_name": COCKPIT_TYPE_NAMES.get(type_code, f"unknown ({type_code})"),
        }

    def get_program(self) -> Optional[int]:
        frame = self._send(
            Cmd.GET_PROGRAM, headers={Cmd.GET_PROGRAM, Cmd.GET_PERSON}, length=3
        )
        return None if frame is None else int(frame[2])

    def get_person(self) -> Optional[int]:
        frame = self._send(
            Cmd.GET_PERSON, headers={Cmd.GET_PROGRAM, Cmd.GET_PERSON}, length=3
        )
        return None if frame is None else int(frame[2])

    def get_language(self) -> Optional[int]:
        frame = self._send(Cmd.GET_LANGUAGE, length=3)
        return None if frame is None else int(frame[2])

    def get_timer(self) -> Optional[tuple[int, int, int]]:
        frame = self._send(Cmd.GET_TIMER, length=5)
        if frame is None:
            return None
        second, minute, hour = frame[2], frame[3], frame[4]
        return int(hour), int(minute), int(second)

    def get_date(self) -> Optional[tuple[int, int, int]]:
        frame = self._send(Cmd.GET_DATE, length=5)
        if frame is None:
            return None
        day, month, year = frame[2], frame[3], frame[4]
        return 2000 + int(year), int(month), int(day)

    def get_person_data(self, block: int) -> Optional[bytes]:
        frame = self._send(
            Cmd.GET_PERSON_DATA, bytes([max(0, min(255, block))]), length=19
        )
        if frame is None:
            return None
        return bytes(frame[3:19])

    def get_temperature(self) -> Optional[float]:
        frame = self._send(Cmd.GET_TEMPERATURE, length=4, timeout=0.5)
        if frame is None:
            frame = self._send(Cmd.GET_TEMPERATURE, length=3, timeout=0.5)
        if frame is None:
            return None
        if len(frame) >= 4:
            word = (frame[2] << 8) | frame[3]
            return (word - 2692) / 10.0
        return None

    # --------------------------------------------------------------- control
    def set_watt(self, watts: float) -> bool:
        """Set the target power in 5 W steps (25..800 W).

        A value of 0 is deliberately not sent: according to the reference
        implementation it would leave the cockpit in watt mode holding 25 W.
        Use :meth:`release_control` instead.
        """
        if watts <= 0:
            log.warning("Refusing to send Set_Watt 0; use release_control()")
            return False
        watts = max(25.0, min(800.0, float(watts)))
        step = max(5, min(160, int(watts / 5.0 + 0.5)))
        return self._send(Cmd.SET_WATT, bytes([step])) is not None

    def set_gear(self, gear: int) -> bool:
        gear = max(1, min(28, int(gear)))
        return self._send(Cmd.SET_GEAR, bytes([gear])) is not None

    def set_program(self, program: int) -> bool:
        program = max(0, min(79, int(program)))
        return self._send(Cmd.SET_PROG, bytes([program])) is not None

    def start_program(self) -> bool:
        return self._send(Cmd.START_PROG) is not None

    def stop_program(self) -> bool:
        return self._send(Cmd.STOP_PROG) is not None

    def set_pulse(self, pulse: int) -> bool:
        # The official range is 80..199.  0 is not documented as a clear
        # command, so do not send it.
        if pulse <= 0:
            log.warning("Refusing to send Set_Puls 0 (valid range is 80..199)")
            return False
        pulse = max(80, min(199, int(pulse)))
        return self._send(Cmd.SET_PULSE, bytes([pulse])) is not None

    def set_speed(self, speed: int) -> bool:
        # The official range is 5..99.  0 is not documented as a clear
        # command, so do not send it.
        if speed <= 0:
            log.warning("Refusing to send Set_Speed 0 (valid range is 5..99)")
            return False
        speed = max(5, min(99, int(speed)))
        return self._send(Cmd.SET_SPEED, bytes([speed])) is not None

    def set_person(self, person: PersonData) -> bool:
        payload = person.to_payload()
        return self._send(Cmd.SET_PERSON, payload, length=16) is not None

    def set_language(self, language: int) -> bool:
        language = max(0, min(3, int(language)))
        return self._send(Cmd.SET_LANGUAGE, bytes([language])) is not None

    def set_timer(self, hour: int, minute: int, second: int) -> bool:
        return (
            self._send(
                Cmd.SET_TIMER,
                bytes([second % 60, minute % 60, hour % 24]),
                length=2,
            )
            is not None
        )

    def set_date(self, year: int, month: int, day: int) -> bool:
        # The official document shows the Set_Date response as 0x62 (a
        # typo); accept both 0x64 and 0x62 so real cockpits still answer.
        return (
            self._send(
                Cmd.SET_DATE,
                bytes([day % 32, month % 13, year % 100]),
                headers={Cmd.SET_DATE, Cmd.SET_TIMER},
                length=2,
            )
            is not None
        )

    def set_watt_profile(self, increment: bool = True) -> bool:
        return (
            self._send(Cmd.SET_WATT_PROFILE, bytes([0 if increment else 1]))
            is not None
        )

    def reset(self) -> bool:
        return self._send(Cmd.RESET_DEVICE, length=2) is not None

    def wakeup(self) -> bool:
        return self._send(Cmd.WAKEUP, length=2, timeout=0.5) is not None

    def sleep(self) -> None:
        self._send(Cmd.SLEEP, expect=False)

    def take_control(self, watts: float) -> bool:
        """Put the cockpit in program 0 and apply a target power.

        This is the sequence used by the working daumUSB2BLE implementation.
        Set_Gang is sent for consistency, but it is not required for ERG mode
        on all cockpits, so only the program and watt acknowledgements decide
        success.
        """
        program_ok = self.set_program(0)
        self.set_gear(1)
        watt_ok = self.set_watt(watts)
        return program_ok and watt_ok

    def release_control(self) -> bool:
        """Stop a running program and return to program 0 (free training).

        Returns True when the final Set_Prog 0 command was acknowledged.
        """
        self.stop_program()
        return self.set_program(0)
