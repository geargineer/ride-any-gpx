"""Small persistent settings store (JSON in XDG config dir)."""

from __future__ import annotations

import json
import os
from typing import Any, Dict

import re

from .free_roam import (
    DEFAULT_ALLOWED_HIGHWAYS,
    DEFAULT_GPX_ROUTE_COLOR,
    DEFAULT_ROUTE_COLOR,
    HIGHWAY_TYPES,
)
from .resistance import (
    DEFAULT_FORMULA,
    DEFAULT_GRADE_WINDOW_M,
    DEFAULT_GEAR_ROLLOUTS_M,
    DEFAULT_START_GEAR,
    MIN_GRADE_WINDOW_M,
)


def config_dir() -> str:
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.expanduser("~/.config")
    return os.path.join(base, "daum_ergometer")


def config_path() -> str:
    return os.path.join(config_dir(), "settings.json")


DEFAULTS: Dict[str, Any] = {
    "last_gpx_dir": "",
    "last_gpx_file": "",
    "route_color": DEFAULT_ROUTE_COLOR,
    "gpx_route_color": DEFAULT_GPX_ROUTE_COLOR,
    "free_roam": {
        "allowed_highways": list(DEFAULT_ALLOWED_HIGHWAYS),
    },
    "auto_load_last_gpx": False,
    "gpx_split_view": False,
    "gpx_center_map": True,
    "gpx_map_refresh_hz": 2,
    "gpx_mapillary_refresh_hz": 0.2,
    "gpx_auto_tile_download_s": 10,
    "altitude_resistance": {
        "formula": DEFAULT_FORMULA,
        "gear_rollouts_m": list(DEFAULT_GEAR_ROLLOUTS_M),
        "gear_start": DEFAULT_START_GEAR,
        "gear_current": DEFAULT_START_GEAR,
        "virtual_cadence_rpm": 90,
        "grade_window_m": DEFAULT_GRADE_WINDOW_M,
    },
    "gpx_dialog": {
        "width": 920,
        "height": 560,
        "hide_dotfiles": True,
    },
    "mapillary": {
        "access_token": "",
        "radius_m": 60,
        "auto_fetch": True,
    },
    "user_profile": {
        "person": 0,
        "age": 35,
        "gender": "Unknown",
        "height_cm": 175,
        "weight_kg": 75,
        "body_fat_pct": 0,
        "performance_level": 0,
        "training_frequency": 3,
        "limit_watts": 0,
        "limit_pulse": 0,
        "limit_time_min": 0,
        "limit_distance_km": 0,
        "limit_kcal": 0,
        "power_w": 180,
    },
}


# Previous default formula; migrate stored configs that were never customized.
LEGACY_DEFAULT_FORMULA = "m * 9.81 * v * p + 50 + m * v * v * 0.001"


def _deep_merge(default: Dict[str, Any], data: Dict[str, Any]) -> Dict[str, Any]:
    out = dict(default)
    for k, v in data.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def load_settings() -> Dict[str, Any]:
    path = config_path()
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if not isinstance(data, dict):
            data = {}
    except Exception:
        data = {}
    settings = _deep_merge(DEFAULTS, data)
    color_re = r"#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6}|[0-9a-fA-F]{9}|[0-9a-fA-F]{12})"
    color = str(settings.get("route_color") or "")
    if not re.fullmatch(color_re, color):
        settings["route_color"] = DEFAULT_ROUTE_COLOR
    gpx_color = str(settings.get("gpx_route_color") or "")
    if not re.fullmatch(color_re, gpx_color):
        settings["gpx_route_color"] = DEFAULT_GPX_ROUTE_COLOR
    fr = settings.get("free_roam")
    if not isinstance(fr, dict):
        fr = {}
        settings["free_roam"] = fr
    highways = fr.get("allowed_highways")
    if isinstance(highways, list):
        fr["allowed_highways"] = [str(h) for h in highways if str(h) in HIGHWAY_TYPES]
    else:
        fr["allowed_highways"] = list(DEFAULT_ALLOWED_HIGHWAYS)
    alt = settings.get("altitude_resistance")
    if isinstance(alt, dict):
        if str(alt.get("formula", "")).strip() == LEGACY_DEFAULT_FORMULA:
            alt["formula"] = DEFAULT_FORMULA
        # Very short windows (<100 m) amplify DEM noise; migrate legacy 0/20 m
        # values to the new default while keeping explicit larger user values.
        try:
            if int(alt.get("grade_window_m", DEFAULT_GRADE_WINDOW_M)) < MIN_GRADE_WINDOW_M:
                alt["grade_window_m"] = DEFAULT_GRADE_WINDOW_M
        except (TypeError, ValueError):
            alt["grade_window_m"] = DEFAULT_GRADE_WINDOW_M
    return settings


def save_settings(settings: Dict[str, Any]) -> None:
    path = config_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(settings, fh, indent=2, ensure_ascii=False)
        fh.write("\n")
    os.replace(tmp, path)


def update_settings(patch: Dict[str, Any]) -> Dict[str, Any]:
    settings = load_settings()
    settings = _deep_merge(settings, patch)
    save_settings(settings)
    return settings
