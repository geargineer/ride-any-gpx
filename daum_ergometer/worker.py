"""Background serial worker.

The GUI never touches the serial port directly.  A single worker thread owns
the :class:`DaumErgometer`, polls Run_Data, and executes commands from a queue.
Results are delivered to the GUI through a thread-safe event queue.
"""

from __future__ import annotations

import datetime as _dt
import logging
import queue
import threading
import time
from typing import Any, Optional

from .protocol import (
    DaumErgometer,
    DaumError,
    PersonData,
    SerialTransport,
    SimulatedTransport,
)

log = logging.getLogger(__name__)


class ErgometerWorker(threading.Thread):
    def __init__(
        self,
        events: "queue.Queue[tuple[str, Any]]",
        port: Optional[str] = None,
        simulation: bool = False,
        poll_interval: float = 0.5,
    ) -> None:
        super().__init__(name="DaumErgometerWorker", daemon=True)
        self.events = events
        self.port = port
        self.simulation = simulation
        self.poll_interval = max(0.2, float(poll_interval))
        self.commands: "queue.Queue[tuple[str, tuple, dict]]" = queue.Queue()
        self._stop_event = threading.Event()
        self._release_on_stop = False
        self._device: Optional[DaumErgometer] = None

    # ------------------------------------------------------------- interface
    def submit(self, name: str, *args: Any, **kwargs: Any) -> None:
        self.commands.put((name, args, kwargs))

    def stop(self) -> None:
        """Request a clean shutdown.

        The worker releases watt control before closing the port so the
        cockpit does not stay in a fixed-resistance ERG mode after the GUI
        exits or the user disconnects.
        """
        self._release_on_stop = True
        self._stop_event.set()

    # ---------------------------------------------------------------- worker
    def run(self) -> None:
        try:
            if self.simulation:
                transport = SimulatedTransport()
                source = "simulation"
            else:
                if not self.port:
                    raise DaumError("No serial port selected")
                transport = SerialTransport(self.port)
                source = "serial"

            device = DaumErgometer(transport)
            self._device = device
            address = device.open()
            self._emit(
                "connected",
                {
                    "address": address,
                    "simulation": self.simulation,
                    "port": self.port,
                    "source": source,
                },
            )

            # Read the version once; failure is not fatal.
            try:
                version = device.get_version()
                if version:
                    self._emit("version", version)
            except Exception as exc:  # pragma: no cover - hardware dependent
                log.debug("Could not read version: %s", exc)

            next_poll = 0.0
            failures = 0
            while not self._stop_event.is_set():
                self._drain_commands(device)

                now = time.monotonic()
                if now >= next_poll:
                    data = device.request_run_data(timeout=0.6)
                    if data is not None:
                        failures = 0
                        self._emit("data", data)
                    else:
                        failures += 1
                        if failures >= 4:
                            self._emit(
                                "link_lost",
                                "The cockpit stopped answering Run_Data. "
                                "Check the cable and whether the cockpit is in a menu.",
                            )
                            break
                    next_poll = time.monotonic() + self.poll_interval

                time.sleep(0.01)

        except Exception as exc:
            self._emit("error", str(exc))
        finally:
            try:
                if self._device is not None:
                    if self._release_on_stop:
                        # Best-effort safety release; do not mask the original
                        # error if the cockpit is already unresponsive.
                        try:
                            self._device.release_control()
                        except Exception as exc:  # pragma: no cover - hardware
                            log.debug("Release on shutdown failed: %s", exc)
                    self._device.close()
            except Exception:
                pass
            self._device = None
            self._emit("disconnected", None)

    # -------------------------------------------------------------- commands
    def _drain_commands(self, device: DaumErgometer) -> None:
        while not self._stop_event.is_set():
            try:
                name, args, kwargs = self.commands.get_nowait()
            except queue.Empty:
                return
            try:
                self._execute(device, name, *args, **kwargs)
                self._emit("command_ok", name)
            except Exception as exc:
                log.exception("Command %s failed", name)
                self._emit("command_error", (name, str(exc)))

    def _execute(self, device: DaumErgometer, name: str, *args: Any, **kwargs: Any) -> None:
        if name == "set_watt":
            if not device.set_watt(args[0]):
                raise DaumError("Set_Watt was not acknowledged")
        elif name == "take_control":
            if not device.take_control(args[0]):
                raise DaumError("Take-control sequence was not acknowledged")
            self._emit("control", True)
        elif name == "release_control":
            if not device.release_control():
                raise DaumError("Release sequence was not acknowledged")
            self._emit("control", False)
        elif name == "set_gear":
            if not device.set_gear(args[0]):
                raise DaumError("Set_Gang was not acknowledged")
        elif name == "set_program":
            if not device.set_program(args[0]):
                raise DaumError("Set_Prog was not acknowledged")
        elif name == "start_program":
            if not device.start_program():
                raise DaumError("Start_Prog was not acknowledged")
        elif name == "stop_program":
            if not device.stop_program():
                raise DaumError("Stop_Prog was not acknowledged")
        elif name == "start_cockpit_program":
            if not device.set_program(args[0]):
                raise DaumError("Set_Prog was not acknowledged")
            if not device.start_program():
                raise DaumError("Start_Prog was not acknowledged")
            self._emit("cockpit_program_started", int(args[0]))
        elif name == "stop_cockpit_program":
            if not device.stop_program():
                raise DaumError("Stop_Prog was not acknowledged")
            self._emit("cockpit_program_stopped", None)
        elif name == "set_person":
            person = args[0]
            if not isinstance(person, PersonData):
                raise TypeError("set_person expects a PersonData object")
            if not device.set_person(person):
                raise DaumError("Set_Person was not acknowledged")
            self._emit("person_sent", person)
        elif name == "set_pulse":
            if not device.set_pulse(args[0]):
                raise DaumError("Set_Puls was not acknowledged")
        elif name == "set_speed":
            if not device.set_speed(args[0]):
                raise DaumError("Set_Speed was not acknowledged")
        elif name == "set_language":
            if not device.set_language(args[0]):
                raise DaumError("Set_Language was not acknowledged")
        elif name == "set_watt_profile":
            if not device.set_watt_profile(bool(args[0])):
                raise DaumError("Set_Watt_Profile was not acknowledged")
        elif name == "sync_clock":
            now = _dt.datetime.now()
            timer_ok = device.set_timer(now.hour, now.minute, now.second)
            date_ok = device.set_date(now.year, now.month, now.day)
            if not (timer_ok and date_ok):
                raise DaumError("Clock/date synchronization was not acknowledged")
            self._emit("clock_synced", now)
        elif name == "reset":
            if not device.reset():
                raise DaumError("Reset_Device was not acknowledged")
        elif name == "wakeup":
            if not device.wakeup():
                raise DaumError("Wakeup was not acknowledged")
        elif name == "sleep":
            device.sleep()
        elif name == "ping":
            self._emit("ping", device.ping())
        elif name == "get_version":
            self._emit("version", device.get_version())
        elif name == "get_program":
            self._emit("program", device.get_program())
        elif name == "get_person":
            self._emit("person", device.get_person())
        elif name == "get_language":
            self._emit("language", device.get_language())
        elif name == "get_timer":
            self._emit("timer", device.get_timer())
        elif name == "get_date":
            self._emit("date", device.get_date())
        elif name == "get_temperature":
            self._emit("temperature", device.get_temperature())
        elif name == "get_person_data":
            block = int(args[0]) if args else 0
            self._emit("person_data", (block, device.get_person_data(block)))
        else:
            raise ValueError(f"Unknown command: {name}")

    def _emit(self, kind: str, payload: Any = None) -> None:
        self.events.put((kind, payload))
