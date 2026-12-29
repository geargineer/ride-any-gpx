"""Virtual rider: a software cyclist that rides a GPX track.

This provides a hardware-free "device" for the GUI.  It emits the same
:class:`~daum_ergometer.protocol.RunData` events as the serial worker, so all
existing live views (altitude profile, OSM map, Mapillary, split view) work
without special cases.

With the fixed cadence set in the Resistance Calculation panel, speed is
derived from the selected gear's rollout (unfolding in metres) and cadence,
and resistance power is evaluated from the user's formula using m/v/p. Gear
shifts submitted while riding take effect immediately.
"""

from __future__ import annotations

import math
import queue
import threading
import time
from typing import Any, Optional

from .protocol import RunData
from .resistance import (
    DEFAULT_FORMULA,
    DEFAULT_GRADE_WINDOW_M,
    DEFAULT_GEAR_ROLLOUTS_M,
    DEFAULT_START_GEAR,
    MAX_GRADE_WINDOW_M,
    MAX_RESISTANCE_WATTS,
    MIN_GRADE_WINDOW_M,
    MIN_RESISTANCE_WATTS,
    FormulaError,
    evaluate_compiled_formula,
    lowpass_speed,
    speed_from_gear,
    validate_formula,
)

# Road-load model constants.  These are intentionally simple; the virtual
# rider is meant for visualization, not scientific simulation.
_ROLLING_RESISTANCE = 0.005
_BIKE_MASS_KG = 9.0
_GRAVITY = 9.81
_AIR_DENSITY = 1.225
_DRAG_AREA = 0.32
_DRIVETRAIN_EFFICIENCY = 0.97
_MAX_SPEED_MS = 30.0  # 108 km/h cap for very steep descents


def speed_for_power(power_w: float, grade_pct: float, weight_kg: float) -> float:
    """Return steady-state speed in km/h for a rider at ``power_w`` watts.

    ``grade_pct`` is positive uphill.  The cubic power/speed equation is
    solved by bisection, which is stable and needs no extra dependencies.
    """

    power = max(0.0, float(power_w))
    if power <= 0.0:
        return 0.0
    mass = max(40.0, float(weight_kg)) + _BIKE_MASS_KG
    theta = math.atan(float(grade_pct) / 100.0)

    def required_power(v: float) -> float:
        rolling = _ROLLING_RESISTANCE * mass * _GRAVITY * math.cos(theta)
        gravity = mass * _GRAVITY * math.sin(theta)
        aero = 0.5 * _AIR_DENSITY * _DRAG_AREA * v * v
        return (rolling + gravity + aero) * v / _DRIVETRAIN_EFFICIENCY

    if required_power(_MAX_SPEED_MS) < power:
        return _MAX_SPEED_MS * 3.6
    lo, hi = 0.0, _MAX_SPEED_MS
    for _ in range(40):
        mid = (lo + hi) / 2.0
        if required_power(mid) < power:
            lo = mid
        else:
            hi = mid
    return max(1.0, ((lo + hi) / 2.0) * 3.6)


