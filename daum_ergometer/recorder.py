"""CSV and JSON recording of an ergometer session."""

from __future__ import annotations

import csv
import json
import os
import re
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Optional

from .protocol import RunData


CSV_COLUMNS = [
    "timestamp",
    "session_s",
    "device_time_s",
    "power_w",
    "cadence_rpm",
    "speed_kmh",
    "heart_rate_bpm",
    "distance_km",
    "energy_kj",
    "energy_real_kj",
    "gear",
    "program",
    "person",
    "pedaling",
    "pulse_state",
    "target_watts",
    "source",
]


def safe_filename(text: str, default: str = "training") -> str:
    text = (text or "").strip()
    text = re.sub(r"[^A-Za-z0-9._-]+", "_", text)
    text = text.strip("._-")
    return text[:80] or default


@dataclass
class SessionStats:
    samples: int = 0
    sum_power: float = 0.0
    max_power: float = 0.0
    sum_hr: float = 0.0
    hr_samples: int = 0
    max_hr: int = 0
    sum_cadence: float = 0.0
    max_cadence: float = 0.0
    max_speed: float = 0.0
    distance_km: float = 0.0
    energy_kj: float = 0.0
    energy_real_kj: float = 0.0

    @property
    def avg_power(self) -> float:
        return self.sum_power / self.samples if self.samples else 0.0

    @property
    def avg_hr(self) -> float:
        return self.sum_hr / self.hr_samples if self.hr_samples else 0.0

    @property
    def avg_cadence(self) -> float:
        return self.sum_cadence / self.samples if self.samples else 0.0

    def as_dict(self) -> dict:
        return {
            "samples": self.samples,
            "avg_power_w": round(self.avg_power, 1),
            "max_power_w": round(self.max_power, 1),
            "avg_heart_rate_bpm": round(self.avg_hr, 1),
            "max_heart_rate_bpm": self.max_hr,
            "avg_cadence_rpm": round(self.avg_cadence, 1),
            "max_cadence_rpm": round(self.max_cadence, 1),
            "max_speed_kmh": round(self.max_speed, 1),
            "distance_km": round(self.distance_km, 2),
            "energy_kj": round(self.energy_kj, 1),
            "energy_real_kj": round(self.energy_real_kj, 1),
        }


class TrainingRecorder:
    """Writes one CSV row per received Run_Data frame.

    A JSON summary is written next to the CSV when the recording is closed.
    """

    def __init__(
        self,
        path: str,
        metadata: Optional[dict] = None,
        source: str = "serial",
    ) -> None:
        self.path = os.path.abspath(path)
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        self.metadata = dict(metadata or {})
        self.source = source
        self.started_at = datetime.now()
        self.started_monotonic = time.monotonic()
        self.stats = SessionStats()
        self._closed = False

        self._file = open(self.path, "w", newline="", encoding="utf-8")
        self._writer = csv.DictWriter(self._file, fieldnames=CSV_COLUMNS)
        self._writer.writeheader()
        self._file.flush()

    @property
    def summary_path(self) -> str:
        root, _ = os.path.splitext(self.path)
        return root + ".json"

    def write(self, data: RunData, target_watts: float = 0) -> None:
        if self._closed:
            return
        session_s = time.monotonic() - self.started_monotonic
        row = {
            "timestamp": datetime.now().isoformat(timespec="milliseconds"),
            "session_s": f"{session_s:.2f}",
            "device_time_s": data.time_s,
            "power_w": f"{data.power_w:.1f}",
            "cadence_rpm": f"{data.cadence_rpm:.1f}",
            "speed_kmh": f"{data.speed_kmh:.1f}",
            "heart_rate_bpm": data.heart_rate,
            "distance_km": f"{data.distance_km:.2f}",
            "energy_kj": f"{data.energy_kj:.1f}",
            "energy_real_kj": f"{data.energy_real_kj:.1f}",
            "gear": data.gear,
            "program": data.program,
            "person": data.person,
            "pedaling": int(data.pedaling),
            "pulse_state": data.pulse_state,
            "target_watts": f"{float(target_watts):.0f}",
            "source": self.source,
        }
        self._writer.writerow(row)
        self._file.flush()

        s = self.stats
        s.samples += 1
        s.sum_power += data.power_w
        s.max_power = max(s.max_power, data.power_w)
        if data.heart_rate:
            s.sum_hr += data.heart_rate
            s.hr_samples += 1
            s.max_hr = max(s.max_hr, data.heart_rate)
        s.sum_cadence += data.cadence_rpm
        s.max_cadence = max(s.max_cadence, data.cadence_rpm)
        s.max_speed = max(s.max_speed, data.speed_kmh)
        s.distance_km = max(s.distance_km, data.distance_km)
        s.energy_kj = max(s.energy_kj, data.energy_kj)
        s.energy_real_kj = max(s.energy_real_kj, data.energy_real_kj)

    def close(self, extra: Optional[dict] = None) -> dict:
        if self._closed:
            return self.summary()
        self._closed = True
        try:
            self._file.close()
        except Exception:
            pass
        summary = self.summary(extra)
        try:
            with open(self.summary_path, "w", encoding="utf-8") as fh:
                json.dump(summary, fh, indent=2, ensure_ascii=False)
        except OSError:
            pass
        return summary

    def summary(self, extra: Optional[dict] = None) -> dict:
        ended_at = datetime.now()
        result = {
            "started_at": self.started_at.isoformat(timespec="seconds"),
            "ended_at": ended_at.isoformat(timespec="seconds"),
            "duration_s": round(
                (ended_at - self.started_at).total_seconds(), 1
            ),
            "csv_file": self.path,
            "source": self.source,
            "metadata": self.metadata,
            "statistics": self.stats.as_dict(),
        }
        if extra:
            result.update(extra)
        return result
