"""Workout definitions and built-in interval programs."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Optional

from .protocol import format_seconds


@dataclass
class WorkoutStep:
    duration_s: int
    watts: int
    label: str = ""

    def __post_init__(self) -> None:
        self.duration_s = max(1, int(self.duration_s))
        self.watts = max(25, min(800, int(self.watts)))

    def to_dict(self) -> dict:
        return {
            "duration_s": self.duration_s,
            "watts": self.watts,
            "label": self.label,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "WorkoutStep":
        return cls(
            duration_s=int(data.get("duration_s", 60)),
            watts=int(data.get("watts", 100)),
            label=str(data.get("label", "")),
        )


@dataclass
class Workout:
    name: str = "Untitled workout"
    description: str = ""
    steps: list[WorkoutStep] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.steps = [
            s if isinstance(s, WorkoutStep) else WorkoutStep.from_dict(s)
            for s in self.steps
        ]

    @property
    def total_duration_s(self) -> int:
        return sum(s.duration_s for s in self.steps)

    @property
    def is_empty(self) -> bool:
        return not self.steps

    def step_at(self, elapsed_s: float) -> tuple[int, int, Optional[WorkoutStep]]:
        """Return (index, step_start_s, step) for an elapsed time."""
        if not self.steps:
            return -1, 0, None
        elapsed_s = max(0.0, float(elapsed_s))
        cursor = 0.0
        for idx, step in enumerate(self.steps):
            if elapsed_s < cursor + step.duration_s:
                return idx, int(cursor), step
            cursor += step.duration_s
        last = len(self.steps) - 1
        start = self.total_duration_s - self.steps[last].duration_s
        return last, start, self.steps[last]

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "description": self.description,
            "steps": [s.to_dict() for s in self.steps],
        }

    @classmethod
    def from_dict(cls, data: dict) -> "Workout":
        return cls(
            name=str(data.get("name", "Untitled workout")),
            description=str(data.get("description", "")),
            steps=[WorkoutStep.from_dict(s) for s in data.get("steps", [])],
        )

    def save(self, path: str) -> None:
        with open(path, "w", encoding="utf-8") as fh:
            json.dump(self.to_dict(), fh, indent=2, ensure_ascii=False)

    @classmethod
    def load(cls, path: str) -> "Workout":
        with open(path, "r", encoding="utf-8") as fh:
            return cls.from_dict(json.load(fh))

    def copy(self) -> "Workout":
        return Workout.from_dict(self.to_dict())

    def summary(self) -> str:
        return (
            f"{self.name}: {len(self.steps)} steps, "
            f"{format_seconds(self.total_duration_s)}"
        )


def _constant(name: str, duration_s: int, watts: int) -> Workout:
    return Workout(
        name=name,
        description="Constant load",
        steps=[WorkoutStep(duration_s, watts, "Constant")],
    )


def _intervals_4x4() -> Workout:
    steps = [WorkoutStep(600, 100, "Warm-up")]
    for i in range(4):
        steps.append(WorkoutStep(240, 220, f"Interval {i + 1}"))
        steps.append(WorkoutStep(180, 120, f"Recovery {i + 1}"))
    steps.append(WorkoutStep(300, 90, "Cool-down"))
    return Workout(
        name="Warm-up + 4 x 4 min",
        description="Classic 4 x 4 minute interval session with recovery",
        steps=steps,
    )


def _pyramid() -> Workout:
    return Workout(
        name="Pyramid 20 min",
        description="5 minute warm-up, 2 minute steps up and down, 5 minute cool-down",
        steps=[
            WorkoutStep(300, 100, "Warm-up"),
            WorkoutStep(120, 150, "Step 1"),
            WorkoutStep(120, 200, "Step 2"),
            WorkoutStep(120, 250, "Step 3"),
            WorkoutStep(120, 200, "Step 4"),
            WorkoutStep(120, 150, "Step 5"),
            WorkoutStep(300, 90, "Cool-down"),
        ],
    )


def _ramp() -> Workout:
    steps = []
    for i in range(20):
        watts = 100 + i * 5
        steps.append(WorkoutStep(60, watts, f"Ramp {i + 1}/20"))
    return Workout(
        name="Ramp 20 min",
        description="20 minutes, 100 W to 195 W in 5 W steps",
        steps=steps,
    )


def _sweet_spot() -> Workout:
    steps = [WorkoutStep(300, 100, "Warm-up")]
    for i in range(3):
        steps.append(WorkoutStep(600, 200, f"Sweet spot {i + 1}"))
        steps.append(WorkoutStep(300, 120, f"Recovery {i + 1}"))
    steps.append(WorkoutStep(300, 90, "Cool-down"))
    return Workout(
        name="Sweet spot 3 x 10 min",
        description="Three 10 minute blocks at 200 W",
        steps=steps,
    )


def builtin_workouts() -> list[Workout]:
    return [
        _constant("Constant 30 min / 150 W", 1800, 150),
        _constant("Constant 60 min / 150 W", 3600, 150),
        _intervals_4x4(),
        _pyramid(),
        _ramp(),
        _sweet_spot(),
    ]