class VirtualRiderWorker(threading.Thread):
    """Emit synthetic Run_Data frames while riding a GPX track."""

    def __init__(
        self,
        events: "queue.Queue[tuple[str, Any]]",
        poll_interval: float = 0.5,
    ) -> None:
        super().__init__(name="VirtualRiderWorker", daemon=True)
        self.events = events
        self.poll_interval = max(0.1, float(poll_interval))
        self.commands: "queue.Queue[tuple[str, tuple, dict]]" = queue.Queue()
        self._stop_event = threading.Event()

        self._route: Optional[Any] = None
        self._route_m = 0.0
        self._reverse = False
        self._power_w = 180.0
        self._weight_kg = 75.0
        self._age = 35
        self._person = 0
        self._cadence_rpm = 90.0
        self._rollout_m = DEFAULT_GEAR_ROLLOUTS_M[DEFAULT_START_GEAR - 1]
        self._gear = DEFAULT_START_GEAR
        self._formula = DEFAULT_FORMULA
        self._formula_code = None
        self._min_watts = float(MIN_RESISTANCE_WATTS)
        self._max_watts = float(MAX_RESISTANCE_WATTS)
        self._grade_window_m = float(DEFAULT_GRADE_WINDOW_M)
        self._filtered_speed_kmh: Optional[float] = None
        self._riding = False
        self._paused = False
        self._distance_km = 0.0
        self._time_s = 0.0
        self._energy_kj = 0.0
        self._heart_rate = 65.0
        self._last_tick = time.monotonic()

    # ------------------------------------------------------------- interface
    def submit(self, name: str, *args: Any, **kwargs: Any) -> None:
        self.commands.put((name, args, kwargs))

    def stop(self) -> None:
        self._riding = False
        self._stop_event.set()

    # ---------------------------------------------------------------- worker
    def run(self) -> None:
        self._emit(
            "connected",
            {
                "address": 0,
                "simulation": False,
                "virtual": True,
                "source": "virtual rider",
                "port": "VIRTUAL RIDER",
            },
        )
        next_emit = 0.0
        try:
            while not self._stop_event.is_set():
                self._drain_commands()
                now = time.monotonic()
                if now >= next_emit:
                    self._emit("data", self._make_data())
                    next_emit = now + self.poll_interval
                time.sleep(0.01)
        finally:
            self._emit("disconnected", None)

    # -------------------------------------------------------------- commands
    def _drain_commands(self) -> None:
        while not self._stop_event.is_set():
            try:
                name, args, kwargs = self.commands.get_nowait()
            except queue.Empty:
                return
            try:
                self._execute(name, *args, **kwargs)
                self._emit("command_ok", name)
            except Exception as exc:
                self._emit("command_error", (name, str(exc)))

    def _execute(self, name: str, *args: Any, **kwargs: Any) -> None:
        if name == "start_ride":
            route = args[0]
            start_m = float(args[1]) if len(args) > 1 else 0.0
            self._reverse = bool(args[2]) if len(args) > 2 else False
            params = args[3] if len(args) > 3 else {}
            self._route = route
            total_m = float(getattr(route, "total_distance_m", 0.0))
            self._route_m = max(0.0, min(total_m, start_m)) if total_m else start_m
            self._power_w = max(1.0, float(params.get("power_w", 180)))
            self._weight_kg = max(40.0, float(params.get("weight_kg", 75)))
            self._age = int(params.get("age", 35))
            self._person = int(params.get("person", 0))
            self._apply_ride_params(params)
            self._riding = True
            self._paused = False
            self._filtered_speed_kmh = None
            self._distance_km = 0.0
            self._time_s = 0.0
            self._energy_kj = 0.0
            self._heart_rate = 65.0
            self._last_tick = time.monotonic()
        elif name == "set_position":
            route_m = float(args[0])
            total_m = float(getattr(self._route, "total_distance_m", 0.0)) if self._route else 0.0
            self._route_m = max(0.0, min(total_m, route_m)) if total_m else max(0.0, route_m)
            if len(args) > 1:
                self._reverse = bool(args[1])
            # Rebase synthetic distance so GUI progress starts from this point.
            self._filtered_speed_kmh = None
            self._distance_km = 0.0
            self._time_s = 0.0
            self._energy_kj = 0.0
            self._last_tick = time.monotonic()
        elif name == "pause_ride":
            self._paused = True
            self._filtered_speed_kmh = None
            self._last_tick = time.monotonic()
        elif name == "resume_ride":
            self._paused = False
            self._filtered_speed_kmh = None
            self._last_tick = time.monotonic()
        elif name == "set_ride_params":
            self._apply_ride_params(args[0] if args and isinstance(args[0], dict) else {})
        elif name == "stop_ride":
            self._riding = False
            self._paused = False
            self._filtered_speed_kmh = None
        elif name == "ping":
            self._emit("ping", True)
        else:
            # Silently accept hardware commands (set_watt, release_control, ...)
            # that the GUI may still submit while a virtual ride is active.
            pass

    def _apply_ride_params(self, params: dict) -> None:
        """Update gear/cadence/formula while a virtual ride is active."""
        if not isinstance(params, dict):
            return
        if "power_w" in params:
            self._power_w = max(1.0, float(params["power_w"]))
        if "weight_kg" in params:
            self._weight_kg = max(40.0, float(params["weight_kg"]))
        if "age" in params:
            self._age = int(params["age"])
        if "person" in params:
            self._person = int(params["person"])
        if "cadence_rpm" in params:
            self._cadence_rpm = max(0.0, float(params["cadence_rpm"]))
        if "rollout_m" in params:
            self._rollout_m = max(0.0, float(params["rollout_m"]))
        if "gear" in params:
            self._gear = max(1, min(10, int(params["gear"])))
        if "min_watts" in params:
            self._min_watts = max(25.0, float(params["min_watts"]))
        if "max_watts" in params:
            self._max_watts = max(self._min_watts, float(params["max_watts"]))
        if "grade_window_m" in params:
            self._grade_window_m = max(MIN_GRADE_WINDOW_M, min(
                MAX_GRADE_WINDOW_M, float(params["grade_window_m"])
            ))
        if "formula" in params:
            self._formula = str(params["formula"] or "").strip() or DEFAULT_FORMULA
            try:
                self._formula_code = validate_formula(self._formula)
            except FormulaError:
                self._formula_code = None

    def _power_for_grade(self, grade_pct: float, speed_kmh: float) -> float:
        """Resistance power from the user's formula (m, v, p), clamped >= 25 W."""
        if self._formula_code is not None:
            try:
                return float(evaluate_compiled_formula(
                    self._formula_code, self._weight_kg,
                    speed_kmh, grade_pct, self._min_watts, self._max_watts,
                ))
            except FormulaError:
                pass
        return max(MIN_RESISTANCE_WATTS, min(MAX_RESISTANCE_WATTS, self._power_w))

    # ----------------------------------------------------------------- frames
    def _make_data(self) -> RunData:
        now = time.monotonic()
        dt = min(1.0, max(0.0, now - self._last_tick))
        self._last_tick = now

        pedaling = (
            self._riding and not self._paused and self._route is not None
            and self._cadence_rpm > 0.0 and self._rollout_m > 0.0
        )
        power_w = 0.0
        speed_kmh = 0.0
        cadence = 0.0
        if pedaling:
            grade_fn = getattr(self._route, "grade_at_distance", None)
            if callable(grade_fn):
                grade = float(grade_fn(self._route_m, self._grade_window_m))
            else:
                point = self._route.point_at_distance(self._route_m)
                grade = float(getattr(point, "grade_pct", 0.0)) if point else 0.0
            if self._reverse:
                grade = -grade
            cadence = self._cadence_rpm
            raw_speed = speed_from_gear(self._rollout_m, cadence)
            speed_kmh = (
                raw_speed if self._filtered_speed_kmh is None
                else lowpass_speed(self._filtered_speed_kmh, raw_speed, dt)
            )
            self._filtered_speed_kmh = speed_kmh
            power_w = self._power_for_grade(grade, speed_kmh)
            traveled_km = speed_kmh * dt / 3600.0
            self._distance_km += traveled_km
            self._time_s += dt
            self._energy_kj += power_w * dt / 1000.0
            if self._reverse:
                self._route_m -= traveled_km * 1000.0
            else:
                self._route_m += traveled_km * 1000.0

            total_m = float(getattr(self._route, "total_distance_m", 0.0))
            if self._reverse and self._route_m <= 0.0:
                self._route_m = 0.0
                self._riding = False
            elif not self._reverse and total_m and self._route_m >= total_m:
                self._route_m = total_m
                self._riding = False

        max_hr = max(120, 220 - self._age)
        hr_target = 65.0 + 0.75 * (max_hr - 65.0) * min(
            1.0, power_w / max(1.0, self._power_w)
        )
        self._heart_rate += (hr_target - self._heart_rate) * min(1.0, dt * 0.15)

        return RunData(
            program=0,
            person=self._person,
            pedaling=pedaling,
            power_w=power_w,
            cadence_rpm=cadence,
            speed_kmh=speed_kmh,
            distance_km=self._distance_km,
            time_s=int(self._time_s),
            energy_kj=self._energy_kj,
            heart_rate=int(round(self._heart_rate)),
            pulse_state=2 if self._heart_rate >= 80 else 1,
            gear=self._gear,
        )

    def _emit(self, kind: str, payload: Any = None) -> None:
        self.events.put((kind, payload))
