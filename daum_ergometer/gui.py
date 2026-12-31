"""Tkinter GUI for the DAUM 8008 TRS ergometer.

The GUI is intentionally dependency-light: Tkinter (python3-tk) plus pyserial.
It talks to the bike through :class:`daum_ergometer.worker.ErgometerWorker`.
"""

from __future__ import annotations

import io
import logging
import math
import os
import queue
import re
import subprocess
import tempfile
import threading
import time
import webbrowser
import tkinter as tk
from collections import deque
from datetime import datetime
from pathlib import Path
from tkinter import colorchooser, filedialog, font as tkfont, messagebox, ttk
from typing import Any, Optional

from .protocol import (
    PULSE_STATE_NAMES,
    PROGRAM_NAMES,
    PersonData,
    RunData,
    format_seconds,
)
from .recorder import TrainingRecorder, safe_filename
from .worker import ErgometerWorker
from .virtual_rider import VirtualRiderWorker
from .workouts import Workout, WorkoutStep, builtin_workouts
from .gpx import GpxPoint, GpxRoute, enrich_route_elevation, haversine_m, load_gpx
from .free_roam import (
    DEFAULT_ALLOWED_HIGHWAYS,
    DEFAULT_GPX_ROUTE_COLOR,
    DEFAULT_ROUTE_COLOR,
    HIGHWAY_TYPES,
    FreeRoamRide,
    FreeRoamRouteAdapter,
    OsmNetwork,
    apply_gpx_elevations,
    build_dem_grid,
    default_osm_cache_dir,
    enrich_node_elevations,
    fetch_osm_area,
    route_point_metrics,
    route_project_point,
    route_tolerance_m,
)
from .osm_map import (
    TILE_SIZE,
    bounds_for_center_view,
    bounds_for_points,
    choose_zoom,
    default_cache_dir,
    download_tiles,
    is_off_center,
    latlon_to_pixel,
    tile_path,
    tile_to_latlon,
    tiles_for_bounds,
)
from .settings import load_settings, update_settings
from .mapillary import get_access_token, fetch_best_image, jpeg_to_tk_compatible_bytes, bearing_deg
from .ip_radio import (
    RadioPlayer,
    RegionInfo,
    Station,
    available_player,
    region_for_coords,
    search_radius_m,
    search_stations,
)
from .webcam import Webcam, fetch_image, nearest_webcam, scale_ratio
from .resistance import (
    DEFAULT_FORMULA,
    DEFAULT_GRADE_WINDOW_M,
    DEFAULT_GEAR_ROLLOUTS_M,
    DEFAULT_START_GEAR,
    GEAR_COUNT,
    MAX_GRADE_WINDOW_M,
    MAX_RESISTANCE_WATTS,
    MIN_GRADE_WINDOW_M,
    MIN_RESISTANCE_WATTS,
    FormulaError,
    evaluate_compiled_formula,
    lowpass_speed,
    speed_from_gear,
    speed_kmh_to_ms,
    validate_formula,
)

log = logging.getLogger(__name__)

# --------------------------------------------------------------------------
# palette
# --------------------------------------------------------------------------
BG = "#151a21"
PANEL = "#1f2630"
PANEL_2 = "#28313d"
BORDER = "#35404e"
FG = "#e8edf4"
MUTED = "#8d99aa"
ACCENT = "#4aa8ff"
GREEN = "#3ddc84"
RED = "#ff5f5f"
YELLOW = "#ffc857"
CYAN = "#5ee0d6"
PINK = "#ff7ab6"
LIGHT_BLUE = "#8fd3ff"

# ttk.Button has no -height option in Tk 8.6; vertical padding gives ~3x height.
GEAR_BUTTON_PADDING = (8, 24)

MAPILLARY_REFRESH_CHOICES = ("0.05", "0.1", "0.2", "0.5", "1", "2", "3", "5", "10")
WEBCAM_NEAREST_CHECK_S = 120  # re-check for a nearer public webcam every 2 minutes
# Distinct colours for junction numbers 0..9 and the matching way legs
CROSSING_COLORS = (
    "#ff5f5f",  # 0 red (turn around)
    "#ffc857",  # 1 amber
    "#3ddc84",  # 2 green
    "#4aa8ff",  # 3 blue
    "#c084fc",  # 4 purple
    "#ff7ab6",  # 5 pink
    "#5ee0d6",  # 6 cyan
    "#f97316",  # 7 orange
    "#a3e635",  # 8 lime
    "#e879f9",  # 9 magenta
)
# Free-Roam OSM coverage / prefetch along the loaded GPX route
FR_AREA_COVER_RADIUS_M = 700.0
FR_PREFETCH_AHEAD_M = 3500.0
FR_PREFETCH_SPACING_M = 1000.0
FR_PREFETCH_POLL_S = 3.0


def latest_source_update() -> datetime:
    """Return the newest modification time of the Python source files."""
    root = Path(__file__).resolve().parent.parent
    newest = 0.0
    for path in root.rglob("*.py"):
        if any(
            part in {"__pycache__", "build", "dist"} or part.startswith(".")
            for part in path.parts
        ):
            continue
        try:
            newest = max(newest, path.stat().st_mtime)
        except OSError:
            pass
    if newest <= 0:
        newest = Path(__file__).stat().st_mtime
    return datetime.fromtimestamp(newest)


class MetricTile(tk.Frame):
    def __init__(
        self,
        parent: tk.Misc,
        title: str,
        unit: str = "",
        big: bool = False,
        accent: str = FG,
    ) -> None:
        super().__init__(
            parent,
            bg=PANEL,
            highlightbackground=BORDER,
            highlightthickness=1,
            bd=0,
        )
        self.columnconfigure(0, weight=1)
        self.accent = accent

        tk.Label(
            self,
            text=title.upper(),
            bg=PANEL,
            fg=MUTED,
            font=("DejaVu Sans", 8, "bold"),
            anchor="w",
        ).grid(row=0, column=0, sticky="ew", padx=12, pady=(8, 0))

        self.value_label = tk.Label(
            self,
            text="--",
            bg=PANEL,
            fg=accent,
            font=("DejaVu Sans", 34 if big else 22, "bold"),
            anchor="w",
        )
        self.value_label.grid(row=1, column=0, sticky="w", padx=12)

        self.unit_label = tk.Label(
            self,
            text=unit,
            bg=PANEL,
            fg=MUTED,
            font=("DejaVu Sans", 9),
            anchor="w",
        )
        self.unit_label.grid(row=2, column=0, sticky="w", padx=12, pady=(0, 8))

    def set(self, value: Any, unit: Optional[str] = None) -> None:
        self.value_label.config(text=str(value))
        if unit is not None:
            self.unit_label.config(text=unit)

    def set_color(self, color: str) -> None:
        self.value_label.config(fg=color)


class DaumApp(tk.Tk):
    def __init__(self) -> None:
        super().__init__()
        self.title("DAUM 8008 TRS - Ergometer Control")
        self.geometry("1280x880")
        self.minsize(1080, 720)
        self.configure(bg=BG)
        self.protocol("WM_DELETE_WINDOW", self._on_close)

        # runtime state
        self.events: "queue.Queue[tuple[str, Any]]" = queue.Queue()
        self.worker: Optional[ErgometerWorker] = None
        self.connected = False
        self.in_control = False
        self.last_data: Optional[RunData] = None
        self.last_data_time = 0.0
        self.target_watts = 100
        self.recorder: Optional[TrainingRecorder] = None
        self._recorder_started_by_workout = False
        self._record_error_logged = False
        self.chart_data: deque[tuple[float, float, float, int]] = deque(maxlen=1200)

        # workout state
        self.workout: Optional[Workout] = None
        self.workout_running = False
        self.workout_paused = False
        self.workout_start = 0.0
        self.workout_pause_start = 0.0
        self.workout_step_idx = -1

        # gpx route state
        self.gpx_route: Optional[GpxRoute] = None
        self.gpx_running = False
        self.gpx_paused = False
        self.gpx_start_distance_km = 0.0
        self.gpx_start_route_m = 0.0
        self.gpx_distance_m = 0.0
        self.gpx_last_applied_watts: Optional[int] = None
        self.gpx_last_apply_time = 0.0
        self._filtered_speed_kmh: Optional[float] = None
        self._speed_filter_time: Optional[float] = None
        self._map_view: Optional[dict[str, float]] = None
        self.virtual_mode = False
        self.virtual_ride_active = False

        # map state
        self.gpx_map_zoom = 13
        self.gpx_map_auto_zoom = True
        self.gpx_map_center: Optional[tuple[float, float]] = None  # lat, lon
        self._gpx_map_drag_last: Optional[tuple[int, int]] = None
        self._map_photo_cache: dict[tuple[int, int, int], Any] = {}
        self._map_tile_missing: set[tuple[int, int, int]] = set()
        self._map_render_key: Optional[tuple] = None

        self._build_variables()
        self._build_style()
        self._build_ui()
        self.bind("<KeyPress>", self._on_gear_shortcut)
        self._refresh_ports()

        self.after(50, self._poll_events)
        self.after(100, self._poll_radio_queue)
        self.after(100, self._poll_webcam_queue)
        self.after(1000, self._tick_webcam)
        self.after(250, self._tick_workout)
        self.after(500, self._redraw_chart)
        self._log("Ready. Select a serial port (or SIMULATION) and press Connect.")

    # ------------------------------------------------------------------ setup
    def _build_variables(self) -> None:
        self.port_var = tk.StringVar(value="SIMULATION")
        self.status_var = tk.StringVar(value="Disconnected")
        self.info_var = tk.StringVar(value="")
        self.bottom_var = tk.StringVar(value="Not connected")

        self.target_var = tk.IntVar(value=100)
        self.gear_var = tk.IntVar(value=1)
        self.program_var = tk.StringVar(value=PROGRAM_NAMES[0])
        self.pulse_limit_var = tk.IntVar(value=150)
        self.speed_limit_var = tk.IntVar(value=30)

        self.auto_record_var = tk.BooleanVar(value=True)
        self.raw_log_var = tk.BooleanVar(value=False)

        self.person_var = tk.IntVar(value=0)
        self.age_var = tk.IntVar(value=35)
        self.gender_var = tk.StringVar(value="Unknown")
        self.height_var = tk.IntVar(value=175)
        self.weight_var = tk.IntVar(value=75)
        self.bodyfat_var = tk.IntVar(value=0)
        self.perf_var = tk.IntVar(value=0)
        self.freq_var = tk.IntVar(value=3)
        self.limit_watts_var = tk.IntVar(value=0)
        self.limit_pulse_var = tk.IntVar(value=0)
        self.limit_time_var = tk.IntVar(value=0)
        self.limit_dist_var = tk.IntVar(value=0)
        self.limit_kcal_var = tk.IntVar(value=0)
        self.virtual_power_var = tk.IntVar(value=180)

        self.workout_name_var = tk.StringVar(value="My workout")
        self.workout_desc_var = tk.StringVar(value="")
        self.step_duration_var = tk.StringVar(value="05:00")
        self.step_watts_var = tk.IntVar(value=150)
        self.step_label_var = tk.StringVar(value="Step")
        self.template_var = tk.StringVar(value=builtin_workouts()[0].name)
        self.workout_status_var = tk.StringVar(value="No workout running")
        self.workout_steps: list[WorkoutStep] = []

        self.record_folder_var = tk.StringVar(
            value=os.path.expanduser("~/DaumTraining")
        )
        self.record_base_var = tk.StringVar(value="daum_training")
        self.record_notes_var = tk.StringVar(value="")
        self.record_file_var = tk.StringVar(value="not recording")
        self.record_stats_var = tk.StringVar(value="No samples yet")

        self.language_var = tk.StringVar(value="English")
        self.person_block_var = tk.IntVar(value=0)

        # GPX route mode
        self.gpx_file_var = tk.StringVar(value="No GPX loaded")
        self.gpx_name_var = tk.StringVar(value="-")
        self.gpx_status_var = tk.StringVar(value="No GPX route loaded")
        self.gpx_distance_offset_var = tk.DoubleVar(value=0.0)
        self.virtual_ride_status_var = tk.StringVar(value="Not running")

        # Resistance Calculation (global): formula + 10 gear rollouts
        self.resistance_formula_var = tk.StringVar(value=DEFAULT_FORMULA)
        self.resistance_calc_var = tk.StringVar(value="Resistance: -- W")
        self.resistance_status_var = tk.StringVar(value=f"Formula: {DEFAULT_FORMULA}")
        self.gear_start_var = tk.IntVar(value=DEFAULT_START_GEAR)
        self.gear_current_var = tk.IntVar(value=DEFAULT_START_GEAR)
        self.gear_rollout_vars: list[tk.DoubleVar] = [
            tk.DoubleVar(value=r) for r in DEFAULT_GEAR_ROLLOUTS_M
        ]
        self.gear_live_var = tk.StringVar(value="Gear --  v 0.0 km/h")
        self.gear_badge_var = tk.StringVar(value=f"GEAR {DEFAULT_START_GEAR}")
        self.virtual_cadence_var = tk.IntVar(value=90)
        self.grade_window_var = tk.IntVar(value=int(DEFAULT_GRADE_WINDOW_M))
        self._formula_compiled_expr: Optional[str] = None
        self._formula_code = None
        self._formula_status_key = None

        # Map / OpenTopoMap
        self.gpx_map_cache_var = tk.StringVar(value=default_cache_dir())
        self.gpx_map_zoom_var = tk.IntVar(value=13)
        self.gpx_map_status_var = tk.StringVar(value="Load a GPX track, then download map tiles for offline use.")
        self.gpx_reverse_var = tk.BooleanVar(value=False)
        self.gpx_auto_load_var = tk.BooleanVar(value=False)
        self.gpx_center_map_var = tk.BooleanVar(value=True)
        self.gpx_map_refresh_var = tk.StringVar(value="2")
        self.gpx_mapillary_refresh_var = tk.StringVar(value="0.2")
        self.gpx_auto_tile_download_var = tk.IntVar(value=10)
        self._map_redraw_after_id: Optional[str] = None
        self._tile_download_queue: "queue.Queue[tuple]" = queue.Queue()
        self._tile_download_inflight = False
        self._last_auto_tile_download_time = 0.0
        self._elevation_queue: "queue.Queue[tuple]" = queue.Queue()
        self._elevation_gen = 0
        self._pending_elevation_remember = False
        self._map_context_menu_xy: Optional[tuple[int, int]] = None
        # Shared between the Webcam tab and the GPX panel
        self.webcam_status_var = tk.StringVar(
            value="Nearest public webcam is searched automatically for the current map region."
        )

        # persistent UI settings
        settings = load_settings()
        gpx_dialog = settings.get("gpx_dialog", {}) if isinstance(settings, dict) else {}
        self.gpx_last_dir = str(settings.get("last_gpx_dir") or os.path.expanduser("~"))
        self.gpx_last_file = str(settings.get("last_gpx_file") or "")
        self.gpx_auto_load_var.set(bool(settings.get("auto_load_last_gpx", False)))
        self.gpx_split_view_var = tk.BooleanVar(value=bool(settings.get("gpx_split_view", False)))
        self.gpx_center_map_var.set(bool(settings.get("gpx_center_map", True)))
        try:
            hz = max(1, min(10, int(settings.get("gpx_map_refresh_hz", 2))))
        except Exception:
            hz = 2
        self.gpx_map_refresh_var.set(str(hz))
        try:
            mhz = float(settings.get("gpx_mapillary_refresh_hz", 0.2))
            nearest = min(MAPILLARY_REFRESH_CHOICES, key=lambda c: abs(float(c) - mhz))
        except Exception:
            nearest = "0.2"
        self.gpx_mapillary_refresh_var.set(nearest)
        try:
            auto_s = max(0, min(600, int(settings.get("gpx_auto_tile_download_s", 10))))
        except Exception:
            auto_s = 10
        self.gpx_auto_tile_download_var.set(auto_s)
        try:
            self.gpx_dialog_width = max(500, int(gpx_dialog.get("width", 920)))
            self.gpx_dialog_height = max(300, int(gpx_dialog.get("height", 560)))
        except Exception:
            self.gpx_dialog_width, self.gpx_dialog_height = 920, 560
        self.gpx_hide_dotfiles_var = tk.BooleanVar(value=bool(gpx_dialog.get("hide_dotfiles", True)))

        # Free-Roam settings and ride state
        self.route_color_var = tk.StringVar(
            value=str(settings.get("route_color") or DEFAULT_ROUTE_COLOR)
        )
        self.gpx_route_color_var = tk.StringVar(
            value=str(settings.get("gpx_route_color") or DEFAULT_GPX_ROUTE_COLOR)
        )
        fr_cfg = (settings.get("free_roam") or {}) if isinstance(settings, dict) else {}
        fr_allowed = set(fr_cfg.get("allowed_highways") or DEFAULT_ALLOWED_HIGHWAYS)
        self.free_roam_highway_vars: dict[str, tk.BooleanVar] = {
            hw: tk.BooleanVar(value=hw in fr_allowed) for hw in HIGHWAY_TYPES
        }
        self.free_roam_network: Optional[OsmNetwork] = None
        self.free_roam_ride: Optional[FreeRoamRide] = None
        self.free_roam_running = False
        self.free_roam_paused = False
        self.free_roam_center: Optional[tuple[float, float]] = None
        self._fr_context_menu_xy: Optional[tuple[int, int]] = None
        self._fr_start_point: Optional[tuple[float, float]] = None
        self._fr_coords_auto_from_gpx = False
        self._fr_take_next_gpx_start = False
        self._fr_view_auto_gpx = True
        self._fr_gpx_route_left = False
        self._fr_gpx_dist_baseline = 0.0
        self._fr_loaded_centers: list[tuple[float, float]] = []
        self._fr_pending_request: Optional[dict] = None
        self._fr_last_prefetch_check = 0.0
        self._fr_prefetch_failures = 0
        self._fr_gpx_map_mode = True
        self._fr_choice_toast: Optional[dict] = None
        self._fr_dead_end_announced = False
        self._fr_auto_paused_dead_end = False
        self._fr_start_distance_km = 0.0
        self._fr_recorder_started = False
        self._fr_virtual_started = False
        self.free_roam_lat_var = tk.StringVar(value="")
        self.free_roam_lon_var = tk.StringVar(value="")
        self.free_roam_status_var = tk.StringVar(
            value="Load an OSM area to start free-roaming on streets and cyclepaths."
        )
        self.free_roam_crossing_var = tk.StringVar(value="No crossing")
        self.free_roam_elev_status_var = tk.StringVar(value="Elevation: --")
        self.free_roam_last_applied_watts: Optional[int] = None
        self.free_roam_last_apply_time = 0.0
        self._fr_last_traveled_m = 0.0
        self._fr_last_frame_time: Optional[float] = None
        self._fr_map_render_key: Optional[tuple] = None
        self._fr_map_zoom = 16
        self._fr_map_view: Optional[dict[str, float]] = None
        self._fr_queue: "queue.Queue[tuple]" = queue.Queue()
        self._fr_load_gen = 0
        self._fr_load_inflight = False
        self._fr_crossing_buttons: list[ttk.Button] = []
        self._fr_crossing_choice_count = -1
        self._fr_crossing_waiting = False
        self._fr_crossing_node: Optional[int] = None
        self._fr_info_text = ""
        self._fr_mini_profile_width = 340
        self._fr_mini_profile_height = 92
        self._fr_last_profile_draw = 0.0
        self._fr_last_center_time = 0.0
        self._fr_skipping_crossing = False

        # Saved user profile (also used by the virtual rider)
        user_profile = settings.get("user_profile", {}) if isinstance(settings, dict) else {}
        self._apply_saved_user_profile(user_profile)
        self._apply_saved_altitude_settings(settings.get("altitude_resistance", {}))

        # Mapillary
        mapillary_cfg = settings.get("mapillary", {}) if isinstance(settings, dict) else {}
        self.mapillary_token_var = tk.StringVar(value=str(mapillary_cfg.get("access_token") or ""))
        try:
            self.mapillary_radius_m = max(10, min(500, int(mapillary_cfg.get("radius_m", 60))))
        except Exception:
            self.mapillary_radius_m = 60
        self.mapillary_radius_var = tk.IntVar(value=self.mapillary_radius_m)
        self.mapillary_auto_var = tk.BooleanVar(value=bool(mapillary_cfg.get("auto_fetch", True)))
        self.mapillary_status_var = tk.StringVar(value="Mapillary: load a GPX route and set access token to fetch street imagery.")
        self._mapillary_photo = None
        self._fr_mapillary_photo = None
        # Separate fetch state per pane: GPX and Free-Roam must never cancel or
        # starve each other's Mapillary updates.
        self._mapillary_state: dict[str, dict] = {
            pane: {"key": None, "inflight": False, "gen": 0,
                   "last_auto": 0.0, "image_path": None,
                   "base_photo": None, "meta": None, "how": ""}
            for pane in ("gpx", "free_roam")
        }
        self._mapillary_queue: queue.Queue = queue.Queue()
        self._gpx_panes_in_split: Optional[bool] = None

        # IP-Radio (region-aware station list + external player)
        self._radio_player = RadioPlayer()
        self._radio_region: Optional[RegionInfo] = None
        self._radio_region_key = ""
        self._radio_stations: list[Station] = []
        self._radio_queue: "queue.Queue[tuple]" = queue.Queue()
        self._radio_gen = 0
        self._radio_inflight = False

        # Webcam (nearest public webcam for the current map position)
        self._webcam_queue: "queue.Queue[tuple]" = queue.Queue()
        self._webcam_search_gen = 0
        self._webcam_image_gen = 0
        self._webcam_search_inflight = False
        self._webcam_image_inflight = False
        self._webcam_current: Optional[Webcam] = None
        self._webcam_candidates: list[Webcam] = []
        self._webcam_tab_photo = None
        self._webcam_gpx_photo = None
        self._webcam_last_bytes: Optional[bytes] = None
        self._webcam_redisplay_after = None
        self._webcam_last_search_ts = 0.0
        self._webcam_last_image_ts = 0.0
        self._webcam_last_pos_key = ""
        self._webcam_pos_dirty = False
        self._webcam_active = False
        self._webcam_last_error = ""

    def _apply_saved_user_profile(self, profile: dict) -> None:
        """Restore the locally saved user profile into the UI variables."""
        if not isinstance(profile, dict):
            return
        mapping = {
            "person": self.person_var,
            "age": self.age_var,
            "gender": self.gender_var,
            "height_cm": self.height_var,
            "weight_kg": self.weight_var,
            "body_fat_pct": self.bodyfat_var,
            "performance_level": self.perf_var,
            "training_frequency": self.freq_var,
            "limit_watts": self.limit_watts_var,
            "limit_pulse": self.limit_pulse_var,
            "limit_time_min": self.limit_time_var,
            "limit_distance_km": self.limit_dist_var,
            "limit_kcal": self.limit_kcal_var,
            "power_w": self.virtual_power_var,
        }
        for key, var in mapping.items():
            if key not in profile:
                continue
            try:
                var.set(profile[key])
            except Exception:
                pass

    def _apply_saved_altitude_settings(self, cfg: dict) -> None:
        """Restore global altitude-resistance settings (independent of person slot)."""
        if not isinstance(cfg, dict):
            return
        formula = str(cfg.get("formula") or "").strip()
        if formula:
            self.resistance_formula_var.set(formula)
        self._formula_compiled_expr = None
        self._formula_code = None
        self._formula_status_key = None
        rollouts = cfg.get("gear_rollouts_m")
        if isinstance(rollouts, (list, tuple)) and len(rollouts) == GEAR_COUNT:
            for var, value in zip(self.gear_rollout_vars, rollouts):
                try:
                    var.set(max(0.0, float(value)))
                except (TypeError, ValueError):
                    pass
        try:
            start = max(1, min(GEAR_COUNT, int(cfg.get("gear_start", DEFAULT_START_GEAR))))
        except (TypeError, ValueError):
            start = DEFAULT_START_GEAR
        self.gear_start_var.set(start)
        try:
            current = max(1, min(GEAR_COUNT, int(cfg.get("gear_current", start))))
        except (TypeError, ValueError):
            current = start
        self.gear_current_var.set(current)
        self.gear_badge_var.set(f"GEAR {current}/{GEAR_COUNT}")
        try:
            self.virtual_cadence_var.set(max(0, min(180, int(cfg.get("virtual_cadence_rpm", 90)))))
        except (TypeError, ValueError):
            self.virtual_cadence_var.set(90)
        try:
            self.grade_window_var.set(max(MIN_GRADE_WINDOW_M, min(
                MAX_GRADE_WINDOW_M,
                int(cfg.get("grade_window_m", DEFAULT_GRADE_WINDOW_M)),
            )))
        except (TypeError, ValueError):
            self.grade_window_var.set(int(DEFAULT_GRADE_WINDOW_M))

    def _collect_altitude_settings(self) -> dict:
        rollouts = []
        for idx, var in enumerate(self.gear_rollout_vars):
            try:
                rollouts.append(round(max(0.0, float(var.get())), 3))
            except (TypeError, ValueError):
                rollouts.append(DEFAULT_GEAR_ROLLOUTS_M[idx])
        start = max(1, min(GEAR_COUNT, self._get_int(self.gear_start_var, DEFAULT_START_GEAR)))
        current = max(1, min(GEAR_COUNT, self._get_int(self.gear_current_var, start)))
        formula = self.resistance_formula_var.get().strip() or DEFAULT_FORMULA
        return {
            "formula": formula,
            "gear_rollouts_m": rollouts,
            "gear_start": start,
            "gear_current": current,
            "virtual_cadence_rpm": max(0, min(180, self._get_int(self.virtual_cadence_var, 90))),
            "grade_window_m": self._grade_window_m(),
        }

    def _map_refresh_hz(self) -> int:
        try:
            return max(1, min(10, int(self.gpx_map_refresh_var.get())))
        except Exception:
            return 2

    def _mapillary_refresh_hz(self) -> float:
        try:
            hz = float(self.gpx_mapillary_refresh_var.get())
            return max(0.05, min(10.0, hz))
        except Exception:
            return 0.2

    def _auto_tile_download_s(self) -> int:
        try:
            return max(0, min(600, int(self.gpx_auto_tile_download_var.get())))
        except Exception:
            return 10

    def _build_style(self) -> None:
        style = ttk.Style(self)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass

        style.configure("TFrame", background=BG)
        style.configure("Panel.TFrame", background=PANEL)
        style.configure("TLabel", background=BG, foreground=FG)
        style.configure("Muted.TLabel", background=BG, foreground=MUTED)
        style.configure("Panel.TLabel", background=PANEL, foreground=FG)
        style.configure(
            "TButton",
            background=PANEL_2,
            foreground=FG,
            borderwidth=1,
            focusthickness=0,
            padding=(10, 6),
        )
        style.map(
            "TButton",
            background=[("active", BORDER), ("disabled", PANEL)],
            foreground=[("disabled", MUTED)],
        )
        style.configure(
            "Accent.TButton",
            background=ACCENT,
            foreground="#07121f",
            padding=(14, 7),
            borderwidth=0,
        )
        style.map("Accent.TButton", background=[("active", "#76bdff")])
        style.configure(
            "Danger.TButton",
            background=RED,
            foreground="#1a0505",
            padding=(14, 8),
            borderwidth=0,
        )
        style.map("Danger.TButton", background=[("active", "#ff8888")])
        style.configure("TNotebook", background=BG, borderwidth=0)
        style.configure(
            "TNotebook.Tab",
            background=PANEL,
            foreground=MUTED,
            padding=(18, 9),
            borderwidth=0,
        )
        style.map(
            "TNotebook.Tab",
            background=[("selected", PANEL_2)],
            foreground=[("selected", FG)],
        )
        style.configure(
            "Treeview",
            background=PANEL,
            fieldbackground=PANEL,
            foreground=FG,
            rowheight=26,
            borderwidth=0,
        )
        style.configure(
            "Treeview.Heading",
            background=PANEL_2,
            foreground=FG,
            padding=(6, 6),
        )
        style.map(
            "Treeview",
            background=[("selected", ACCENT)],
            foreground=[("selected", "#07121f")],
        )
        style.configure(
            "TEntry",
            fieldbackground=PANEL_2,
            foreground=FG,
            insertcolor=FG,
            padding=4,
        )
        style.configure(
            "TSpinbox",
            fieldbackground=PANEL_2,
            foreground=FG,
            arrowcolor=FG,
            padding=4,
        )
        style.configure(
            "TCombobox",
            fieldbackground=PANEL_2,
            foreground=FG,
            padding=4,
        )
        style.map(
            "TCombobox",
            fieldbackground=[("readonly", PANEL_2)],
            foreground=[("readonly", FG)],
        )
        style.configure("TCheckbutton", background=BG, foreground=FG)
        style.configure("Panel.TCheckbutton", background=PANEL, foreground=FG)
        style.configure("Horizontal.TProgressbar", background=ACCENT,
                        troughcolor=PANEL_2, borderwidth=0)

    def _section(self, parent: tk.Misc, title: str) -> tk.Frame:
        outer = tk.Frame(
            parent,
            bg=PANEL,
            highlightbackground=BORDER,
            highlightthickness=1,
            bd=0,
        )
        outer.pack(fill="x", pady=(0, 10))
        inner = tk.Frame(outer, bg=PANEL)
        inner.pack(fill="both", expand=True, padx=12, pady=10)
        tk.Label(
            inner,
            text=title,
            bg=PANEL,
            fg=FG,
            font=("DejaVu Sans", 10, "bold"),
            anchor="w",
        ).pack(fill="x", pady=(0, 8))
        # Return a clean body frame.  The title is packed into ``inner``;
        # callers are then free to use either pack or grid inside ``body``.
        body = tk.Frame(inner, bg=PANEL)
        body.pack(fill="both", expand=True)
        return body

    def _build_ui(self) -> None:
        self._build_source_info_bar()
        self._build_connection_bar()
        self.notebook = ttk.Notebook(self)
        self.notebook.pack(fill="both", expand=True, padx=10, pady=(10, 0))
        self._build_dashboard()
        self._build_workout_tab()
        self._build_gpx_tab()
        self._build_free_roam_tab()
        self._build_ip_radio_tab()
        self._build_webcam_tab()
        self._build_user_tab()
        self._build_cockpit_tab()
        self._build_recording_tab()
        self._build_status_bar()
        self.notebook.bind("<<NotebookTabChanged>>", self._on_main_tab_changed)

    def _build_source_info_bar(self) -> None:
        """Small line right above the connection status showing last source update."""
        bar = tk.Frame(self, bg=BG)
        bar.pack(fill="x")
        updated = latest_source_update().strftime("%Y-%m-%d %H:%M:%S")
        tk.Label(
            bar,
            text=f"Last source update: {updated}",
            bg=BG, fg=MUTED, font=("DejaVu Sans", 8), anchor="e",
        ).pack(fill="x", padx=14, pady=(2, 0))

    def _build_connection_bar(self) -> None:
        bar = tk.Frame(
            self,
            bg=PANEL,
            highlightbackground=BORDER,
            highlightthickness=1,
            bd=0,
        )
        bar.pack(fill="x")
        inner = tk.Frame(bar, bg=PANEL)
        inner.pack(fill="x", padx=14, pady=10)

        tk.Label(
            inner,
            text="DAUM 8008 TRS",
            bg=PANEL,
            fg=FG,
            font=("DejaVu Sans", 14, "bold"),
        ).pack(side="left")
        tk.Label(
            inner,
            text="RS232 / 9600 8N1",
            bg=PANEL,
            fg=MUTED,
            font=("DejaVu Sans", 9),
        ).pack(side="left", padx=(10, 22))

        self.port_combo = ttk.Combobox(
            inner, textvariable=self.port_var, width=24, state="normal"
        )
        self.port_combo.pack(side="left")
        ttk.Button(inner, text="Refresh", command=self._refresh_ports).pack(
            side="left", padx=(6, 6)
        )
        self.connect_button = ttk.Button(
            inner,
            text="Connect",
            style="Accent.TButton",
            command=self._toggle_connection,
        )
        self.connect_button.pack(side="left")

        right = tk.Frame(inner, bg=PANEL)
        right.pack(side="right")
        self.status_dot = tk.Label(
            right,
            text="\u25cf",
            bg=PANEL,
            fg=MUTED,
            font=("DejaVu Sans", 16),
        )
        self.status_dot.pack(side="left")
        tk.Label(
            right,
            textvariable=self.status_var,
            bg=PANEL,
            fg=FG,
            font=("DejaVu Sans", 10, "bold"),
        ).pack(side="left", padx=(4, 12))
        tk.Label(
            right,
            textvariable=self.info_var,
            bg=PANEL,
            fg=MUTED,
            font=("DejaVu Sans", 9),
        ).pack(side="left")

    def _build_status_bar(self) -> None:
        bar = tk.Frame(self, bg=BG)
        bar.pack(fill="x", padx=14, pady=(4, 8))
        tk.Label(
            bar,
            textvariable=self.bottom_var,
            bg=BG,
            fg=MUTED,
            font=("DejaVu Sans", 9),
            anchor="w",
        ).pack(side="left")
        tk.Label(
            bar,
            text="ERG control requires cockpit program 0",
            bg=BG,
            fg=MUTED,
            font=("DejaVu Sans", 9),
            anchor="e",
        ).pack(side="right")

    # -------------------------------------------------------------- dashboard
    def _build_dashboard(self) -> None:
        tab = ttk.Frame(self.notebook)
        self.notebook.add(tab, text="Dashboard")
        tab.columnconfigure(0, weight=1)
        tab.columnconfigure(1, weight=0)
        tab.rowconfigure(0, weight=0)
        tab.rowconfigure(1, weight=1)

        metrics = tk.Frame(tab, bg=BG)
        metrics.grid(row=0, column=0, sticky="nsew", padx=(12, 6), pady=12)
        for col in range(4):
            metrics.columnconfigure(col, weight=1, uniform="metric")
        metrics.rowconfigure(0, weight=1)
        metrics.rowconfigure(1, weight=1)

        self.tile_power = MetricTile(metrics, "Power", "W", big=True, accent=ACCENT)
        self.tile_hr = MetricTile(metrics, "Heart rate", "bpm", big=True, accent=RED)
        self.tile_cadence = MetricTile(metrics, "Cadence", "rpm", accent=GREEN)
        self.tile_speed = MetricTile(metrics, "Speed", "km/h", accent=CYAN)
        self.tile_distance = MetricTile(metrics, "Distance", "km")
        self.tile_time = MetricTile(metrics, "Training time", "")
        self.tile_energy = MetricTile(metrics, "Energy", "kJ")
        self.tile_gear = MetricTile(metrics, "Gear", "")
        self.tile_program = MetricTile(metrics, "Program", "")
        self.tile_person = MetricTile(metrics, "Person", "")
        self.tile_target = MetricTile(metrics, "Target power", "W", accent=YELLOW)
        self.tile_state = MetricTile(metrics, "Pedalling", "", accent=MUTED)

        self.tile_power.grid(row=0, column=0, columnspan=2, rowspan=2,
                             sticky="nsew", padx=4, pady=4)
        self.tile_hr.grid(row=0, column=2, columnspan=2, rowspan=2,
                          sticky="nsew", padx=4, pady=4)
        self.tile_cadence.grid(row=2, column=0, sticky="nsew", padx=4, pady=4)
        self.tile_speed.grid(row=2, column=1, sticky="nsew", padx=4, pady=4)
        self.tile_distance.grid(row=2, column=2, sticky="nsew", padx=4, pady=4)
        self.tile_time.grid(row=2, column=3, sticky="nsew", padx=4, pady=4)
        self.tile_energy.grid(row=3, column=0, sticky="nsew", padx=4, pady=4)
        self.tile_gear.grid(row=3, column=1, sticky="nsew", padx=4, pady=4)
        self.tile_program.grid(row=3, column=2, sticky="nsew", padx=4, pady=4)
        self.tile_person.grid(row=3, column=3, sticky="nsew", padx=4, pady=4)
        self.tile_target.grid(row=4, column=0, columnspan=2, sticky="nsew",
                              padx=4, pady=4)
        self.tile_state.grid(row=4, column=2, columnspan=2, sticky="nsew",
                             padx=4, pady=4)

        chart_frame = tk.Frame(
            tab,
            bg=PANEL,
            highlightbackground=BORDER,
            highlightthickness=1,
            bd=0,
        )
        chart_frame.grid(row=1, column=0, sticky="nsew", padx=(12, 6),
                         pady=(8, 12))
        chart_frame.columnconfigure(0, weight=1)
        chart_frame.rowconfigure(0, weight=1)
        self.chart = tk.Canvas(chart_frame, bg=PANEL, highlightthickness=0,
                               height=240)
        self.chart.grid(row=0, column=0, sticky="nsew")

        self._build_dashboard_controls(tab)

    def _build_dashboard_controls(self, tab: ttk.Frame) -> None:
        ctrl = tk.Frame(tab, bg=BG)
        ctrl.grid(row=0, column=1, rowspan=2, sticky="nsew", padx=(6, 12),
                  pady=12)
        ctrl.columnconfigure(0, weight=1)

        # --- manual ERG -----------------------------------------------------
        sec = self._section(ctrl, "Manual ERG control")
        row = tk.Frame(sec, bg=PANEL)
        row.pack(fill="x")
        tk.Label(row, text="Target power", bg=PANEL, fg=MUTED).pack(side="left")
        self.target_spin = ttk.Spinbox(
            row, from_=25, to=800, increment=5,
            textvariable=self.target_var, width=7,
        )
        self.target_spin.pack(side="left", padx=(8, 4))
        tk.Label(row, text="W", bg=PANEL, fg=MUTED).pack(side="left")

        self.target_scale = tk.Scale(
            sec,
            from_=25,
            to=800,
            resolution=5,
            orient="horizontal",
            variable=self.target_var,
            showvalue=False,
            bg=PANEL,
            fg=FG,
            troughcolor=PANEL_2,
            activebackground=ACCENT,
            highlightthickness=0,
            bd=0,
            command=lambda _v: self._update_target_tile(),
        )
        self.target_scale.pack(fill="x", pady=(8, 8))

        row = tk.Frame(sec, bg=PANEL)
        row.pack(fill="x")
        ttk.Button(row, text="-5 W", width=7,
                   command=lambda: self._adjust_watts(-5)).pack(side="left")
        ttk.Button(row, text="Apply", style="Accent.TButton",
                   command=self._apply_watts).pack(side="left", padx=6)
        ttk.Button(row, text="+5 W", width=7,
                   command=lambda: self._adjust_watts(5)).pack(side="left")

        row = tk.Frame(sec, bg=PANEL)
        row.pack(fill="x", pady=(8, 0))
        ttk.Button(row, text="Take control",
                   command=self._take_control).pack(side="left")
        ttk.Button(row, text="Release", command=self._release_control).pack(
            side="left", padx=6
        )
        self.control_label = tk.Label(
            row, text="not in control", bg=PANEL, fg=MUTED,
            font=("DejaVu Sans", 9, "bold")
        )
        self.control_label.pack(side="left", padx=6)

        # --- gear -----------------------------------------------------------
        sec = self._section(ctrl, "Gear")
        row = tk.Frame(sec, bg=PANEL)
        row.pack(fill="x")
        tk.Label(row, text="Gear (1-28)", bg=PANEL, fg=MUTED).pack(side="left")
        ttk.Spinbox(
            row, from_=1, to=28, increment=1,
            textvariable=self.gear_var, width=6,
        ).pack(side="left", padx=(8, 6))
        ttk.Button(row, text="Set", command=self._set_gear).pack(side="left")

        # --- cockpit program ------------------------------------------------
        sec = self._section(ctrl, "Cockpit program")
        self.program_combo = ttk.Combobox(
            sec, textvariable=self.program_var, values=PROGRAM_NAMES,
            state="readonly", width=36,
        )
        self.program_combo.pack(fill="x")
        row = tk.Frame(sec, bg=PANEL)
        row.pack(fill="x", pady=(8, 0))
        ttk.Button(row, text="Start program",
                   command=self._start_cockpit_program).pack(side="left")
        ttk.Button(row, text="Stop program",
                   command=self._stop_cockpit_program).pack(side="left", padx=6)
        tk.Label(
            sec,
            text="Watt control is only active in program 0 (free training).",
            bg=PANEL,
            fg=MUTED,
            wraplength=330,
            justify="left",
            font=("DejaVu Sans", 8),
        ).pack(fill="x", pady=(6, 0))

        # --- limits ---------------------------------------------------------
        sec = self._section(ctrl, "Pulse and speed limits")
        row = tk.Frame(sec, bg=PANEL)
        row.pack(fill="x")
        tk.Label(row, text="Pulse limit", bg=PANEL, fg=MUTED).pack(side="left")
        ttk.Spinbox(
            row, from_=80, to=199, increment=1,
            textvariable=self.pulse_limit_var, width=6,
        ).pack(side="left", padx=(8, 6))
        ttk.Button(row, text="Set", command=self._set_pulse_limit).pack(side="left")
        tk.Label(
            row, text="80-199", bg=PANEL, fg=MUTED,
            font=("DejaVu Sans", 8),
        ).pack(side="left", padx=(6, 0))

        row = tk.Frame(sec, bg=PANEL)
        row.pack(fill="x", pady=(6, 0))
        tk.Label(row, text="Speed target", bg=PANEL, fg=MUTED).pack(side="left")
        ttk.Spinbox(
            row, from_=5, to=99, increment=1,
            textvariable=self.speed_limit_var, width=6,
        ).pack(side="left", padx=(6, 6))
        ttk.Button(row, text="Set", command=self._set_speed_limit).pack(side="left")
        tk.Label(
            row, text="5-99", bg=PANEL, fg=MUTED,
            font=("DejaVu Sans", 8),
        ).pack(side="left", padx=(6, 0))

        # --- emergency ------------------------------------------------------
        ttk.Button(
            ctrl,
            text="EMERGENCY STOP / RELEASE",
            style="Danger.TButton",
            command=self._emergency_stop,
        ).pack(fill="x", pady=(2, 10))

        tk.Label(
            ctrl,
            text=(
                "Set_Watt uses 5 W steps. The app never sends 0 W; "
                "release control to return to free training."
            ),
            bg=BG,
            fg=MUTED,
            wraplength=340,
            justify="left",
            font=("DejaVu Sans", 8),
        ).pack(fill="x")

    def _large_readable_font(self) -> tuple[str, int, str]:
        """Arial ~= 10 mm at 28 pt; fall back if Arial is not installed."""
        try:
            if "Arial" in set(tkfont.families(self)):
                return ("Arial", 28, "bold")
        except Exception:
            pass
        return ("DejaVu Sans", 28, "bold")

    def _medium_readable_font(self) -> tuple[str, int, str]:
        """Secondary large readout for heart rate and cadence."""
        family = self._large_readable_font()[0]
        return (family, 22, "bold")

    # ------------------------------------------------------------------- GPX
    def _build_gpx_tab(self) -> None:
        tab = ttk.Frame(self.notebook)
        self.gpx_tab = tab
        self.notebook.add(tab, text="GPX route")
        tab.columnconfigure(0, weight=1)
        tab.rowconfigure(1, weight=1)

        top = tk.Frame(tab, bg=BG)
        top.grid(row=0, column=0, sticky="ew", padx=12, pady=(12, 6))
        top.columnconfigure(1, weight=1)
        tk.Label(top, text="GPX file", bg=BG, fg=MUTED).grid(row=0, column=0, sticky="w")
        ttk.Entry(top, textvariable=self.gpx_file_var, state="readonly").grid(
            row=0, column=1, sticky="ew", padx=(8, 8)
        )
        ttk.Button(top, text="Load GPX...", command=self._load_gpx_file).grid(row=0, column=2, padx=(0, 6))
        ttk.Button(top, text="Clear", command=self._clear_gpx).grid(row=0, column=3)
        opts = tk.Frame(top, bg=BG)
        opts.grid(row=1, column=0, columnspan=4, sticky="w", padx=(8, 0), pady=(4, 0))
        tk.Checkbutton(
            opts,
            text="Auto-load last GPX on startup",
            variable=self.gpx_auto_load_var,
            command=self._save_gpx_autoload_setting,
            bg=BG, fg=FG, selectcolor=PANEL, activebackground=BG, activeforeground=FG,
        ).pack(side="left")
        tk.Checkbutton(
            opts,
            text="Split view (OSM + Mapillary)",
            variable=self.gpx_split_view_var,
            command=self._toggle_gpx_split_view,
            bg=BG, fg=FG, selectcolor=PANEL, activebackground=BG, activeforeground=FG,
        ).pack(side="left", padx=(16, 0))
        tk.Checkbutton(
            opts,
            text="Center map",
            variable=self.gpx_center_map_var,
            command=self._on_center_map_toggled,
            bg=BG, fg=FG, selectcolor=PANEL, activebackground=BG, activeforeground=FG,
        ).pack(side="left", padx=(16, 0))
        tk.Label(opts, text="OSM (Hz)", bg=BG, fg=MUTED).pack(
            side="left", padx=(16, 4)
        )
        self.gpx_map_refresh_combo = ttk.Combobox(
            opts, textvariable=self.gpx_map_refresh_var,
            values=[str(i) for i in range(1, 11)], state="readonly", width=3,
        )
        self.gpx_map_refresh_combo.pack(side="left")
        self.gpx_map_refresh_combo.bind("<<ComboboxSelected>>", self._on_map_refresh_changed)
        tk.Label(opts, text="Mapillary (Hz)", bg=BG, fg=MUTED).pack(
            side="left", padx=(16, 4)
        )
        self.gpx_mapillary_refresh_combo = ttk.Combobox(
            opts, textvariable=self.gpx_mapillary_refresh_var,
            values=list(MAPILLARY_REFRESH_CHOICES), state="readonly", width=5,
        )
        self.gpx_mapillary_refresh_combo.pack(side="left")
        self.gpx_mapillary_refresh_combo.bind("<<ComboboxSelected>>", self._on_mapillary_refresh_changed)
        tk.Label(opts, text="Auto tiles (s, 0=off)", bg=BG, fg=MUTED).pack(
            side="left", padx=(16, 4)
        )
        self.gpx_auto_tile_spin = ttk.Spinbox(
            opts, from_=0, to=600, increment=5, width=4,
            textvariable=self.gpx_auto_tile_download_var,
            command=self._on_auto_tile_download_changed,
        )
        self.gpx_auto_tile_spin.pack(side="left")
        self.gpx_auto_tile_spin.bind("<FocusOut>", self._on_auto_tile_download_changed)
        self.gpx_auto_tile_spin.bind("<Return>", self._on_auto_tile_download_changed)

        body = tk.Frame(tab, bg=BG)
        body.grid(row=1, column=0, sticky="nsew", padx=12, pady=(0, 12))
        body.columnconfigure(0, weight=1)
        body.rowconfigure(0, weight=1)

        # left: profile/map notebook + stats
        left = tk.Frame(body, bg=BG)
        left.grid(row=0, column=0, sticky="nsew")
        left.columnconfigure(0, weight=1)
        left.rowconfigure(0, weight=1)

        self.gpx_notebook = ttk.Notebook(left)
        self.gpx_notebook.grid(row=0, column=0, sticky="nsew")

        # ---- profile sub-tab ----
        profile_tab = ttk.Frame(self.gpx_notebook)
        self.gpx_notebook.add(profile_tab, text="Altitude profile")
        profile_tab.columnconfigure(0, weight=1)
        profile_tab.rowconfigure(1, weight=1)
        profile = tk.Frame(profile_tab, bg=PANEL, highlightbackground=BORDER, highlightthickness=1)
        profile.grid(row=0, column=0, sticky="nsew")
        profile.columnconfigure(0, weight=1)
        profile.rowconfigure(1, weight=1)
        tk.Label(
            profile,
            text="Route profile (altitude vs distance) - red marker shows live position",
            bg=PANEL, fg=MUTED, font=("DejaVu Sans", 9),
        ).grid(row=0, column=0, sticky="w", padx=10, pady=(8, 0))
        self.gpx_canvas = tk.Canvas(
            profile, bg="#0f141b", highlightthickness=0, height=340,
        )
        self.gpx_canvas.grid(row=1, column=0, sticky="nsew", padx=10, pady=10)

        # ---- OSM map sub-tab ----
        map_tab = ttk.Frame(self.gpx_notebook)
        self.gpx_notebook.add(map_tab, text="OSM map")
        map_tab.columnconfigure(0, weight=1)
        map_tab.rowconfigure(1, weight=1)

        # Use common master (tab) so widgets can be re-gridded between normal/split containers.
        map_bar = tk.Frame(tab, bg=PANEL, highlightbackground=BORDER, highlightthickness=1)
        map_bar.grid(in_=map_tab, row=0, column=0, sticky="ew", pady=(0, 6))
        map_bar.columnconfigure(7, weight=1)
        ttk.Button(map_bar, text="Download map section", command=self._download_gpx_map).grid(row=0, column=0, padx=(8, 6), pady=8)
        tk.Label(map_bar, text="Zoom", bg=PANEL, fg=MUTED).grid(row=0, column=1, sticky="w")
        self.gpx_zoom_combo = ttk.Combobox(
            map_bar, width=6, state="readonly",
            values=["auto", "10", "11", "12", "13", "14", "15", "16", "17"],
        )
        self.gpx_zoom_combo.set("auto")
        self.gpx_zoom_combo.grid(row=0, column=2, padx=(4, 10))
        self.gpx_zoom_combo.bind("<<ComboboxSelected>>", self._on_map_zoom_changed)
        ttk.Button(map_bar, text="Reload map", command=self._reload_gpx_map).grid(row=0, column=3, padx=(0, 6))
        ttk.Button(map_bar, text="Open cache folder", command=self._open_map_cache_folder).grid(row=0, column=4, padx=(0, 6))
        tk.Label(map_bar, text="Cache:", bg=PANEL, fg=MUTED).grid(row=0, column=5, sticky="w")
        tk.Label(map_bar, textvariable=self.gpx_map_cache_var, bg=PANEL, fg=MUTED,
                 anchor="w").grid(row=0, column=6, sticky="ew", padx=(4, 8))

        map_frame = tk.Frame(tab, bg=PANEL, highlightbackground=BORDER, highlightthickness=1)
        map_frame.grid(in_=map_tab, row=1, column=0, sticky="nsew")
        map_frame.columnconfigure(0, weight=1)
        map_frame.rowconfigure(0, weight=1)
        self.gpx_map_canvas = tk.Canvas(map_frame, bg="#dfe8d8", highlightthickness=0, height=340)
        self.gpx_map_canvas.grid(row=0, column=0, sticky="nsew", padx=10, pady=(10, 4))
        self.gpx_map_canvas.bind("<Configure>", lambda _e: self._draw_gpx_map())
        # drag/pan + mousewheel zoom + context menu
        self.gpx_map_canvas.bind("<ButtonPress-1>", self._on_map_press)
        self.gpx_map_canvas.bind("<B1-Motion>", self._on_map_drag)
        self.gpx_map_canvas.bind("<ButtonRelease-1>", self._on_map_release)
        self.gpx_map_canvas.bind("<MouseWheel>", self._on_map_mousewheel)      # Windows/macOS
        self.gpx_map_canvas.bind("<Button-4>", self._on_map_mousewheel)        # Linux scroll up
        self.gpx_map_canvas.bind("<Button-5>", self._on_map_mousewheel)        # Linux scroll down
        self.gpx_map_canvas.bind("<Button-3>", self._on_map_right_click)       # Linux/Windows context menu
        self.gpx_map_canvas.bind("<Button-2>", self._on_map_right_click)       # macOS fallback

        self.gpx_map_menu = tk.Menu(self, tearoff=0)
        self.gpx_map_menu.add_command(label="set starting point", command=self._set_gpx_start_from_map_click)
        self.gpx_map_menu.add_command(label="reverse direction", command=self._reverse_gpx_direction)
        self.gpx_map_status_label = tk.Label(
            map_frame, textvariable=self.gpx_map_status_var,
            bg=PANEL, fg=MUTED, anchor="w", justify="left", font=("DejaVu Sans", 9),
        )
        self.gpx_map_status_label.grid(row=1, column=0, sticky="ew", padx=10, pady=(0, 2))
        tk.Label(
            map_frame,
            text="Tip: drag with left mouse button to pan, use mouse wheel to zoom. Right-click for start/direction.",
            bg=PANEL, fg=MUTED, anchor="w", justify="left", font=("DejaVu Sans", 8),
        ).grid(row=2, column=0, sticky="ew", padx=10, pady=(0, 8))

        # ---- Mapillary sub-tab ----
        mly_tab = ttk.Frame(self.gpx_notebook)
        self.gpx_notebook.add(mly_tab, text="Mapillary")
        mly_tab.columnconfigure(0, weight=1)
        mly_tab.rowconfigure(1, weight=1)

        mly_bar = tk.Frame(tab, bg=PANEL, highlightbackground=BORDER, highlightthickness=1)
        mly_bar.grid(in_=mly_tab, row=0, column=0, sticky="ew", pady=(0, 6))
        mly_bar.columnconfigure(1, weight=1)
        tk.Label(mly_bar, text="Mapillary token", bg=PANEL, fg=MUTED).grid(row=0, column=0, sticky="w", padx=(8, 6), pady=8)
        self.mapillary_token_entry = ttk.Entry(mly_bar, textvariable=self.mapillary_token_var, show="*")
        self.mapillary_token_entry.grid(row=0, column=1, sticky="ew", padx=(0, 6), pady=8)
        self.mapillary_token_entry.bind("<Return>", lambda _e: self._save_mapillary_settings())
        ttk.Button(mly_bar, text="Save", command=self._save_mapillary_settings).grid(row=0, column=2, padx=(0, 6))
        ttk.Button(mly_bar, text="Fetch now", command=self._force_fetch_mapillary).grid(row=0, column=3, padx=(0, 6))
        ttk.Button(mly_bar, text="Open image", command=self._open_mapillary_image).grid(row=0, column=4, padx=(0, 6))
        tk.Checkbutton(
            mly_bar, text="Auto", variable=self.mapillary_auto_var,
            bg=PANEL, fg=FG, selectcolor=BG, activebackground=PANEL, activeforeground=FG,
            command=self._save_mapillary_settings,
        ).grid(row=0, column=5, padx=(0, 6))
        tk.Label(mly_bar, text="Radius m", bg=PANEL, fg=MUTED).grid(row=0, column=6, sticky="e")
        ttk.Spinbox(mly_bar, from_=10, to=500, increment=10, width=5, textvariable=self.mapillary_radius_var).grid(row=0, column=7, padx=(4, 8))

        mly_frame = tk.Frame(tab, bg=PANEL, highlightbackground=BORDER, highlightthickness=1)
        mly_frame.grid(in_=mly_tab, row=1, column=0, sticky="nsew")
        mly_frame.columnconfigure(0, weight=1)
        mly_frame.rowconfigure(0, weight=1)
        self.mapillary_image_label = tk.Label(
            mly_frame,
            text="No Mapillary image loaded.\n\nSet a Mapillary access token and load a GPX route.",
            bg="#10161d", fg=MUTED, justify="center", anchor="center",
        )
        self.mapillary_image_label.grid(row=0, column=0, sticky="nsew", padx=10, pady=(10, 4))
        self.mapillary_image_label.bind(
            "<Configure>", lambda _e: self._schedule_mapillary_redisplay("gpx")
        )
        self.mapillary_status_label = tk.Label(
            mly_frame, textvariable=self.mapillary_status_var,
            bg=PANEL, fg=MUTED, anchor="nw", justify="left", font=("DejaVu Sans", 9),
            wraplength=420, height=2,
        )
        self.mapillary_status_label.grid(row=1, column=0, sticky="ew", padx=10, pady=(0, 8))

        # Split view: OSM + Mapillary side by side
        self.gpx_split_tab = ttk.Frame(self.gpx_notebook)
        self.gpx_notebook.add(self.gpx_split_tab, text="Split view")
        self.gpx_split_tab.columnconfigure(0, weight=1, uniform="split")
        self.gpx_split_tab.columnconfigure(1, weight=1, uniform="split")
        self.gpx_split_tab.rowconfigure(0, weight=1)
        self.gpx_split_left = tk.Frame(self.gpx_split_tab, bg=BG)
        self.gpx_split_left.grid(row=0, column=0, sticky="nsew", padx=(0, 5))
        self.gpx_split_right = tk.Frame(self.gpx_split_tab, bg=BG)
        self.gpx_split_right.grid(row=0, column=1, sticky="nsew", padx=(5, 0))

        # remember containers for moving widgets
        self._gpx_map_tab = map_tab
        self._gpx_map_bar = map_bar
        self._gpx_map_frame = map_frame
        self._gpx_mly_tab = mly_tab
        self._gpx_mly_bar = mly_bar
        self._gpx_mly_frame = mly_frame
        # Relocate the shared OSM/Mapillary panes whenever the user switches
        # between the individual tabs and Split view, so no tab is ever empty.
        self.gpx_notebook.bind("<<NotebookTabChanged>>", self._on_gpx_tab_changed)

        stats = tk.Frame(left, bg=PANEL, highlightbackground=BORDER, highlightthickness=1)
        stats.grid(row=1, column=0, sticky="ew", pady=(10, 0))
        stats.columnconfigure(0, weight=1)
        stats.columnconfigure(1, weight=0)
        tk.Label(stats, text="Route / progress", bg=PANEL, fg=FG,
                 font=("DejaVu Sans", 10, "bold")).grid(row=0, column=0, columnspan=2, sticky="w", padx=10, pady=(8, 4))
        self.gpx_info_label = tk.Label(
            stats,
            text="Load a GPX track to use altitude as the training base.",
            bg=PANEL, fg=MUTED, justify="left", anchor="w",
            font=("DejaVu Sans", 9),
        )
        self.gpx_info_label.grid(row=1, column=0, columnspan=2, sticky="ew", padx=10, pady=(0, 10))
        # Heart rate and cadence live view just above DIST and SPEED
        secondary = tk.Frame(stats, bg=PANEL)
        secondary.grid(row=2, column=0, columnspan=2, sticky="ew", padx=10, pady=(2, 0))
        hr_font = tkfont.Font(font=self._medium_readable_font())
        self.gpx_hr_label = tk.Label(
            secondary, text="HEARTRATE -- bpm", bg=PANEL, fg=PINK,
            justify="left", anchor="w", font=hr_font,
        )
        self.gpx_hr_label.pack(side="left")
        self.gpx_cadence_label = tk.Label(
            secondary, text="CADENCE -- rpm", bg=PANEL, fg=GREEN,
            justify="left", anchor="w", font=hr_font,
        )
        self.gpx_cadence_label.pack(side="left", padx=(36, 0))

        self._gpx_live_font = tkfont.Font(font=self._large_readable_font())
        self._mini_profile_width: Optional[int] = None
        self.gpx_live_label = tk.Label(
            stats,
            text="POWER -- W    DIST -- km    SPEED -- km/h",
            bg=PANEL, fg=FG, justify="left", anchor="w",
            font=self._gpx_live_font,
        )
        self.gpx_live_label.grid(row=3, column=0, sticky="ew", padx=10, pady=(2, 10))
        # Compact live altitude profile to the right of the big speed readout
        # (visible in Split view and the individual GPX tabs).
        self.gpx_mini_profile = tk.Canvas(
            stats, bg="#0f141b", highlightthickness=0, width=340, height=92,
        )
        self.gpx_mini_profile.grid(row=3, column=1, sticky="nsew", padx=(0, 10), pady=(2, 10))
        self.gpx_mini_profile.bind(
            "<Configure>", lambda _e: self._draw_gpx_route_on(self.gpx_mini_profile, compact=True)
        )
        stats.bind("<Configure>", self._on_gpx_stats_configure)

        # right: controls
        right = tk.Frame(body, bg=BG)
        right.grid(row=0, column=1, sticky="ns", padx=(10, 0))

        # Live webcam panel in place of the duplicated "Altitude -> resistance"
        # controls (all resistance fields live in the User data tab).
        sec = self._section(right, "Nearest webcam")
        image_box = tk.Frame(sec, bg="#10161d", width=340, height=220)
        image_box.pack(fill="both", expand=True, padx=4, pady=(2, 4))
        image_box.pack_propagate(False)
        self.gpx_webcam_image_label = tk.Label(
            image_box, bg="#10161d", fg=MUTED, justify="center", anchor="center",
            text="Webcam image appears here (see Webcam tab).",
        )
        self.gpx_webcam_image_label.pack(fill="both", expand=True)
        self.gpx_webcam_image_label.bind(
            "<Configure>", lambda _e: self._schedule_webcam_redisplay()
        )
        tk.Label(
            sec, textvariable=self.webcam_status_var, bg=PANEL, fg=MUTED,
            anchor="w", justify="left", wraplength=290, font=("DejaVu Sans", 8),
        ).pack(fill="x", pady=(0, 6))

        sec = self._section(right, "Run route")
        tk.Label(sec, text="Start offset (km)", bg=PANEL, fg=MUTED).pack(anchor="w")
        ttk.Spinbox(sec, from_=0.0, to=9999.0, increment=0.1,
                    textvariable=self.gpx_distance_offset_var).pack(fill="x", pady=(2, 6))
        btns = tk.Frame(sec, bg=PANEL)
        btns.pack(fill="x")
        ttk.Button(btns, text="Start route", style="Accent.TButton", command=self._start_gpx_route).pack(side="left")
        self.gpx_pause_button = ttk.Button(btns, text="Pause", command=self._pause_resume_gpx)
        self.gpx_pause_button.pack(side="left", padx=6)
        ttk.Button(btns, text="Stop", style="Danger.TButton", command=self._stop_gpx).pack(side="left")
        gear_row = tk.Frame(sec, bg=PANEL)
        gear_row.pack(fill="x", pady=(8, 0))
        ttk.Button(gear_row, text="Gear -", width=8, padding=GEAR_BUTTON_PADDING,
                   command=lambda: self._shift_gear(-1)).pack(side="left")
        tk.Label(
            gear_row, textvariable=self.gear_badge_var, bg=BG, fg=GREEN,
            font=("DejaVu Sans", 16, "bold"), relief="groove", bd=1,
            anchor="center", padx=10, pady=6,
        ).pack(side="left", fill="x", expand=True, padx=6)
        ttk.Button(gear_row, text="Gear +", width=8, padding=GEAR_BUTTON_PADDING,
                   command=lambda: self._shift_gear(1)).pack(side="left")
        tk.Label(
            sec,
            text="Start takes ERG control (program 0). Pause reduces target to 25 W. "
                 "Stop releases control.",
            bg=PANEL, fg=MUTED, wraplength=300, justify="left", font=("DejaVu Sans", 8),
        ).pack(fill="x", pady=(8, 0))

        sec = self._section(right, "Virtual rider")
        btns = tk.Frame(sec, bg=PANEL)
        btns.pack(fill="x")
        ttk.Button(btns, text="START", style="Accent.TButton",
                   command=self._start_virtual_ride).pack(side="left")
        ttk.Button(btns, text="STOP", style="Danger.TButton",
                   command=self._stop_virtual_ride).pack(side="left", padx=6)
        gear_row = tk.Frame(sec, bg=PANEL)
        gear_row.pack(fill="x", pady=(6, 0))
        ttk.Button(gear_row, text="Gear -", width=8, padding=GEAR_BUTTON_PADDING,
                   command=lambda: self._shift_gear(-1)).pack(side="left")
        tk.Label(gear_row, textvariable=self.gear_live_var, bg=PANEL, fg=GREEN,
                 anchor="w", justify="left", font=("DejaVu Sans", 8, "bold")
                 ).pack(side="left", fill="x", expand=True, padx=6)
        ttk.Button(gear_row, text="Gear +", width=8, padding=GEAR_BUTTON_PADDING,
                   command=lambda: self._shift_gear(1)).pack(side="left")
        tk.Label(sec, textvariable=self.virtual_ride_status_var, bg=PANEL, fg=MUTED,
                 wraplength=300, justify="left").pack(fill="x", pady=(8, 0))
        tk.Label(
            sec,
            text="Select VIRTUAL RIDER in the connection drop-down, choose a start "
                 "position on the GPX track, then START. Speed comes from the "
                 "selected gear and the fixed cadence in User data; resistance "
                 "follows the formula. Shift gears at any time.",
            bg=PANEL, fg=MUTED, wraplength=300, justify="left", font=("DejaVu Sans", 8),
        ).pack(fill="x", pady=(8, 0))

        self.after(700, self._redraw_gpx_route)
        self._schedule_gpx_map_redraw(1200)
        self.after(300, self._autoload_last_gpx)
        self.after(100, self._apply_gpx_split_view)
        self.after(100, self._poll_mapillary_queue)
        self.after(100, self._poll_tile_download_queue)
        self.after(100, self._poll_elevation_queue)

    # ------------------------------------------------------------- free-roam
    def _build_free_roam_tab(self) -> None:
        """Split-view OSM + Mapillary tab for interactive street/cyclepath riding."""
        tab = ttk.Frame(self.notebook)
        self.free_roam_tab = tab
        self.notebook.add(tab, text="Free-Roam")
        tab.columnconfigure(0, weight=1)
        tab.rowconfigure(1, weight=1)

        # Head identical to the GPX route tab (minus the Split view checkbox,
        # because Free-Roam is always split view).
        top = tk.Frame(tab, bg=BG)
        top.grid(row=0, column=0, sticky="ew", padx=12, pady=(12, 6))
        top.columnconfigure(1, weight=1)
        tk.Label(top, text="GPX file", bg=BG, fg=MUTED).grid(row=0, column=0, sticky="w")
        ttk.Entry(top, textvariable=self.gpx_file_var, state="readonly").grid(
            row=0, column=1, sticky="ew", padx=(8, 8)
        )
        ttk.Button(
            top, text="Load GPX...",
            command=lambda: self._load_gpx_file(from_free_roam=True),
        ).grid(row=0, column=2, padx=(0, 6))
        ttk.Button(top, text="Clear", command=self._clear_gpx).grid(row=0, column=3)
        opts = tk.Frame(top, bg=BG)
        opts.grid(row=1, column=0, columnspan=4, sticky="w", padx=(8, 0), pady=(4, 0))
        tk.Checkbutton(
            opts,
            text="Auto-load last GPX on startup",
            variable=self.gpx_auto_load_var,
            command=self._save_gpx_autoload_setting,
            bg=BG, fg=FG, selectcolor=PANEL, activebackground=BG, activeforeground=FG,
        ).pack(side="left")
        tk.Checkbutton(
            opts,
            text="Center map",
            variable=self.gpx_center_map_var,
            command=self._on_center_map_toggled,
            bg=BG, fg=FG, selectcolor=PANEL, activebackground=BG, activeforeground=FG,
        ).pack(side="left", padx=(16, 0))
        tk.Label(opts, text="OSM (Hz)", bg=BG, fg=MUTED).pack(
            side="left", padx=(16, 4)
        )
        self.fr_map_refresh_combo = ttk.Combobox(
            opts, textvariable=self.gpx_map_refresh_var,
            values=[str(i) for i in range(1, 11)], state="readonly", width=3,
        )
        self.fr_map_refresh_combo.pack(side="left")
        self.fr_map_refresh_combo.bind("<<ComboboxSelected>>", self._on_map_refresh_changed)
        tk.Label(opts, text="Mapillary (Hz)", bg=BG, fg=MUTED).pack(
            side="left", padx=(16, 4)
        )
        self.fr_mapillary_refresh_combo = ttk.Combobox(
            opts, textvariable=self.gpx_mapillary_refresh_var,
            values=list(MAPILLARY_REFRESH_CHOICES), state="readonly", width=5,
        )
        self.fr_mapillary_refresh_combo.pack(side="left")
        self.fr_mapillary_refresh_combo.bind(
            "<<ComboboxSelected>>", self._on_mapillary_refresh_changed
        )
        tk.Label(opts, text="Auto tiles (s, 0=off)", bg=BG, fg=MUTED).pack(
            side="left", padx=(16, 4)
        )
        self.fr_auto_tile_spin = ttk.Spinbox(
            opts, from_=0, to=600, increment=5, width=4,
            textvariable=self.gpx_auto_tile_download_var,
            command=self._on_auto_tile_download_changed,
        )
        self.fr_auto_tile_spin.pack(side="left")
        self.fr_auto_tile_spin.bind("<FocusOut>", self._on_auto_tile_download_changed)
        self.fr_auto_tile_spin.bind("<Return>", self._on_auto_tile_download_changed)

        body = tk.Frame(tab, bg=BG)
        body.grid(row=1, column=0, sticky="nsew", padx=12, pady=(0, 12))
        body.columnconfigure(0, weight=1)
        body.rowconfigure(0, weight=1)

        # Same structure as the GPX Split view: one shared control panel, equal
        # OSM + Mapillary columns, full-width live rider data panel below both.
        left = tk.Frame(body, bg=BG)
        left.grid(row=0, column=0, sticky="nsew")
        left.columnconfigure(0, weight=1)
        left.rowconfigure(1, weight=1)

        # Single control panel, one line: OSM controls (Download map, Zoom,
        # Reload map) + all Mapillary controls (token, Save, Fetch now, Open
        # image, Auto, Radius m).
        toolbar = tk.Frame(
            left, bg=PANEL, highlightbackground=BORDER, highlightthickness=1,
        )
        toolbar.grid(row=0, column=0, sticky="ew", pady=(0, 6))
        toolbar.columnconfigure(5, weight=1)  # token entry stretches
        ttk.Button(
            toolbar, text="Download map", command=self._download_free_roam_map,
        ).grid(row=0, column=0, padx=(8, 4), pady=6)
        tk.Label(toolbar, text="Zoom", bg=PANEL, fg=MUTED).grid(
            row=0, column=1, sticky="w", padx=(0, 3)
        )
        self.fr_zoom_combo = ttk.Combobox(
            toolbar, width=6, state="readonly",
            values=["auto", "10", "11", "12", "13", "14", "15", "16", "17"],
        )
        self.fr_zoom_combo.set("auto")
        self.fr_zoom_combo.grid(row=0, column=2, padx=(0, 4))
        self.fr_zoom_combo.bind(
            "<<ComboboxSelected>>", lambda _e: self._draw_free_roam_map(force_full=True)
        )
        ttk.Button(
            toolbar, text="Reload map",
            command=lambda: self._draw_free_roam_map(force_full=True),
        ).grid(row=0, column=3, padx=(0, 10))
        tk.Label(toolbar, text="Mapillary token", bg=PANEL, fg=MUTED).grid(
            row=0, column=4, sticky="w", padx=(0, 4)
        )
        self.fr_mapillary_token_entry = ttk.Entry(
            toolbar, textvariable=self.mapillary_token_var, show="*", width=8,
        )
        self.fr_mapillary_token_entry.grid(row=0, column=5, sticky="ew", padx=(0, 4))
        self.fr_mapillary_token_entry.bind(
            "<Return>", lambda _e: self._save_mapillary_settings()
        )
        ttk.Button(toolbar, text="Save", command=self._save_mapillary_settings).grid(
            row=0, column=6, padx=(0, 4)
        )
        ttk.Button(toolbar, text="Fetch now",
                   command=self._force_fetch_free_roam_mapillary).grid(
                       row=0, column=7, padx=(0, 4)
                   )
        ttk.Button(toolbar, text="Open image", command=self._open_mapillary_image).grid(
            row=0, column=8, padx=(0, 4)
        )
        tk.Checkbutton(
            toolbar, text="Auto", variable=self.mapillary_auto_var,
            bg=PANEL, fg=FG, selectcolor=BG, activebackground=PANEL, activeforeground=FG,
            command=self._save_mapillary_settings,
        ).grid(row=0, column=9, padx=(0, 4))
        tk.Label(toolbar, text="Radius m", bg=PANEL, fg=MUTED).grid(
            row=0, column=10, sticky="e", padx=(0, 3)
        )
        ttk.Spinbox(
            toolbar, from_=10, to=500, increment=10, width=4,
            textvariable=self.mapillary_radius_var,
        ).grid(row=0, column=11, padx=(0, 8))

        split = tk.Frame(left, bg=BG)
        split.grid(row=1, column=0, sticky="nsew")
        split.columnconfigure(0, weight=1, uniform="frsplit")
        split.columnconfigure(1, weight=1, uniform="frsplit")
        split.rowconfigure(0, weight=1)
        map_col = tk.Frame(split, bg=BG)
        map_col.grid(row=0, column=0, sticky="nsew", padx=(0, 5))
        map_col.columnconfigure(0, weight=1)
        map_col.rowconfigure(0, weight=1)
        right = tk.Frame(split, bg=BG)
        right.grid(row=0, column=1, sticky="nsew", padx=(5, 0))
        right.columnconfigure(0, weight=1)
        right.rowconfigure(0, weight=1)

        map_frame = tk.Frame(map_col, bg=PANEL, highlightbackground=BORDER, highlightthickness=1)
        map_frame.grid(row=0, column=0, sticky="nsew")
        map_frame.columnconfigure(0, weight=1)
        map_frame.rowconfigure(0, weight=1)
        self.fr_map_canvas = tk.Canvas(
            map_frame, bg="#dfe8d8", highlightthickness=0, height=340,
        )
        self.fr_map_canvas.grid(row=0, column=0, sticky="nsew", padx=10, pady=(10, 4))
        self.fr_map_canvas.bind("<Configure>", lambda _e: self._draw_free_roam_map())
        self.fr_map_canvas.bind("<ButtonPress-1>", self._on_fr_map_press)
        self.fr_map_canvas.bind("<B1-Motion>", self._on_fr_map_drag)
        self.fr_map_canvas.bind("<ButtonRelease-1>", self._on_fr_map_release)
        self.fr_map_canvas.bind("<MouseWheel>", self._on_fr_map_mousewheel)
        self.fr_map_canvas.bind("<Button-4>", self._on_fr_map_mousewheel)
        self.fr_map_canvas.bind("<Button-5>", self._on_fr_map_mousewheel)
        self.fr_map_canvas.bind("<Button-3>", self._on_fr_map_right_click)
        self.fr_map_menu = tk.Menu(self, tearoff=0)
        self.fr_map_menu.add_command(
            label="set starting point", command=self._set_free_roam_start_from_map_click
        )
        self.fr_map_menu.add_command(
            label="load OSM area here", command=self._load_free_roam_area_from_map_click
        )
        tk.Label(
            map_frame, textvariable=self.free_roam_status_var,
            bg=PANEL, fg=MUTED, anchor="w", justify="left", font=("DejaVu Sans", 9),
        ).grid(row=1, column=0, sticky="ew", padx=10, pady=(0, 2))
        tk.Label(
            map_frame,
            text="Drag to pan, wheel to zoom. Right-click to set start or load OSM here. "
                 "Only the next junction visible on this map shows numbered crossing choices.",
            bg=PANEL, fg=MUTED, anchor="w", justify="left", font=("DejaVu Sans", 8),
        ).grid(row=2, column=0, sticky="ew", padx=10, pady=(0, 8))

        # Mapillary pane: exactly the same size as the OSM map pane.
        mly_frame = tk.Frame(right, bg=PANEL, highlightbackground=BORDER, highlightthickness=1)
        mly_frame.grid(row=0, column=0, sticky="nsew")
        mly_frame.columnconfigure(0, weight=1)
        mly_frame.rowconfigure(0, weight=1)
        self.fr_mapillary_image_label = tk.Label(
            mly_frame,
            text="No Mapillary image loaded.\n\nLoad an OSM area and set a Mapillary access token.",
            bg="#10161d", fg=MUTED, justify="center", anchor="center",
        )
        self.fr_mapillary_image_label.grid(row=0, column=0, sticky="nsew", padx=10, pady=(10, 4))
        self.fr_mapillary_image_label.bind(
            "<Configure>", lambda _e: self._schedule_mapillary_redisplay("free_roam")
        )
        self.fr_mapillary_status_var = tk.StringVar(value="Mapillary: waiting for position")
        tk.Label(
            mly_frame, textvariable=self.fr_mapillary_status_var,
            bg=PANEL, fg=MUTED, anchor="nw", justify="left", font=("DejaVu Sans", 9),
            wraplength=360, height=2,
        ).grid(row=1, column=0, sticky="ew", padx=10, pady=(0, 8))

        # Compact stats panel (same layout as GPX Split view)
        stats = tk.Frame(left, bg=PANEL, highlightbackground=BORDER, highlightthickness=1)
        self.fr_stats_frame = stats
        stats.grid(row=2, column=0, sticky="ew", pady=(10, 0))
        stats.columnconfigure(0, weight=1)
        stats.columnconfigure(1, weight=0)
        tk.Label(stats, text="Route / progress", bg=PANEL, fg=FG,
                 font=("DejaVu Sans", 10, "bold")).grid(
                     row=0, column=0, columnspan=2, sticky="w", padx=10, pady=(8, 4)
                 )
        self._fr_info_font = tkfont.Font(family="DejaVu Sans", size=9)
        self.fr_info_label = tk.Label(
            stats, text="Load an OSM area, then start a Free-Roam ride.",
            bg=PANEL, fg=MUTED, justify="left", anchor="w", font=self._fr_info_font,
        )
        self.fr_info_label.grid(row=1, column=0, columnspan=2, sticky="ew", padx=10, pady=(0, 10))
        secondary = tk.Frame(stats, bg=PANEL)
        secondary.grid(row=2, column=0, columnspan=2, sticky="ew", padx=10, pady=(2, 0))
        self._fr_hr_font = tkfont.Font(font=self._medium_readable_font())
        self.fr_hr_label = tk.Label(
            secondary, text="HEARTRATE -- bpm", bg=PANEL, fg=PINK,
            justify="left", anchor="w", font=self._fr_hr_font,
        )
        self.fr_hr_label.pack(side="left")
        self.fr_cadence_label = tk.Label(
            secondary, text="CADENCE -- rpm", bg=PANEL, fg=GREEN,
            justify="left", anchor="w", font=self._fr_hr_font,
        )
        self.fr_cadence_label.pack(side="left", padx=(36, 0))
        self.fr_grade_label = tk.Label(
            secondary, text="GRADE --.- %", bg=PANEL, fg=LIGHT_BLUE,
            justify="left", anchor="w", font=self._fr_hr_font,
        )
        self.fr_grade_label.pack(side="left", padx=(36, 0))
        self._fr_live_font = tkfont.Font(font=self._large_readable_font())
        self.fr_live_label = tk.Label(
            stats, text="POWER -- W    DIST -- km    SPEED -- km/h",
            bg=PANEL, fg=FG, justify="left", anchor="w", font=self._fr_live_font,
        )
        self.fr_live_label.grid(row=3, column=0, sticky="ew", padx=10, pady=(2, 10))
        self.fr_mini_profile = tk.Canvas(
            stats, bg="#0f141b", highlightthickness=0, width=340, height=92,
        )
        self.fr_mini_profile.grid(row=3, column=1, sticky="nsew", padx=(0, 10), pady=(2, 10))
        self.fr_mini_profile.bind(
            "<Configure>", lambda _e: self._draw_free_roam_profile()
        )
        stats.bind("<Configure>", self._schedule_free_roam_stats_configure)

        # Right column: exact same structure as the GPX Split view right column
        # (Nearest webcam, run-style controls, Virtual rider).
        column = tk.Frame(body, bg=BG)
        column.grid(row=0, column=1, sticky="ns", padx=(10, 0))

        sec = self._section(column, "Nearest webcam")
        image_box = tk.Frame(sec, bg="#10161d", width=340, height=220)
        image_box.pack(fill="both", expand=True, padx=4, pady=(2, 4))
        image_box.pack_propagate(False)
        self.fr_webcam_image_label = tk.Label(
            image_box, bg="#10161d", fg=MUTED, justify="center", anchor="center",
            text="Webcam image appears here (see Webcam tab).",
        )
        self.fr_webcam_image_label.pack(fill="both", expand=True)
        self.fr_webcam_image_label.bind(
            "<Configure>", lambda _e: self._schedule_webcam_redisplay()
        )
        tk.Label(
            sec, textvariable=self.webcam_status_var, bg=PANEL, fg=MUTED,
            anchor="w", justify="left", wraplength=290, font=("DejaVu Sans", 8),
        ).pack(fill="x", pady=(0, 6))

        sec = self._section(column, "Free-Roam ride")
        tk.Label(
            sec, text="Start lat / lon (GPX start if empty)", bg=PANEL, fg=MUTED,
        ).pack(anchor="w")
        start_row = tk.Frame(sec, bg=PANEL)
        start_row.pack(fill="x", pady=(2, 6))
        self.fr_lat_entry = ttk.Entry(start_row, textvariable=self.free_roam_lat_var, width=10)
        self.fr_lat_entry.pack(side="left", fill="x", expand=True)
        self.fr_lat_entry.bind("<KeyRelease>", self._on_free_roam_coord_entry_edited)
        self.fr_lon_entry = ttk.Entry(start_row, textvariable=self.free_roam_lon_var, width=10)
        self.fr_lon_entry.pack(side="left", fill="x", expand=True, padx=(4, 6))
        self.fr_lon_entry.bind("<KeyRelease>", self._on_free_roam_coord_entry_edited)
        ttk.Button(start_row, text="Load OSM area",
                   command=self._load_free_roam_area_from_ui).pack(side="left")
        area_row = tk.Frame(sec, bg=PANEL)
        area_row.pack(fill="x", pady=(0, 6))
        ttk.Button(area_row, text="Reload OSM",
                   command=self._reload_free_roam_area).pack(side="left")
        ttk.Button(area_row, text="Use GPX start",
                   command=self._use_gpx_start_for_free_roam).pack(side="left", padx=6)
        ttk.Button(area_row, text="Save GPX...",
                   command=self._save_free_roam_gpx_dialog).pack(side="left")
        btns = tk.Frame(sec, bg=PANEL)
        btns.pack(fill="x")
        ttk.Button(btns, text="Start ride", style="Accent.TButton",
                   command=self._start_free_roam_ride).pack(side="left")
        self.fr_pause_button = ttk.Button(
            btns, text="Pause", command=self._pause_resume_free_roam
        )
        self.fr_pause_button.pack(side="left", padx=6)
        ttk.Button(btns, text="Stop", style="Danger.TButton",
                   command=self._stop_free_roam_ride).pack(side="left")
        gear_row = tk.Frame(sec, bg=PANEL)
        gear_row.pack(fill="x", pady=(8, 0))
        ttk.Button(gear_row, text="Gear -", width=8, padding=GEAR_BUTTON_PADDING,
                   command=lambda: self._shift_gear(-1)).pack(side="left")
        tk.Label(
            gear_row, textvariable=self.gear_badge_var, bg=BG, fg=GREEN,
            font=("DejaVu Sans", 16, "bold"), relief="groove", bd=1,
            anchor="center", padx=10, pady=6,
        ).pack(side="left", fill="x", expand=True, padx=6)
        ttk.Button(gear_row, text="Gear +", width=8, padding=GEAR_BUTTON_PADDING,
                   command=lambda: self._shift_gear(1)).pack(side="left")
        tk.Label(
            sec, textvariable=self.free_roam_crossing_var,
            bg=PANEL, fg=FG, anchor="w", justify="left", wraplength=300,
            font=("DejaVu Sans", 9, "bold"),
        ).pack(fill="x", pady=(8, 0))
        self.fr_crossing_buttons_frame = tk.Frame(sec, bg=PANEL)
        self.fr_crossing_buttons_frame.pack(fill="x")
        tk.Label(
            sec,
            text="Next junction ahead and visible on the map: the ride keeps moving. "
                 "Auto default is way 1 for two choices and way 2 for more than two. "
                 "Press 1..N (or click) before the junction to override, and change "
                 "your mind any time before reaching it. 0 = turn around immediately "
                 "at any time; off-screen junctions are ignored.",
            bg=PANEL, fg=MUTED, wraplength=300, justify="left", font=("DejaVu Sans", 8),
        ).pack(fill="x", pady=(6, 0))
        tk.Label(
            sec, textvariable=self.free_roam_elev_status_var,
            bg=PANEL, fg=MUTED, wraplength=300, justify="left", font=("DejaVu Sans", 8),
        ).pack(fill="x", pady=(6, 0))
        tk.Label(
            sec,
            text="Start ride takes ERG control (program 0) and begins recording. "
                 "Stop releases control and saves the ride as a GPX file with "
                 "power, cadence, heart rate and OSM map data. "
                 "Keys: 0 = turn around now, 1..9 = junction choice, "
                 "+/- = Gear +/- (numpad too), numpad * / = map zoom.",
            bg=PANEL, fg=MUTED, wraplength=300, justify="left", font=("DejaVu Sans", 8),
        ).pack(fill="x", pady=(6, 0))

        sec = self._section(column, "Virtual rider")
        btns = tk.Frame(sec, bg=PANEL)
        btns.pack(fill="x")
        ttk.Button(btns, text="START", style="Accent.TButton",
                   command=self._start_free_roam_virtual_ride).pack(side="left")
        ttk.Button(btns, text="STOP", style="Danger.TButton",
                   command=self._stop_free_roam_virtual_ride).pack(side="left", padx=6)
        gear_row = tk.Frame(sec, bg=PANEL)
        gear_row.pack(fill="x", pady=(6, 0))
        ttk.Button(gear_row, text="Gear -", width=8, padding=GEAR_BUTTON_PADDING,
                   command=lambda: self._shift_gear(-1)).pack(side="left")
        tk.Label(gear_row, textvariable=self.gear_live_var, bg=PANEL, fg=GREEN,
                 anchor="w", justify="left", font=("DejaVu Sans", 8, "bold")
                 ).pack(side="left", fill="x", expand=True, padx=6)
        ttk.Button(gear_row, text="Gear +", width=8, padding=GEAR_BUTTON_PADDING,
                   command=lambda: self._shift_gear(1)).pack(side="left")
        tk.Label(sec, textvariable=self.virtual_ride_status_var, bg=PANEL, fg=MUTED,
                 wraplength=300, justify="left").pack(fill="x", pady=(8, 0))
        tk.Label(
            sec,
            text="Select VIRTUAL RIDER in the connection drop-down, then press "
                 "START (or Start ride). Speed comes from the selected gear and the "
                 "fixed cadence in User data; resistance follows the formula and the "
                 "grade at the current OSM map point. Shift gears at any time.",
            bg=PANEL, fg=MUTED, wraplength=300, justify="left", font=("DejaVu Sans", 8),
        ).pack(fill="x", pady=(8, 0))

        self.after(100, self._poll_free_roam_queue)
        self.after(600, self._autoload_free_roam_position)
        self._refresh_free_roam_info()
        self._update_free_roam_crossing_ui()

    # --------------------------------------------------- free-roam settings
    def _selected_free_roam_highways(self) -> list[str]:
        return [hw for hw in HIGHWAY_TYPES
                if bool(self.free_roam_highway_vars[hw].get())]

    @staticmethod
    def _valid_tk_color(value: str) -> bool:
        return bool(re.fullmatch(
            r"#(?:[0-9a-fA-F]{3}|[0-9a-fA-F]{6}|[0-9a-fA-F]{9}|[0-9a-fA-F]{12})",
            str(value or "").strip(),
        ))

    def _save_free_roam_settings(self) -> None:
        patch = {
            "route_color": self.route_color_var.get().strip() or DEFAULT_ROUTE_COLOR,
            "gpx_route_color": (
                self.gpx_route_color_var.get().strip() or DEFAULT_GPX_ROUTE_COLOR
            ),
            "free_roam": {"allowed_highways": self._selected_free_roam_highways()},
        }
        try:
            update_settings(patch)
        except Exception as exc:
            self._log(f"Could not save free-roam settings: {exc}", "error")
            return
        self._log("Free-roam settings saved locally.", "ok")

    def _apply_route_color_to_buttons(self) -> None:
        color = self.route_color_var.get().strip() or DEFAULT_ROUTE_COLOR
        for attr in ("fr_color_button", "user_route_color_button"):
            btn = getattr(self, attr, None)
            if btn is not None:
                try:
                    btn.config(bg=color, activebackground=color)
                except Exception:
                    pass
        gpx_color = self.gpx_route_color_var.get().strip() or DEFAULT_GPX_ROUTE_COLOR
        for attr in ("user_gpx_route_color_button",):
            btn = getattr(self, attr, None)
            if btn is not None:
                try:
                    btn.config(bg=gpx_color, activebackground=gpx_color)
                except Exception:
                    pass

    def _on_choose_route_color(self) -> None:
        chosen = colorchooser.askcolor(
            color=self.route_color_var.get().strip() or DEFAULT_ROUTE_COLOR,
            title="Choose Free-Roam way color",
        )
        if not chosen or not chosen[1]:
            return
        color = str(chosen[1]).strip()
        if not self._valid_tk_color(color):
            messagebox.showerror("Invalid color", "Please choose a valid hex color.")
            return
        self.route_color_var.set(color)
        self._apply_route_color_to_buttons()
        self._save_free_roam_settings()
        self._fr_map_render_key = None
        self._draw_free_roam_map(force_full=True)
        self._log(f"Free-Roam way highlight color set to {color}.", "ok")

    def _on_choose_gpx_route_color(self) -> None:
        chosen = colorchooser.askcolor(
            color=self.gpx_route_color_var.get().strip() or DEFAULT_GPX_ROUTE_COLOR,
            title="Choose GPX route color",
        )
        if not chosen or not chosen[1]:
            return
        color = str(chosen[1]).strip()
        if not self._valid_tk_color(color):
            messagebox.showerror("Invalid color", "Please choose a valid hex color.")
            return
        self.gpx_route_color_var.set(color)
        self._apply_route_color_to_buttons()
        self._save_free_roam_settings()
        self._map_render_key = None
        self._fr_map_render_key = None
        self._draw_gpx_map(force_full=True)
        self._draw_free_roam_map(force_full=True)
        self._log(f"GPX route color set to {color}.", "ok")

    def _on_free_roam_highways_changed(self) -> None:
        self._save_free_roam_settings()
        allowed = self._selected_free_roam_highways()
        if self.free_roam_network is not None:
            self.free_roam_network.set_allowed_highways(allowed)
            if self.free_roam_running and self.free_roam_ride is not None:
                way = self.free_roam_network.ways.get(self.free_roam_ride.way_id)
                if way is not None and not self.free_roam_network.way_allowed(way):
                    self.free_roam_status_var.set(
                        "Current way is no longer allowed; re-enable its highway type "
                        "or stop and start the ride again."
                    )
        self._fr_map_render_key = None
        self._draw_free_roam_map(force_full=True)

    # ---------------------------------------------------- free-roam OSM data
    def _gpx_start_coords(self) -> Optional[tuple[float, float]]:
        """Current/start point of the GPX route loaded in the GPX route tab."""
        route = getattr(self, "gpx_route", None)
        if route is None or not getattr(route, "points", None):
            return None
        try:
            point = route.point_at_distance(float(getattr(self, "gpx_distance_m", 0.0)))
        except Exception:
            point = None
        if point is None:
            point = route.points[0]
        return float(point.lat), float(point.lon)

    def _gpx_route_center(self) -> Optional[tuple[float, float]]:
        """Center of the loaded GPX route bounds (same map area as GPX route)."""
        bounds = self._gpx_bounds()
        if bounds is None:
            return None
        return ((bounds[0] + bounds[2]) / 2.0, (bounds[1] + bounds[3]) / 2.0)

    def _fr_gpx_elevation_points(self) -> Optional[list[tuple[float, float, float, float]]]:
        """Snapshot of the loaded GPX track elevations for Free-Roam OSM nodes."""
        route = getattr(self, "gpx_route", None)
        if route is None or not getattr(route, "points", None):
            return None
        if not (getattr(route, "has_elevation", False)
                or getattr(route, "elevation_added", False)):
            return None
        return [
            (float(p.lat), float(p.lon), float(p.ele), float(p.distance_m))
            for p in route.points
        ]

    @staticmethod
    def _point_to_route_metrics(lat: float, lon: float, route) -> tuple[float, float]:
        """Return (distance_m, distance_along_route_m) of a point to a GPX route."""
        return route_point_metrics(lat, lon, getattr(route, "points", None) or [])

    def _on_free_roam_coord_entry_edited(self, _event=None) -> None:
        self._fr_coords_auto_from_gpx = False

    def _sync_free_roam_coords_from_gpx(self, force: bool = False) -> None:
        """Use the loaded GPX route point as Free-Roam start unless edited."""
        coords = self._gpx_start_coords()
        if coords is None:
            return
        cur_lat = self.free_roam_lat_var.get().strip()
        cur_lon = self.free_roam_lon_var.get().strip()
        auto = bool(getattr(self, "_fr_coords_auto_from_gpx", False))
        if not force and not auto and cur_lat and cur_lon:
            return  # user entered custom coordinates
        if not force and auto and cur_lat and cur_lon:
            try:
                if abs(float(cur_lat) - coords[0]) < 1e-6 and abs(float(cur_lon) - coords[1]) < 1e-6:
                    return
            except ValueError:
                pass
        self.free_roam_lat_var.set(f"{coords[0]:.6f}")
        self.free_roam_lon_var.set(f"{coords[1]:.6f}")
        self._fr_coords_auto_from_gpx = True

    def _use_gpx_start_for_free_roam(self) -> None:
        """Fill the Free-Roam start from the loaded GPX route and load its OSM area."""
        coords = self._gpx_start_coords()
        if coords is None:
            messagebox.showinfo(
                "Free-Roam",
                "Load a GPX track in the GPX route tab first (or enter lat/lon manually).",
            )
            return
        if self.free_roam_running:
            messagebox.showinfo("Free-Roam", "Stop the running Free-Roam ride first.")
            return
        self._fr_start_point = None
        self.free_roam_lat_var.set(f"{coords[0]:.6f}")
        self.free_roam_lon_var.set(f"{coords[1]:.6f}")
        self._fr_coords_auto_from_gpx = True
        center = self._gpx_route_center() or coords
        self.free_roam_center = center
        self._fr_view_auto_gpx = True
        self._fr_gpx_map_mode = True
        self._fr_gpx_route_left = False
        self._fr_map_render_key = None
        if hasattr(self, "fr_zoom_combo"):
            self.fr_zoom_combo.set("auto")
        self._log(
            f"Free-Roam start taken from GPX route at {coords[0]:.5f}, {coords[1]:.5f}.",
            "ok",
        )
        self._load_free_roam_area(
            coords[0], coords[1], reset=True, view_center=center
        )

    def _autoload_free_roam_position(self) -> None:
        if self.free_roam_lat_var.get().strip() and self.free_roam_lon_var.get().strip():
            return
        # Prefer the GPX route point (it is the natural start for Free-Roam);
        # otherwise fall back to the current map center.
        coords = self._gpx_start_coords()
        if coords is not None:
            self._sync_free_roam_coords_from_gpx(force=True)
            return
        current = self._current_map_position()
        if current is None:
            return
        self.free_roam_lat_var.set(f"{current[0]:.6f}")
        self.free_roam_lon_var.set(f"{current[1]:.6f}")
        self._fr_coords_auto_from_gpx = True

    def _free_roam_coords_from_ui(self) -> Optional[tuple[float, float]]:
        try:
            lat = float(self.free_roam_lat_var.get().strip())
            lon = float(self.free_roam_lon_var.get().strip())
            if -85.0 <= lat <= 85.0 and -180.0 <= lon <= 180.0:
                return lat, lon
        except (TypeError, ValueError):
            pass
        coords = self._gpx_start_coords()
        if coords is not None:
            return coords
        coords = self._current_map_position()
        return (coords[0], coords[1]) if coords else None

    def _load_free_roam_area_from_ui(self) -> None:
        if self.free_roam_running:
            messagebox.showinfo("Free-Roam", "Stop the running Free-Roam ride first.")
            return
        coords = self._free_roam_coords_from_ui()
        if coords is None:
            messagebox.showwarning(
                "Free-Roam", "Enter a valid latitude/longitude or load a GPX track first."
            )
            return
        self._fr_start_point = None
        self._fr_view_auto_gpx = False
        self._fr_gpx_map_mode = False
        self._load_free_roam_area(*coords, reset=True)

    def _fr_map_canvas_to_latlon(self, x: int, y: int):
        view = getattr(self, "_fr_map_view", None)
        if not view:
            return None
        zoom = int(view["zoom"])
        px = float(view["view_min_px"]) + float(x)
        py = float(view["view_min_py"]) + float(y)
        return tile_to_latlon(px / TILE_SIZE, py / TILE_SIZE, zoom)

    def _load_free_roam_area_from_map_click(self) -> None:
        if self.free_roam_running:
            messagebox.showinfo("Free-Roam", "Stop the running Free-Roam ride first.")
            return
        latlon = self._fr_map_canvas_to_latlon(*self._fr_context_menu_xy or (0, 0))
        if latlon is None:
            return
        self.free_roam_lat_var.set(f"{latlon[0]:.6f}")
        self.free_roam_lon_var.set(f"{latlon[1]:.6f}")
        self._fr_coords_auto_from_gpx = False
        self._fr_start_point = latlon
        self._fr_view_auto_gpx = False
        self._fr_gpx_map_mode = False
        self._load_free_roam_area(*latlon, reset=True)

    def _reload_free_roam_area(self) -> None:
        if self.free_roam_running:
            messagebox.showinfo("Free-Roam", "Stop the running Free-Roam ride first.")
            return
        coords = self._free_roam_coords_from_ui() or self.free_roam_center
        if coords is None:
            messagebox.showwarning("Free-Roam", "Load an OSM area first.")
            return
        self._load_free_roam_area(
            *coords, force=True, reset=True, view_center=self.free_roam_center
        )

    def _reset_free_roam_network(self) -> None:
        """Forget loaded OSM data (used when a new GPX route defines the area)."""
        if self.free_roam_running:
            return
        # Invalidate any in-flight fetch/prefetch; its stale result is ignored.
        self._fr_load_gen += 1
        self._fr_load_inflight = False
        self._fr_pending_request = None
        self._fr_prefetch_failures = 0
        self.free_roam_network = None
        self.free_roam_ride = None
        self._fr_loaded_centers = []
        self._fr_map_render_key = None
        if hasattr(self, "free_roam_elev_status_var"):
            self.free_roam_elev_status_var.set("Elevation: --")

    def _fr_area_covered(self, lat: float, lon: float) -> bool:
        for clat, clon in self._fr_loaded_centers:
            if haversine_m(lat, lon, clat, clon) <= FR_AREA_COVER_RADIUS_M:
                return True
        return False

    def _load_free_roam_area(self, lat: float, lon: float, force: bool = False,
                             reset: bool = False, prefetch: bool = False,
                             view_center: Optional[tuple[float, float]] = None) -> bool:
        """Fetch OSM ways around (lat, lon).

        ``reset`` replaces the current OSM graph (new GPX track / manual area);
        otherwise (``prefetch`` or riding on) the fetched nodes/ways are merged
        into the existing graph so the rider can keep riding seamlessly.
        """
        if reset and self.free_roam_running:
            return False
        if self._fr_load_inflight and not reset:
            return False
        if reset:
            # Supersede any in-flight fetch (its stale result is dropped by gen)
            # and start a fresh OSM graph for the new area/GPX route.
            self._fr_load_gen += 1
            self._fr_load_inflight = False
            self._fr_pending_request = None
            self._reset_free_roam_network()
        self._fr_load_inflight = True
        self._fr_load_gen += 1
        gen = self._fr_load_gen
        self._fr_pending_request = {
            "lat": float(lat), "lon": float(lon), "reset": bool(reset),
            "prefetch": bool(prefetch), "view_center": view_center,
        }
        if not prefetch:
            center = view_center if view_center is not None else (float(lat), float(lon))
            self.free_roam_center = (float(center[0]), float(center[1]))
            self.free_roam_lat_var.set(f"{lat:.6f}")
            self.free_roam_lon_var.set(f"{lon:.6f}")
            self.free_roam_status_var.set(
                f"Loading OSM ways near {lat:.5f}, {lon:.5f} (Overpass API)..."
            )

        gpx_elevation_points = self._fr_gpx_elevation_points()

        def worker():
            try:
                nodes, ways, _path = fetch_osm_area(lat, lon, force=force)
                # Low-memory GLO-30: fetch only the overlapping 1024 px COG
                # tiles and keep a tiny native-resolution crop per OSM area.
                # If GLO-30 is unavailable, fall back to Open-Meteo GLO-90.
                dem_grid = None
                try:
                    dem_grid = build_dem_grid(nodes)
                except Exception:
                    dem_grid = None
                source = enrich_node_elevations(nodes, dem_grid=dem_grid)
                # Where OSM nodes lie on/near the loaded GPX track, use the
                # GPX track's elevation instead of the noisy DEM lookup.  This
                # makes the Free-Roam grade match the smooth GPX-route grade.
                if gpx_elevation_points:
                    apply_gpx_elevations(nodes, gpx_elevation_points)
                self._fr_queue.put(
                    ("area", gen, nodes, ways, source, None, dem_grid)
                )
            except Exception as exc:
                self._fr_queue.put(
                    ("area", gen, None, None, "", str(exc), None)
                )

        try:
            threading.Thread(target=worker, name="FreeRoamOSM", daemon=True).start()
        except Exception as exc:
            self._fr_load_inflight = False
            self._fr_pending_request = None
            if not prefetch:
                self.free_roam_status_var.set(f"OSM load failed: {exc}")
            return False
        return True

    def _maybe_schedule_free_roam_prefetch(self, delay_ms: int = 600) -> None:
        after_id = getattr(self, "_fr_prefetch_after_id", None)
        if after_id:
            try:
                self.after_cancel(after_id)
            except Exception:
                pass
        try:
            self._fr_prefetch_after_id = self.after(
                delay_ms, self._maybe_prefetch_free_roam_area
            )
        except Exception:
            self._fr_prefetch_after_id = None

    def _maybe_prefetch_free_roam_area(self) -> None:
        """Preload OSM ways along the GPX route ahead and around the rider."""
        self._fr_prefetch_after_id = None
        if self._fr_load_inflight:
            return
        if self._fr_prefetch_failures >= 3:
            return  # give up until the next GPX load / ride start
        if not self._free_roam_tab_selected() and not self.free_roam_running:
            return
        if self.free_roam_network is None:
            return
        ride = self.free_roam_ride
        pos = None
        if ride is not None and (self.free_roam_running or self._free_roam_tab_selected()):
            pos = ride.position(with_grade=False)
            if not self._fr_area_covered(pos.lat, pos.lon):
                self._load_free_roam_area(pos.lat, pos.lon, prefetch=True)
                return
        # While the GPX route overlay is still active, keep OSM ways loaded a
        # few kilometres ahead along the GPX track (background, merged).
        if (self.gpx_route is None or not self.gpx_route.points
                or getattr(self, "_fr_gpx_route_left", False)):
            return
        route = self.gpx_route
        if pos is not None:
            _dist, along = self._point_to_route_metrics(pos.lat, pos.lon, route)
        else:
            # No active ride: prefetch ahead of the selected Free-Roam start.
            coords = self._free_roam_coords_from_ui()
            if coords is None:
                return
            _dist, along = self._point_to_route_metrics(coords[0], coords[1], route)
        window_start = max(0.0, along - 100.0)
        window_end = along + FR_PREFETCH_AHEAD_M
        next_sample_d = window_start
        target = None
        for pt in route.points:
            if pt.distance_m < next_sample_d:
                continue
            if pt.distance_m > window_end:
                break
            if not self._fr_area_covered(pt.lat, pt.lon):
                target = (pt.lat, pt.lon)
                break
            next_sample_d = pt.distance_m + FR_PREFETCH_SPACING_M
        if target is not None:
            self._load_free_roam_area(target[0], target[1], prefetch=True)

    def _poll_free_roam_queue(self) -> None:
        """Apply completed OSM area loads on the Tk main thread."""
        try:
            while True:
                kind, gen, nodes, ways, source, error, dem_grid = self._fr_queue.get_nowait()
                if kind != "area" or gen != self._fr_load_gen:
                    continue
                self._fr_load_inflight = False
                req = self._fr_pending_request or {}
                self._fr_pending_request = None
                prefetch = bool(req.get("prefetch"))
                reset = bool(req.get("reset"))
                req_lat = float(req.get("lat", 0.0))
                req_lon = float(req.get("lon", 0.0))
                if error or nodes is None:
                    if not prefetch:
                        self.free_roam_status_var.set(f"OSM load failed: {error}")
                        self._log(f"Free-Roam OSM load failed: {error}", "error")
                    elif req.get("prefetch"):
                        self._fr_prefetch_failures = getattr(
                            self, "_fr_prefetch_failures", 0
                        ) + 1
                        if self._fr_prefetch_failures < 3:
                            self._maybe_schedule_free_roam_prefetch(
                                1500 * self._fr_prefetch_failures
                            )
                    continue
                self._fr_prefetch_failures = 0
                allowed = self._selected_free_roam_highways()
                merged = False
                if reset or self.free_roam_network is None:
                    self.free_roam_network = OsmNetwork(
                        nodes, ways, allowed, elevation_source=source,
                        dem_grid=dem_grid,
                    )
                    self._fr_loaded_centers = []
                    if not self.free_roam_running:
                        self.free_roam_ride = None
                else:
                    merged = True
                    net = self.free_roam_network
                    ride = self.free_roam_ride
                    lock = getattr(ride, "_lock", None) if ride is not None else None
                    if lock is not None:
                        with lock:
                            net.add_data(nodes, ways, elevation_source=source,
                                         dem_grid=dem_grid)
                    else:
                        net.add_data(nodes, ways, elevation_source=source,
                                     dem_grid=dem_grid)
                self._fr_loaded_centers.append((req_lat, req_lon))
                ridable = len(self.free_roam_network.allowed_way_list())
                if not prefetch:
                    if ridable == 0:
                        self.free_roam_status_var.set(
                            "OSM area loaded, but no ways match the enabled highway types. "
                            "Enable more types in User data -> free-roam."
                        )
                    else:
                        self.free_roam_status_var.set(
                            f"OSM area ready: {ridable} ridable ways, {len(self._fr_loaded_centers)} "
                            f"area(s) loaded, elevation {source}."
                        )
                    self.free_roam_elev_status_var.set(f"Elevation: {source}")
                    self._fr_map_render_key = None
                    if self._free_roam_tab_selected():
                        self._draw_free_roam_map(force_full=True)
                        self._refresh_free_roam_info()
                        self._maybe_update_mapillary(pane="free_roam")
                    self._log(
                        f"Free-Roam OSM area loaded: {ridable} ridable ways "
                        f"({len(nodes)} nodes, elevation {source}).",
                        "ok",
                    )
                else:
                    # Background prefetch: merge silently, redraw if visible.
                    self.free_roam_elev_status_var.set(f"Elevation: {source}")
                    self._fr_map_render_key = None
                    if self._free_roam_tab_selected():
                        self._draw_free_roam_map()
                        self._refresh_free_roam_crossing_ui_if_needed()
                if not prefetch or merged:
                    self._maybe_schedule_free_roam_prefetch(700)
        except queue.Empty:
            pass
        finally:
            try:
                self.after(100, self._poll_free_roam_queue)
            except Exception:
                pass

    def _refresh_free_roam_crossing_ui_if_needed(self) -> None:
        """Update crossing labels after prefetched ways were merged into the graph."""
        ride = self.free_roam_ride
        if ride is not None and self.free_roam_running and ride.crossing is not None:
            try:
                with ride._lock:
                    node_id = ride.crossing.node_id
                    ride._refresh_crossing(node_id)
                    if ride.crossing is not None and not ride.crossing.options:
                        # A junction with only "0" left is ignored completely.
                        ride.crossing = None
                        if ride._way_continues_past(node_id):
                            ride.last_junction_node = node_id
            except Exception:
                pass
            self._update_free_roam_crossing_ui()
            self._refresh_free_roam_info()
            self._draw_free_roam_map()

    def _center_free_roam_map(self) -> None:
        pos = self._free_roam_position()
        route_center = self._gpx_route_center()
        if pos is not None:
            self.free_roam_center = (pos.lat, pos.lon)
        elif route_center is not None and self._fr_gpx_map_mode:
            self.free_roam_center = route_center
            self._fr_view_auto_gpx = True
        elif self.free_roam_center is None:
            self._autoload_free_roam_position()
            coords = self._free_roam_coords_from_ui()
            if coords is not None:
                self.free_roam_center = coords
        self._fr_map_render_key = None
        self._draw_free_roam_map(force_full=True)

    def _free_roam_map_params(self):
        """Return (view_bounds, zoom, cache_dir, (w, h), center) for the Free-Roam map."""
        canvas = getattr(self, "fr_map_canvas", None)
        w = max(320, int(canvas.winfo_width())) if canvas is not None else 900
        h = max(220, int(canvas.winfo_height())) if canvas is not None else 500
        choice = (
            self.fr_zoom_combo.get() if hasattr(self, "fr_zoom_combo") else "auto"
        ).strip().lower()
        if choice == "auto":
            # Same map area as the GPX route tab: fit the loaded GPX track.
            bounds = self._gpx_bounds()
            zoom = (choose_zoom(bounds, w, h, pad_px=40)
                    if (bounds is not None and self._fr_gpx_map_mode) else 16)
        else:
            try:
                zoom = max(2, min(17, int(choice)))
            except (TypeError, ValueError):
                zoom = 16
        center = self.free_roam_center
        if center is None and self._fr_view_auto_gpx:
            center = self._gpx_route_center()
        if center is None and self.free_roam_ride is not None:
            p = self.free_roam_ride.position(with_grade=False)
            center = (p.lat, p.lon)
        if center is None and self.free_roam_network is not None:
            pts = [(n.lat, n.lon) for n in self.free_roam_network.nodes.values()]
            if pts:
                center = (
                    min(p[0] for p in pts) + max(p[0] for p in pts),
                    min(p[1] for p in pts) + max(p[1] for p in pts),
                )
                center = (center[0] / 2.0, center[1] / 2.0)
        if center is None:
            coords = self._free_roam_coords_from_ui()
            if coords is not None:
                center = coords
        if center is None:
            return None
        view_bounds = bounds_for_center_view(center[0], center[1], w, h, zoom)
        cache_dir = os.path.expanduser(
            self.gpx_map_cache_var.get().strip() or default_cache_dir()
        )
        return view_bounds, zoom, cache_dir, (w, h), center

    def _download_free_roam_map(self) -> None:
        if self.free_roam_network is None:
            messagebox.showwarning("Free-Roam", "Load an OSM area first.")
            return
        params = self._free_roam_map_params()
        if params is None:
            return
        view_bounds, zoom, cache_dir, _wh, _center = params
        self.gpx_map_cache_var.set(cache_dir)
        try:
            needed = tiles_for_bounds(view_bounds, zoom, padding_tiles=1)
        except Exception as exc:
            messagebox.showerror("Map download", str(exc))
            return
        if len(needed) > 500:
            if not messagebox.askokcancel(
                "Many tiles",
                f"This will download up to {len(needed)} tiles at zoom {zoom} (full visible map area). "
                "Continue?",
            ):
                return
        self._start_tile_download(view_bounds, zoom, cache_dir, needed=len(needed), auto=False)

    # ------------------------------------------------- free-roam map drawing
    @staticmethod
    def _crossing_color(number: int) -> str:
        return CROSSING_COLORS[int(number) % len(CROSSING_COLORS)]

    @staticmethod
    def _crossing_text_color(fill: str) -> str:
        """Dark text on bright badge colours, white text on darker ones."""
        try:
            value = fill.lstrip("#")
            if len(value) == 3:
                value = "".join(ch * 2 for ch in value)
            r, g, b = int(value[0:2], 16), int(value[2:4], 16), int(value[4:6], 16)
            luminance = 0.299 * r + 0.587 * g + 0.114 * b
            return "#111827" if luminance > 150 else "#ffffff"
        except Exception:
            return "#ffffff"

    def _draw_free_roam_selection_toast(self, canvas, w: int, h: int) -> None:
        """Show the rider's last junction selection for 2 s at the map top."""
        toast = getattr(self, "_fr_choice_toast", None)
        if not toast:
            return
        if not self.free_roam_running:
            self._fr_choice_toast = None
            return
        if time.monotonic() >= float(toast.get("until", 0.0)):
            self._fr_choice_toast = None
            return
        text = str(toast.get("text", ""))
        if not text:
            return
        font = getattr(self, "_fr_toast_font", None)
        if font is None:
            font = tkfont.Font(family="DejaVu Sans", size=26, weight="bold")
            self._fr_toast_font = font
        size = self._choose_font_size(font, [text], max(120, w - 32), 30, 14)
        font.configure(size=size)
        shown = self._elide_to_width(font, text, max(60, w - 32))
        tw = font.measure(shown) + 32
        th = font.metrics("linespace") + 18
        x1 = max(4, int(w / 2 - tw / 2))
        x2 = min(w - 4, int(w / 2 + tw / 2))
        y1 = 8
        y2 = y1 + th
        canvas.create_rectangle(
            x1, y1, x2, y2, fill="#0b1220", outline="#ffc857", width=2, tags="fr_live",
        )
        canvas.create_text(
            w / 2, (y1 + y2) / 2, text=shown, fill="#ffffff", font=font, tags="fr_live",
        )

    def _fr_gpx_overlay_visible(self) -> bool:
        route = getattr(self, "gpx_route", None)
        return bool(
            route is not None and getattr(route, "points", None)
            and not getattr(self, "_fr_gpx_route_left", False)
        )

    def _fr_gpx_tolerance_m(self) -> float:
        return route_tolerance_m(float(getattr(self, "_fr_gpx_dist_baseline", 0.0)))

    def _free_roam_lookahead_point(self, ahead_m: float = 35.0):
        ride = self.free_roam_ride
        if ride is None:
            return None
        net = ride.network
        target = ride.pos_m + ride.direction * ahead_m
        target = max(0.0, min(net.way_length_m(ride.way_id), target))
        xyz = net.point_on_way(ride.way_id, target)
        return (xyz[0], xyz[1]) if xyz is not None else None

    def _update_fr_gpx_route_visibility(self, point=None, ahead_point=None) -> None:
        """Hide the GPX reference line once the rider leaves the GPX route.

        The line stays visible while the current OSM position (and a short
        look-ahead on the current way) is close to the GPX track.  Leaving at a
        crossing (or turning onto a way diverging from the track) hides it
        immediately; the rider is then free to roam anywhere in the OSM area.
        """
        if not self._fr_gpx_overlay_visible():
            return
        route = self.gpx_route
        ride = self.free_roam_ride
        if point is None and ride is not None:
            point = ride.position(with_grade=False)
        if point is None:
            return
        tol = self._fr_gpx_tolerance_m()
        dist, _along = self._point_to_route_metrics(point.lat, point.lon, route)
        left = dist > tol
        if not left and ahead_point is not None:
            d_ahead, _a = self._point_to_route_metrics(ahead_point[0], ahead_point[1], route)
            left = d_ahead > tol
        if left:
            self._fr_gpx_route_left = True
            self._fr_map_render_key = None
            self._log("Rider left the GPX route: GPX reference line hidden.", "ok")

    def _draw_free_roam_map(self, force_full: bool = False) -> None:
        canvas = getattr(self, "fr_map_canvas", None)
        if canvas is None or not self._free_roam_tab_selected():
            return  # hidden tab: no needless redraws; tab change redraws it
        w = max(320, int(canvas.winfo_width()))
        h = max(220, int(canvas.winfo_height()))
        net = self.free_roam_network
        if net is None:
            canvas.delete("all")
            canvas.create_rectangle(0, 0, w, h, fill="#dfe8d8", outline="")
            canvas.create_text(
                w / 2, h / 2,
                text="Load an OSM area to show ridable streets and cyclepaths",
                fill="#445", font=("DejaVu Sans", 11),
            )
            return
        params = self._free_roam_map_params()
        if params is None:
            return
        _bounds, zoom, cache_dir, (_pw, _ph), (center_lat, center_lon) = params
        cx_px, cy_px = latlon_to_pixel(center_lat, center_lon, zoom)
        view_min_px = cx_px - w / 2.0
        view_min_py = cy_px - h / 2.0
        self._fr_map_zoom = zoom
        self._fr_map_view = {
            "zoom": float(zoom), "view_min_px": float(view_min_px),
            "view_min_py": float(view_min_py), "width": float(w), "height": float(h),
        }

        def to_canvas(lat, lon):
            px, py = latlon_to_pixel(lat, lon, zoom)
            return (px - view_min_px), (py - view_min_py)

        color = self.route_color_var.get().strip() or DEFAULT_ROUTE_COLOR
        gpx_color = self.gpx_route_color_var.get().strip() or DEFAULT_GPX_ROUTE_COLOR
        gpx_overlay = (self.gpx_route if self._fr_gpx_overlay_visible() else None)
        gpx_key = ((id(gpx_overlay), len(gpx_overlay.points),
                    round(gpx_overlay.total_distance_m, 1))
                   if gpx_overlay is not None else None)
        allowed = tuple(sorted(net.allowed_highways))
        render_key = (
            zoom, w, h, round(view_min_px, 2), round(view_min_py, 2),
            color, allowed, len(net.ways), gpx_color, gpx_key,
        )
        if force_full or render_key != self._fr_map_render_key:
            canvas.delete("all")
            canvas.create_rectangle(0, 0, w, h, fill="#dfe8d8", outline="")
            drawn, missing = self._draw_map_tiles(
                canvas, zoom, view_min_px, view_min_py, w, h, cache_dir, scale=1.0
            )
            # Highlight all allowed ways (light-blue by default, configurable)
            for way in net.allowed_way_list():
                coords = []
                for lat, lon in net.way_coords(way):
                    x, y = to_canvas(lat, lon)
                    coords.extend((x, y))
                if len(coords) >= 4:
                    canvas.create_line(*coords, fill="#1f6feb", width=4, smooth=False)
                    canvas.create_line(*coords, fill=color, width=2, smooth=False)
            # GPX route as a darker reference line while the rider is still on it.
            if gpx_overlay is not None and gpx_overlay.points:
                gcoords = []
                pts = gpx_overlay.points
                step = max(1, len(pts) // 1500)
                for p in pts[::step]:
                    x, y = to_canvas(p.lat, p.lon)
                    gcoords.extend((x, y))
                last_p = pts[-1]
                lx, ly = to_canvas(last_p.lat, last_p.lon)
                if len(gcoords) >= 2 and (gcoords[-2] != lx or gcoords[-1] != ly):
                    gcoords.extend((lx, ly))
                if len(gcoords) >= 4:
                    canvas.create_line(*gcoords, fill="#0e2438", width=7, smooth=False)
                    canvas.create_line(*gcoords, fill=gpx_color, width=4, smooth=False)
            canvas.create_rectangle(6, h - 24, 430, h - 6, fill="#f4f4f0", outline="#bbb")
            canvas.create_text(
                10, h - 15, anchor="w",
                text="Map: © OpenStreetMap contributors, style © OpenTopoMap (CC-BY-SA)",
                fill="#333", font=("DejaVu Sans", 8),
            )
            self._fr_map_render_key = render_key
            self._fr_map_drawn_tiles = drawn
            self._fr_map_missing_tiles = missing
            cur_status = self.free_roam_status_var.get().lower()
            if not self.free_roam_running and not cur_status.startswith(
                ("loading", "downloading", "free-roam", "starting point")
            ):
                self.free_roam_status_var.set(
                    f"Map zoom {zoom}: {drawn} tiles shown, {missing} missing; "
                    f"{len(net.allowed_way_list())} allowed ways."
                )

        canvas.delete("fr_live")
        ride = self.free_roam_ride
        if ride is not None:
            # Travelled path (decimated for very long rides so redraws stay fast)
            coords = []
            samples = ride.samples
            step = max(1, len(samples) // 1500)
            for s in samples[::step]:
                x, y = to_canvas(s.lat, s.lon)
                coords.extend((x, y))
            if samples and step > 1:
                x, y = to_canvas(samples[-1].lat, samples[-1].lon)
                coords.extend((x, y))
            if len(coords) >= 4:
                canvas.create_line(*coords, fill="#c62b2b", width=3, smooth=False,
                                   tags="fr_live")

            # Current way highlighted more strongly (this is way "0")
            cur_way = net.ways.get(ride.way_id)
            if cur_way is not None:
                wcoords = []
                for lat, lon in net.way_coords(cur_way):
                    x, y = to_canvas(lat, lon)
                    wcoords.extend((x, y))
                if len(wcoords) >= 4:
                    canvas.create_line(*wcoords, fill="#0b3d91", width=7, smooth=False,
                                       tags="fr_live")
                    canvas.create_line(*wcoords, fill=color, width=4, smooth=False,
                                       tags="fr_live")

            # Crossing badges: only the next junction ahead, and only while it
            # is visible in the current map view. 1..N are clockwise options,
            # 0 = turn around.  The selected (or automatic default) option is
            # highlighted; the rider can still change it before the junction.
            crossing = (ride.crossing
                        if (self.free_roam_running and ride.crossing is not None
                            and ride.crossing.options) else None)
            if crossing is not None and self._fr_node_visible(crossing.node_id):
                node = net.nodes.get(crossing.node_id)
                if node is not None:
                    nx, ny = to_canvas(node.lat, node.lon)
                    choice = crossing.choice
                    default = crossing.default_number
                    # Colour each alternative way leg with the same colour as
                    # its number badge (0 = red U-turn leg back along the
                    # current way; 1..N = outgoing ways).
                    legs = [(0, net.way_leg_points(ride.way_id, crossing.node_id,
                                                  -ride.direction))]
                    legs += [(o.number, net.way_leg_points(o.way_id, crossing.node_id,
                                                           o.direction))
                             for o in crossing.options]
                    for number, leg in legs:
                        if len(leg) < 2:
                            continue
                        lcoords: list[float] = []
                        for lat, lon in leg:
                            x, y = to_canvas(lat, lon)
                            lcoords.extend((x, y))
                        leg_color = self._crossing_color(number)
                        canvas.create_line(*lcoords, fill="#0b1220", width=9,
                                           smooth=False, tags="fr_live")
                        canvas.create_line(*lcoords, fill=leg_color, width=5,
                                           smooth=False, tags="fr_live")
                    canvas.create_oval(nx - 6, ny - 6, nx + 6, ny + 6,
                                       fill=YELLOW, outline="#111827", width=2,
                                       tags="fr_live")
                    badges = [("0", (crossing.current_heading_deg + 180.0) % 360.0, 0)]
                    badges += [(str(o.number), o.heading_deg, o.number)
                               for o in crossing.options]
                    for label, brng, number in badges:
                        rad = math.radians(brng)
                        bx = nx + math.sin(rad) * 38.0
                        by = ny - math.cos(rad) * 38.0
                        chosen = (number == choice)
                        badge_color = self._crossing_color(number)
                        rr = 15 if chosen else 12
                        canvas.create_oval(
                            bx - rr, by - rr, bx + rr, by + rr,
                            fill=badge_color,
                            outline=YELLOW if chosen else "white",
                            width=3 if chosen else 2, tags="fr_live",
                        )
                        canvas.create_text(
                            bx, by, text=label,
                            fill=self._crossing_text_color(badge_color),
                            font=("DejaVu Sans", 11, "bold"), tags="fr_live",
                        )
                    lines = [f"Next junction: auto {default}, selected {choice}"]
                    lines.append("0: Turn around (immediate)" +
                                 ("  [selected]" if choice == 0 else ""))
                    for o in crossing.options:
                        mark = "  [selected]" if o.number == choice else ""
                        lines.append(f"{o.number}: {o.label or 'way'}{mark}")
                    box_h = 14 + 14 * len(lines)
                    canvas.create_rectangle(8, 8, 270, 8 + box_h,
                                            fill="#111827", outline=YELLOW,
                                            tags="fr_live")
                    for i, ln in enumerate(lines):
                        canvas.create_text(14, 16 + i * 14, text=ln, anchor="nw",
                                           fill="white", font=("DejaVu Sans", 9),
                                           tags="fr_live")

        # Current position marker, drawn exactly like the GPX route OSM map.
        # Before the ride starts it marks the selected starting point; while
        # riding it follows the live ride position.
        marker_lat = marker_lon = None
        marker_label = ""
        if ride is not None:
            p = ride.position(with_grade=False)
            marker_lat, marker_lon = p.lat, p.lon
            last_grade = float(getattr(self, "_fr_last_grade_pct", 0.0))
            marker_label = (f"{ride.traveled_m/1000:.2f} km  {p.ele:.0f} m  "
                            f"{last_grade:+.1f}%")
        else:
            coords = self._free_roam_coords_from_ui() or self.free_roam_center
            if coords is not None:
                marker_lat, marker_lon = float(coords[0]), float(coords[1])
                key = (round(marker_lat, 6), round(marker_lon, 6), len(net.ways))
                if getattr(self, "_fr_marker_ele_key", None) != key:
                    ele = 0.0
                    near = net.nearest_point(marker_lat, marker_lon) if net is not None else None
                    if near is not None and near[3] <= 300.0:
                        xyz = net.point_on_way(near[0], near[2])
                        if xyz is not None:
                            ele = float(xyz[2])
                    self._fr_marker_ele = ele
                    self._fr_marker_ele_key = key
                else:
                    ele = float(getattr(self, "_fr_marker_ele", 0.0))
                marker_label = f"0.00 km  {ele:.0f} m  +0.0%"
        if marker_lat is not None and marker_lon is not None:
            x, y = to_canvas(marker_lat, marker_lon)
            canvas.create_line(x - 10, y, x + 10, y, fill=RED, width=2, tags="fr_live")
            canvas.create_line(x, y - 10, x, y + 10, fill=RED, width=2, tags="fr_live")
            canvas.create_oval(x - 7, y - 7, x + 7, y + 7, outline=RED, width=2,
                               tags="fr_live")
            canvas.create_oval(x - 3, y - 3, x + 3, y + 3, fill=RED, outline="white",
                               tags="fr_live")
            canvas.create_rectangle(x + 8, y - 20, x + 8 + 8 * len(marker_label), y - 4,
                                    fill="#111827", outline="", tags="fr_live")
            canvas.create_text(x + 10, y - 12, text=marker_label, anchor="w", fill="white",
                               font=("DejaVu Sans", 8, "bold"), tags="fr_live")
        if ride is not None:
            # If the junction left the visible map area, ignore the crossing.
            if self._enforce_free_roam_crossing_visibility():
                try:
                    self.after_idle(self._draw_free_roam_map)
                except Exception:
                    pass
        # Big 2-second confirmation of the rider's number/way selection at the
        # upper border of the OSM map.
        self._draw_free_roam_selection_toast(canvas, w, h)

    def _on_fr_map_press(self, event) -> None:
        self._gpx_map_drag_last = (int(event.x), int(event.y))
        try:
            self.fr_map_canvas.focus_set()
            self.fr_map_canvas.configure(cursor="fleur")
        except Exception:
            pass

    def _on_fr_map_drag(self, event) -> None:
        if self._gpx_map_drag_last is None or self.free_roam_center is None:
            return
        last_x, last_y = self._gpx_map_drag_last
        dx, dy = int(event.x) - last_x, int(event.y) - last_y
        if dx == 0 and dy == 0:
            return
        self._gpx_map_drag_last = (int(event.x), int(event.y))
        zoom = int(getattr(self, "_fr_map_zoom", 16))
        center_lat, center_lon = self.free_roam_center
        cx_px, cy_px = latlon_to_pixel(center_lat, center_lon, zoom)
        n = 2 ** zoom
        new_cx = (cx_px - dx) % (n * TILE_SIZE)
        new_cy = max(0.0, min((n * TILE_SIZE) - 1.0, cy_px - dy))
        self.free_roam_center = tile_to_latlon(new_cx / TILE_SIZE, new_cy / TILE_SIZE, zoom)
        self._fr_view_auto_gpx = False
        self._fr_map_render_key = None
        self._draw_free_roam_map(force_full=True)

    def _on_fr_map_release(self, _event=None) -> None:
        self._gpx_map_drag_last = None
        try:
            self.fr_map_canvas.configure(cursor="")
        except Exception:
            pass

    def _on_fr_map_mousewheel(self, event) -> None:
        if self.free_roam_network is None:
            return
        delta = 0
        if hasattr(event, "num") and event.num in (4, 5):
            delta = 1 if event.num == 4 else -1
        elif hasattr(event, "delta"):
            try:
                d = int(event.delta)
            except Exception:
                d = 0
            if d != 0:
                delta = 1 if d > 0 else -1
        if delta == 0:
            return
        old_zoom = int(getattr(self, "_fr_map_zoom", 16))
        new_zoom = max(2, min(17, old_zoom + delta))
        if new_zoom == old_zoom:
            return
        params = self._free_roam_map_params()
        if params is None:
            return
        _bounds, _oz, _cache, (w, h), (center_lat, center_lon) = params
        cx_px, cy_px = latlon_to_pixel(center_lat, center_lon, old_zoom)
        mouse_px = cx_px - w / 2.0 + float(getattr(event, "x", w / 2))
        mouse_py = cy_px - h / 2.0 + float(getattr(event, "y", h / 2))
        m_lat, m_lon = tile_to_latlon(mouse_px / TILE_SIZE, mouse_py / TILE_SIZE, old_zoom)
        mx, my = latlon_to_pixel(m_lat, m_lon, new_zoom)
        n = 2 ** new_zoom
        new_cx = (mx - (float(getattr(event, "x", w / 2)) - w / 2.0)) % (n * TILE_SIZE)
        new_cy = max(0.0, min((n * TILE_SIZE) - 1.0,
                              my - (float(getattr(event, "y", h / 2)) - h / 2.0)))
        self.free_roam_center = tile_to_latlon(new_cx / TILE_SIZE, new_cy / TILE_SIZE, new_zoom)
        self.fr_zoom_combo.set(str(new_zoom))
        self._fr_map_render_key = None
        self._draw_free_roam_map(force_full=True)

    def _on_fr_map_right_click(self, event) -> None:
        if self.free_roam_network is None:
            return
        self._fr_context_menu_xy = (int(event.x), int(event.y))
        try:
            self.fr_map_menu.tk_popup(int(event.x_root), int(event.y_root))
        finally:
            try:
                self.fr_map_menu.grab_release()
            except Exception:
                pass

    def _ensure_free_roam_start_area(self, lat: float, lon: float) -> None:
        """Make sure OSM ways around the selected starting point get loaded."""
        if self.free_roam_running:
            return
        if self._fr_area_covered(lat, lon):
            return
        if self._fr_load_inflight:
            try:
                self.after(
                    600,
                    lambda: self._ensure_free_roam_start_area(lat, lon)
                    if not self.free_roam_running else None,
                )
            except Exception:
                pass
            return
        view_center = self.free_roam_center or self._gpx_route_center() or (lat, lon)
        self.free_roam_center = (view_center[0], view_center[1])
        self._load_free_roam_area(
            lat, lon, reset=self.free_roam_network is None,
            view_center=view_center,
        )

    def _set_free_roam_start_from_map_click(self) -> None:
        if self.free_roam_running:
            messagebox.showinfo(
                "Free-Roam", "Stop the running Free-Roam ride before setting a starting point."
            )
            return
        latlon = self._fr_map_canvas_to_latlon(*self._fr_context_menu_xy or (0, 0))
        if latlon is None:
            return
        lat, lon = latlon
        # A click on/near the loaded GPX route always sets the start there,
        # even when OSM ways for that part of the route are not loaded yet.
        route = getattr(self, "gpx_route", None)
        if route is not None and getattr(route, "points", None):
            plat, plon, pdist, palong = route_project_point(lat, lon, route.points)
            zoom = int(getattr(self, "_fr_map_zoom", 16))
            m_per_px = 156543.03392 * max(0.1, math.cos(math.radians(lat))) / (2 ** zoom)
            tol = max(300.0, 4.0 * m_per_px)
            if pdist <= tol:
                snapped = (float(plat), float(plon))
                self._fr_start_point = snapped
                self._fr_coords_auto_from_gpx = False
                self.free_roam_lat_var.set(f"{snapped[0]:.6f}")
                self.free_roam_lon_var.set(f"{snapped[1]:.6f}")
                self._fr_view_auto_gpx = False
                self._fr_gpx_map_mode = True
                self._fr_gpx_route_left = False
                self.free_roam_status_var.set(
                    f"Starting point set on GPX route: {snapped[0]:.5f}, "
                    f"{snapped[1]:.5f} ({palong/1000:.2f} km)."
                )
                self._log(
                    f"Free-Roam starting point set on GPX route at "
                    f"{snapped[0]:.5f}, {snapped[1]:.5f} ({palong/1000:.2f} km).",
                    "ok",
                )
                self._fr_map_render_key = None
                # Forget any previous (stopped) ride so the marker shows the
                # new starting point immediately.
                self.free_roam_ride = None
                self._fr_last_grade_pct = 0.0
                self._update_free_roam_crossing_ui()
                # Load OSM ways around the new start (merge into loaded graph
                # or start fresh if nothing is loaded yet) and show the marker.
                self._ensure_free_roam_start_area(snapped[0], snapped[1])
                self._draw_free_roam_map(force_full=True)
                return
        net = self.free_roam_network
        if net is None:
            messagebox.showwarning(
                "Starting point",
                "No GPX route near this point and no OSM area loaded. "
                "Use 'load OSM area here' first.",
            )
            return
        near = net.nearest_point(lat, lon)
        if near is None or near[3] > 300.0:
            messagebox.showwarning(
                "Starting point",
                "No GPX route or ridable OSM way within 300 m of that point.",
            )
            return
        self._fr_start_point = latlon
        self._fr_coords_auto_from_gpx = False
        self.free_roam_lat_var.set(f"{latlon[0]:.6f}")
        self.free_roam_lon_var.set(f"{latlon[1]:.6f}")
        self.free_roam_center = latlon
        self._fr_view_auto_gpx = False
        self.free_roam_ride = None
        self._fr_last_grade_pct = 0.0
        self._update_free_roam_crossing_ui()
        self.free_roam_status_var.set(
            f"Starting point set: {latlon[0]:.5f}, {latlon[1]:.5f} "
            f"({near[3]:.0f} m to nearest ridable way)."
        )
        self._fr_map_render_key = None
        self._ensure_free_roam_start_area(lat, lon)
        self._draw_free_roam_map(force_full=True)

    # --------------------------------------------------- free-roam ride logic
    def _free_roam_position(self):
        if self.free_roam_ride is not None:
            return self.free_roam_ride.position(window_m=self._grade_window_m())
        return None

    def _free_roam_crosshair_position(self):
        """Position shown by the red crosshair marker (ride or start point)."""
        ride = self.free_roam_ride
        if ride is not None:
            return ride.position(with_grade=False)
        coords = self._free_roam_coords_from_ui() or self.free_roam_center
        if coords is None:
            return None
        return GpxPoint(lat=float(coords[0]), lon=float(coords[1]), ele=0.0)

    def _autoload_free_roam_area_for_gpx(self, coords=None) -> None:
        """Load the OSM area around the GPX start point while Free-Roam is shown."""
        if not self._free_roam_tab_selected() or self.free_roam_running:
            return
        if coords is None:
            coords = self._gpx_start_coords()
        if coords is None:
            return
        if self._fr_load_inflight:
            try:
                self.after(500, lambda c=coords: self._autoload_free_roam_area_for_gpx(c))
            except Exception:
                pass
            return
        center = self._gpx_route_center() or (coords[0], coords[1])
        self.free_roam_center = center
        self._fr_view_auto_gpx = True
        self._fr_gpx_map_mode = True
        self._fr_gpx_route_left = False
        self._fr_map_render_key = None
        if hasattr(self, "fr_zoom_combo"):
            self.fr_zoom_combo.set("auto")
        self._load_free_roam_area(
            coords[0], coords[1], reset=True, view_center=center
        )

    def _start_free_roam_virtual_ride(self) -> None:
        if not self.virtual_mode or self.worker is None or not self.connected:
            messagebox.showwarning(
                "Virtual rider",
                "Select 'VIRTUAL RIDER' in the connection drop-down and press Connect first.",
            )
            return
        if self.free_roam_running:
            messagebox.showinfo("Free-Roam", "A Free-Roam ride is already running.")
            return
        self._start_free_roam_ride()

    def _stop_free_roam_virtual_ride(self) -> None:
        if self.free_roam_running:
            self._stop_free_roam_ride()

    def _start_free_roam_ride(self) -> None:
        if self.free_roam_running:
            messagebox.showinfo("Free-Roam", "A Free-Roam ride is already running.")
            return
        if self.workout_running or self.gpx_running:
            messagebox.showinfo(
                "Already active", "Stop the current workout or GPX route first."
            )
            return
        if self.connected is False or self.worker is None:
            messagebox.showwarning(
                "Not connected",
                "Select a serial port (or SIMULATION / VIRTUAL RIDER) and press Connect first.",
            )
            return
        net = self.free_roam_network
        if net is None or not net.allowed_way_list():
            messagebox.showwarning(
                "No OSM data", "Load an OSM area with ridable ways first."
            )
            return
        start = getattr(self, "_fr_start_point", None) or self._free_roam_coords_from_ui()
        if start is None:
            start = self.free_roam_center
        if start is None:
            messagebox.showwarning("Free-Roam", "Set a starting point or load an OSM area first.")
            return
        near = net.nearest_point(*start)
        if near is None or near[3] > 300.0:
            if self._fr_load_inflight:
                messagebox.showinfo(
                    "OSM data",
                    "OSM ways around the starting point are still loading. "
                    "Please try again in a moment.",
                )
            elif not self._fr_area_covered(start[0], start[1]):
                self._ensure_free_roam_start_area(start[0], start[1])
                messagebox.showinfo(
                    "OSM data",
                    "OSM ways around the starting point are being loaded. "
                    "Press Start ride again once loading has finished.",
                )
            else:
                messagebox.showwarning(
                    "Starting point",
                    "No ridable OSM way within 300 m of the starting point. "
                    "Enable more highway types or choose another starting point.",
                )
            return
        try:
            # Only the single next junction directly ahead that is visible in
            # the current OSM map view may trigger crossing choices.
            ride = FreeRoamRide(net, start[0], start[1],
                                crossing_visible=self._fr_node_visible)
        except Exception as exc:
            messagebox.showerror("Free-Roam", str(exc))
            return

        self.free_roam_ride = ride
        self.free_roam_running = True
        self.free_roam_paused = False
        self._fr_last_traveled_m = 0.0
        self._fr_last_frame_time = time.monotonic()
        self._fr_last_profile_draw = 0.0
        self._fr_last_center_time = 0.0
        self._fr_last_grade_pct = 0.0
        self._fr_view_auto_gpx = False
        self._fr_prefetch_failures = 0
        self._fr_dead_end_announced = False
        self._fr_auto_paused_dead_end = False
        self._fr_gpx_route_left = True
        self._fr_gpx_dist_baseline = 0.0
        route = getattr(self, "gpx_route", None)
        if route is not None and getattr(route, "points", None):
            dist0 = self._point_to_route_metrics(start[0], start[1], route)[0]
            if dist0 <= 80.0:
                # Starting on the GPX route: show the darker reference line
                # until the rider leaves the route.
                self._fr_gpx_route_left = False
                self._fr_gpx_dist_baseline = dist0
        self._fr_start_distance_km = 0.0 if self.virtual_mode else (
            float(self.last_data.distance_km) if self.last_data else 0.0
        )
        self.free_roam_last_applied_watts = None
        self.free_roam_last_apply_time = 0.0
        self._filtered_speed_kmh = None
        self._speed_filter_time = None
        self._mly_reset("free_roam")
        self._fr_virtual_started = False
        self._fr_recorder_started = False
        self.fr_pause_button.config(text="Pause")

        grade = ride.grade_pct(self._grade_window_m())
        params = self._virtual_ride_params()
        v = speed_from_gear(params["rollout_m"], params["cadence_rpm"])
        if self.virtual_mode:
            self.target_watts = self._resistance_watts(grade, speed_kmh=v)
            self.target_var.set(self.target_watts)
            self.tile_target.set(str(self.target_watts))
            self.free_roam_last_applied_watts = self.target_watts
            self.worker.submit("start_ride", FreeRoamRouteAdapter(ride), 0.0, False, params)
            self.virtual_ride_active = True
            self._fr_virtual_started = True
            mode = "virtual rider"
        else:
            watts = self._gpx_target_watts(grade, speed_kmh=v)
            self.target_watts = watts
            self.target_var.set(watts)
            self.tile_target.set(str(watts))
            self._submit("take_control", watts)
            self.free_roam_last_applied_watts = watts
            self.free_roam_last_apply_time = time.monotonic()
            self.in_control = True
            self.control_label.config(text="IN CONTROL (program 0)", fg=GREEN)
            mode = "ergometer"

        if self.recorder is None:
            self._start_recording(auto=True, workout_name="Free-Roam")
            self._fr_recorder_started = self.recorder is not None

        way = net.ways.get(ride.way_id)
        label = (way.name or way.highway) if way else "OSM way"
        self.free_roam_status_var.set(f"Free-Roam running ({mode}): {label}")
        self.virtual_ride_status_var.set(
            f"Free-Roam virtual ride running at {self.target_watts} W, "
            f"gear {params['gear']}, {params['cadence_rpm']:.0f} rpm, v {v:.1f} km/h"
        )
        self._log(f"Free-Roam ride started ({mode}) on {label}, {self.target_watts} W", "ok")
        self._update_free_roam_crossing_ui()
        self._refresh_free_roam_info()
        self._refresh_free_roam_live_values()
        self._draw_free_roam_profile()
        # If "Center map" is enabled and the start point is more than 10 % off
        # center in the current view, center on the rider right away.
        self._maybe_center_free_roam_on_position(ride.position(with_grade=False))
        self._draw_free_roam_map(force_full=True)
        self._maybe_update_mapillary(pane="free_roam", force=True)
        self._maybe_schedule_free_roam_prefetch(400)

    def _apply_free_roam_target(self, force: bool = False) -> None:
        ride = self.free_roam_ride
        if ride is None or self.virtual_mode:
            return
        grade = ride.grade_pct(self._grade_window_m())
        watts = self._gpx_target_watts(grade)
        now = time.monotonic()
        changed = (self.free_roam_last_applied_watts is None
                   or abs(watts - self.free_roam_last_applied_watts) >= 5)
        if force or (changed and (now - self.free_roam_last_apply_time) >= 2.0):
            self.target_watts = watts
            self.target_var.set(watts)
            self.tile_target.set(str(watts))
            self._submit("set_watt", watts)
            self.free_roam_last_applied_watts = watts
            self.free_roam_last_apply_time = now

    def _handle_free_roam_dead_end(self) -> None:
        """At a true dead end: stay put, never auto-turn; stop the virtual rider."""
        ride = self.free_roam_ride
        if ride is None or not getattr(ride, "at_dead_end", False):
            return
        if not self._fr_dead_end_announced:
            self._fr_dead_end_announced = True
            self.free_roam_status_var.set(
                "Free-Roam: dead end - press 0 to turn around"
            )
            self._log(
                "Free-Roam: dead end reached - press 0 to turn around.", "info"
            )
            self._fr_choice_toast = {
                "text": "Dead end - press 0 to turn around",
                "until": time.monotonic() + 3.0,
            }
            try:
                self.after(3050, self._draw_free_roam_map)
            except Exception:
                pass
        if self.virtual_mode and not self.free_roam_paused:
            # Stop the virtual pedalling so speed/power no longer run while
            # the map position cannot progress.
            self.free_roam_paused = True
            self._fr_auto_paused_dead_end = True
            self.free_roam_last_applied_watts = 0
            self._virtual_submit("pause_ride")
            self.fr_pause_button.config(text="Resume")
        if self._free_roam_tab_selected():
            self._refresh_free_roam_info()
            self._refresh_free_roam_live_values()
            self._draw_free_roam_map()

    def _update_free_roam_from_data(self, data: RunData) -> None:
        ride = self.free_roam_ride
        if ride is None or not self.free_roam_running or self.free_roam_paused:
            return
        traveled_m = max(
            0.0, (float(data.distance_km) - float(self._fr_start_distance_km)) * 1000.0
        )
        delta_m = max(0.0, traveled_m - self._fr_last_traveled_m)
        self._fr_last_traveled_m = traveled_m
        now = time.monotonic()
        dt = 0.0 if self._fr_last_frame_time is None else max(0.0, now - self._fr_last_frame_time)
        self._fr_last_frame_time = now
        grade = ride.grade_pct(self._grade_window_m())
        prev_crossing_node = ride.crossing.node_id if ride.crossing is not None else None
        # advance() never waits at a junction: it publishes the upcoming ways
        # and automatically takes the default/selected one on arrival.
        ride.advance(
            delta_m, power_w=data.power_w, cadence_rpm=data.cadence_rpm,
            heart_rate=data.heart_rate, speed_kmh=data.speed_kmh,
            grade_pct=grade, dt_s=dt,
        )
        new_crossing_node = ride.crossing.node_id if ride.crossing is not None else None
        if new_crossing_node != prev_crossing_node:
            self._update_free_roam_crossing_ui()
        if getattr(ride, "at_dead_end", False):
            self._handle_free_roam_dead_end()
        elif self._fr_dead_end_announced:
            self._fr_dead_end_announced = False
            self._fr_auto_paused_dead_end = False
        if self.virtual_mode:
            watts = int(round(float(data.power_w)))
            self.target_watts = watts
            self.target_var.set(watts)
            self.tile_target.set(str(watts))
            self.free_roam_last_applied_watts = watts
        else:
            self._apply_free_roam_target(force=False)
        # GPX reference line disappears as soon as the rider leaves the route.
        if self._fr_gpx_overlay_visible():
            p_now = ride.position(with_grade=False)
            self._update_fr_gpx_route_visibility(
                p_now, self._free_roam_lookahead_point(35.0)
            )
        # Keep OSM ways loaded around the rider and along the GPX route ahead.
        if now - self._fr_last_prefetch_check >= FR_PREFETCH_POLL_S:
            self._fr_last_prefetch_check = now
            self._maybe_schedule_free_roam_prefetch(50)
        # Keep the ride state machine advancing even when another main tab is
        # visible, but only touch the (hidden) Free-Roam widgets while shown.
        if not self._free_roam_tab_selected():
            return
        # Reuse the grade already computed for this frame instead of running
        # the Gaussian profile walk again in position().
        point = ride.position(with_grade=False)
        point.grade_pct = grade
        self._refresh_free_roam_info(point)
        self._refresh_free_roam_live_values(point)
        if now - self._fr_last_profile_draw >= 0.25:
            self._fr_last_profile_draw = now
            self._draw_free_roam_profile()
        self._maybe_update_mapillary(point, pane="free_roam")
        self._maybe_center_free_roam_on_position(point)
        # The OSM map itself is redrawn by the periodic OSM refresh timer
        # (_redraw_gpx_map); no synchronous canvas redraw per data frame.

    def _fr_node_visible(self, node_id: int) -> bool:
        """True if the OSM node lies inside the currently displayed Free-Roam map."""
        ride = self.free_roam_ride
        net = ride.network if ride is not None else self.free_roam_network
        canvas = getattr(self, "fr_map_canvas", None)
        view = getattr(self, "_fr_map_view", None)
        if net is None or canvas is None or not view:
            return False
        try:
            if not canvas.winfo_ismapped():
                return False
            node = net.nodes.get(int(node_id))
            if node is None:
                return False
            zoom = int(view["zoom"])
            px, py = latlon_to_pixel(node.lat, node.lon, zoom)
            x = px - float(view["view_min_px"])
            y = py - float(view["view_min_py"])
            w = float(view["width"])
            h = float(view["height"])
        except Exception:
            return False
        margin = 12.0
        return margin <= x <= w - margin and margin <= y <= h - margin

    def _maybe_update_crossing_visibility_later(self) -> None:
        def check() -> None:
            ride = self.free_roam_ride
            if (ride is not None and self.free_roam_running
                    and ride.crossing is not None and self._free_roam_tab_selected()):
                if self._enforce_free_roam_crossing_visibility():
                    self._draw_free_roam_map()
        try:
            self.after(80, check)
        except Exception:
            pass

    def _enforce_free_roam_crossing_visibility(self) -> bool:
        """Dismiss the junction preview if its junction left the visible map view."""
        ride = self.free_roam_ride
        if ride is None or not self.free_roam_running or ride.crossing is None:
            return False
        canvas = getattr(self, "fr_map_canvas", None)
        if canvas is None or not canvas.winfo_ismapped():
            return False  # not yet laid out / tab hidden: decide once visible
        if self._fr_node_visible(ride.crossing.node_id):
            return False
        if getattr(self, "_fr_skipping_crossing", False):
            return False
        self._fr_skipping_crossing = True
        try:
            skipped = ride.skip_crossing()
        finally:
            self._fr_skipping_crossing = False
        if not skipped:
            return False
        self._update_free_roam_crossing_ui()
        self._refresh_free_roam_info()
        self._log("Free-Roam junction ignored: it is not visible on the map view.")
        return True

    def _maybe_center_free_roam_on_position(self, point, force: bool = False) -> None:
        if point is None or not bool(getattr(self, "gpx_center_map_var", None) and
                                    self.gpx_center_map_var.get()):
            return
        if not force and not self._free_roam_tab_selected():
            return
        now = time.monotonic()
        if not force and now - getattr(self, "_fr_last_center_time", 0.0) < 1.0:
            return
        params = self._free_roam_map_params()
        if params is None:
            if force:
                self.free_roam_center = (float(point.lat), float(point.lon))
                self._fr_map_render_key = None
                self._fr_last_center_time = now
            return
        _b, zoom, _c, (w, h), _center = params
        view = getattr(self, "_fr_map_view", None)
        if view is None:
            if force:
                self.free_roam_center = (float(point.lat), float(point.lon))
                self._fr_map_render_key = None
                self._fr_last_center_time = now
            return
        cx_px, cy_px = latlon_to_pixel(point.lat, point.lon, zoom)
        if not force and not is_off_center(
            point.lat, point.lon, zoom,
            float(view["view_min_px"]), float(view["view_min_py"]),
            w, h, threshold=0.10,
        ):
            return
        n = 2 ** zoom
        self.free_roam_center = tile_to_latlon(
            (cx_px % (n * TILE_SIZE)) / TILE_SIZE,
            max(0.0, min((n * TILE_SIZE) - 1.0, cy_px)) / TILE_SIZE,
            zoom,
        )
        self._fr_map_render_key = None
        self._fr_last_center_time = now

    def _pause_resume_free_roam(self) -> None:
        if not self.free_roam_running:
            return
        if self.free_roam_paused and self._fr_auto_paused_dead_end:
            ride = self.free_roam_ride
            if ride is not None and getattr(ride, "at_dead_end", False):
                self.free_roam_status_var.set(
                    "Free-Roam: dead end - press 0 to turn around"
                )
                return
        self.free_roam_paused = not self.free_roam_paused
        self.fr_pause_button.config(text="Resume" if self.free_roam_paused else "Pause")
        if self.virtual_mode:
            self._virtual_submit("pause_ride" if self.free_roam_paused else "resume_ride")
        elif self.free_roam_paused:
            self._submit("set_watt", 25)
        else:
            self._apply_free_roam_target(force=True)
        self.free_roam_status_var.set(
            "Free-Roam paused" if self.free_roam_paused else "Free-Roam running"
        )
        self._log("Free-Roam paused." if self.free_roam_paused else "Free-Roam resumed.")

    def _stop_free_roam_ride(self, save_gpx: bool = True) -> None:
        if not self.free_roam_running:
            return
        if self.virtual_mode:
            self._virtual_submit("stop_ride")
        else:
            self._submit("release_control")
            self.in_control = False
            self.control_label.config(text="not in control", fg=MUTED)
        self.free_roam_running = False
        self.free_roam_paused = False
        self._fr_dead_end_announced = False
        self._fr_auto_paused_dead_end = False
        if self.free_roam_ride is not None:
            try:
                with self.free_roam_ride._lock:
                    self.free_roam_ride.skip_crossing()
            except Exception:
                pass
        self.fr_pause_button.config(text="Pause")
        if getattr(self, "_fr_virtual_started", False):
            self.virtual_ride_active = False
            self._fr_virtual_started = False
        if getattr(self, "_fr_recorder_started", False):
            self._stop_recording()
            self._fr_recorder_started = False
        self.free_roam_status_var.set("Free-Roam ride stopped")
        self.virtual_ride_status_var.set("Stopped")
        self._log("Free-Roam ride stopped.")
        self._update_free_roam_crossing_ui()
        if save_gpx:
            self._save_free_roam_gpx()
        self._refresh_free_roam_info()
        self._refresh_free_roam_live_values()
        self._draw_free_roam_map(force_full=True)

    def _turn_around_free_roam_now(self) -> bool:
        """Immediately reverse direction at the current position (shortcut 0)."""
        ride = self.free_roam_ride
        if ride is None or not self.free_roam_running:
            return False
        ride.turn_around_now()
        self._fr_last_frame_time = time.monotonic()
        self._fr_dead_end_announced = False
        if self._fr_auto_paused_dead_end:
            # The virtual rider was paused at the dead end; turning around
            # resumes it riding back the other way.
            self._fr_auto_paused_dead_end = False
            self.free_roam_paused = False
            self.fr_pause_button.config(text="Pause")
            if self.virtual_mode:
                self._virtual_submit("resume_ride")
        self.free_roam_status_var.set("Free-Roam: turning around (0)")
        self._log("Free-Roam: turned around immediately (0).", "ok")
        self._fr_choice_toast = {
            "text": "Selected 0: Turn around",
            "until": time.monotonic() + 2.0,
        }
        self._update_free_roam_crossing_ui()
        if not self.virtual_mode and not self.free_roam_paused:
            self._apply_free_roam_target(force=True)
        self._refresh_free_roam_info()
        self._refresh_free_roam_live_values()
        self._draw_free_roam_profile()
        self._draw_free_roam_map()
        try:
            self.after(2050, self._draw_free_roam_map)
        except Exception:
            pass
        return True

    def _choose_free_roam_way(self, number: int) -> bool:
        """Override the upcoming junction option (can be changed any time before it)."""
        ride = self.free_roam_ride
        if ride is None or not self.free_roam_running:
            return False
        try:
            number = int(number)
        except (TypeError, ValueError):
            return False
        if number == 0:
            # 0 always means immediate U-turn at the current position.
            return self._turn_around_free_roam_now()
        if ride.crossing is None:
            return False
        if not ride.select_option(number):
            return False
        crossing = ride.crossing
        opt = crossing.options[number - 1] if number - 1 < len(crossing.options) else None
        label = opt.label if opt and opt.label else "way"
        desc = f"Way {number} ({label})"
        self.free_roam_status_var.set(f"Free-Roam: next junction -> {desc}")
        self._log(f"Free-Roam junction choice set: {desc} (may be changed before junction).", "ok")
        # Show the rider's selection for 2 seconds in a big font at the top of
        # the OSM map.
        self._fr_choice_toast = {
            "text": f"Selected {number}: {label}",
            "until": time.monotonic() + 2.0,
        }
        self._update_free_roam_crossing_ui()
        self._refresh_free_roam_info()
        self._draw_free_roam_map()
        try:
            self.after(2050, self._draw_free_roam_map)
        except Exception:
            pass
        return True

    def _update_free_roam_crossing_ui(self) -> None:
        ride = self.free_roam_ride
        frame = getattr(self, "fr_crossing_buttons_frame", None)
        crossing = (ride.crossing
                    if (ride is not None and self.free_roam_running
                        and ride.crossing is not None and ride.crossing.options)
                    else None)
        count = 0 if crossing is None else len(crossing.options)
        node_id = crossing.node_id if crossing is not None else None
        prev_key = (getattr(self, "_fr_crossing_node", None), self._fr_crossing_choice_count)
        if (node_id, count) != prev_key:
            self._fr_crossing_node = node_id
            self._fr_crossing_choice_count = count
            self._fr_crossing_waiting = crossing is not None
            if frame is not None:
                for child in frame.winfo_children():
                    child.destroy()
                if crossing is not None:
                    for n in range(count + 1):
                        ttk.Button(
                            frame, text=str(n), width=3, padding=(4, 6),
                            command=lambda choice=n: self._choose_free_roam_way(choice),
                        ).pack(side="left", padx=(0, 4), pady=(0, 4))
        if crossing is None:
            way = ride.network.ways.get(ride.way_id) if ride else None
            label = (way.name or way.highway) if way else "no way"
            self.free_roam_crossing_var.set(f"No crossing - riding {label}")
        else:
            choice = crossing.choice
            default = crossing.default_number
            kind = "rider" if crossing.overridden else "auto"
            lines = [f"Next junction: {kind} choice {choice} (default {default})"]
            lines.append("0: Turn around (immediate)" +
                         ("  [selected]" if choice == 0 else ""))
            for opt in crossing.options:
                mark = "  [selected]" if opt.number == choice else ""
                lines.append(f"{opt.number}: {opt.label or 'way'}{mark}")
            self.free_roam_crossing_var.set("\n".join(lines))

    def _save_free_roam_gpx(self, path: Optional[str] = None) -> Optional[str]:
        ride = self.free_roam_ride
        if ride is None or not ride.samples:
            if path is not None:
                messagebox.showinfo("Save GPX", "No Free-Roam ride samples to save.")
            return None
        folder = os.path.expanduser(self.record_folder_var.get().strip() or "~")
        try:
            os.makedirs(folder, exist_ok=True)
        except OSError:
            folder = os.path.expanduser("~")
        name = f"free_roam_{datetime.now():%Y%m%d_%H%M%S}"
        target = path or os.path.join(folder, name + ".gpx")
        try:
            with open(target, "w", encoding="utf-8") as fh:
                fh.write(ride.to_gpx(name=name))
        except Exception as exc:
            self._log(f"Could not save Free-Roam GPX: {exc}", "error")
            messagebox.showerror("Save GPX", str(exc))
            return None
        self._log(
            f"Free-Roam ride saved as GPX ({len(ride.samples)} points, "
            f"power/cadence/HR + OSM map data): {target}",
            "ok",
        )
        self.free_roam_status_var.set(f"Ride saved as GPX: {target}")
        return target

    def _save_free_roam_gpx_dialog(self) -> None:
        if self.free_roam_ride is None or not self.free_roam_ride.samples:
            messagebox.showinfo("Save GPX", "No Free-Roam ride samples to save.")
            return
        folder = os.path.expanduser(self.record_folder_var.get().strip() or "~")
        initial = f"free_roam_{datetime.now():%Y%m%d_%H%M%S}.gpx"
        path = filedialog.asksaveasfilename(
            title="Save Free-Roam ride as GPX",
            initialdir=folder, initialfile=initial, defaultextension=".gpx",
            filetypes=[("GPX files", "*.gpx"), ("All files", "*.*")],
        )
        if path:
            self._save_free_roam_gpx(path)

    def _set_fr_info_text(self, txt: str) -> None:
        self._fr_info_text = txt
        try:
            lines = (txt.splitlines()[:2] + ["", ""])[:2]
            self.fr_info_label.config(text="\n".join(lines))
        except Exception:
            pass

    def _refresh_free_roam_info(self, point=None) -> None:
        ride = self.free_roam_ride
        label = getattr(self, "fr_info_label", None)
        if label is None:
            return
        if ride is None:
            self._set_fr_info_text(
                "Load an OSM area, then start a Free-Roam ride.\n"
                "Use 0..9 before a junction to override the auto choice; "
                "+ / - (also numpad) shift gears."
            )
            return
        if point is None:
            point = ride.position(window_m=self._grade_window_m())
        self._fr_last_grade_pct = float(point.grade_pct)
        way = ride.network.ways.get(ride.way_id)
        highway = way.highway if way else "-"
        name = (way.name or highway) if way else "-"
        crossing = (ride.crossing
                    if (self.free_roam_running and ride.crossing is not None
                        and ride.crossing.options) else None)
        if crossing is not None:
            sel_txt = f"{crossing.choice} ({'rider' if crossing.overridden else 'auto'})"
            choices = ", ".join(
                [f"0:turn"] + [f"{o.number}:{o.label or 'way'}" for o in crossing.options]
            )
        else:
            sel_txt = "none"
            choices = "none"
        mins = ride.elapsed_s / 60.0
        txt = (
            f"Way: {name} ({highway})  |  Dist: {ride.traveled_m/1000:.2f} km  "
            f"Time: {mins:.1f} min  Next: {sel_txt}\n"
            f"Alt: {point.ele:.0f} m  Grade: {point.grade_pct:+.1f}%  "
            f"Target: {self.target_watts} W  |  Choices: {choices}"
        )
        self._set_fr_info_text(txt)

    def _refresh_free_roam_live_values(self, point=None) -> None:
        label = getattr(self, "fr_live_label", None)
        if label is None:
            return
        data = self.last_data
        ride = self.free_roam_ride
        power_w = int(round(float(data.power_w))) if data is not None else 0
        speed = float(data.speed_kmh) if data is not None else 0.0
        hr = int(data.heart_rate) if (data is not None and data.heart_rate) else 0
        cadence = int(round(float(data.cadence_rpm))) if data is not None else 0
        dist_km = (ride.traveled_m / 1000.0) if ride is not None else 0.0
        if self.free_roam_running:
            power_w = (
                self.free_roam_last_applied_watts
                if self.free_roam_last_applied_watts is not None
                else self.target_watts
            )
            speed = float(data.speed_kmh) if (self.virtual_mode and data is not None) \
                else self._computed_speed_kmh()
        hr_label = getattr(self, "fr_hr_label", None)
        cad_label = getattr(self, "fr_cadence_label", None)
        grade_label = getattr(self, "fr_grade_label", None)
        if hr_label is not None:
            hr_label.config(text=f"HEARTRATE {hr if hr else '--'} bpm")
        if cad_label is not None:
            cad_label.config(text=f"CADENCE {cadence if cadence else '--'} rpm")
        label.config(
            text=f"POWER {power_w} W    DIST {dist_km:.2f} km    SPEED {speed:.1f} km/h"
        )
        grade_text = "GRADE --.- %"
        if ride is not None:
            if point is None:
                point = ride.position(window_m=self._grade_window_m())
            if point is not None:
                self._fr_last_grade_pct = float(point.grade_pct)
                grade_text = f"GRADE {float(point.grade_pct):+.1f} %"
            self._update_resistance_calculation(
                point=point,
                speed=float(data.speed_kmh) if (self.virtual_mode and data is not None) else None,
                grade_pct=float(point.grade_pct) if point is not None else 0.0,
            )
        if grade_label is not None:
            grade_label.config(text=grade_text)
        self._fit_free_roam_live_font()

    def _fit_free_roam_live_font(self) -> None:
        """Keep POWER/DIST/SPEED on one row in the Free-Roam stats panel."""
        label = getattr(self, "fr_live_label", None)
        canvas = getattr(self, "fr_mini_profile", None)
        font = getattr(self, "_fr_live_font", None)
        if label is None or font is None:
            return
        stats_w = label.winfo_width()
        if stats_w <= 10:
            stats_w = 600
        profile_w = canvas.winfo_width() if canvas is not None and canvas.winfo_ismapped() else 0
        budget = max(120, stats_w - (profile_w + 12 if profile_w > 10 else 0) - 12)
        text = str(label.cget("text"))
        key = (text, budget, stats_w)
        if key == getattr(self, "_fr_live_fit_key", None):
            return
        self._fr_live_fit_key = key
        self._choose_font_size(font, [text], budget, 26, 9)

    def _draw_free_roam_profile(self) -> None:
        """Free-Roam elevation profile: only the ridden part, filled from start.

        Future ways are unknown in Free-Roam, so unlike the GPX route profile
        this graph covers distance 0 (starting point) to the current position.
        The current position is therefore always at the right boundary of the
        plot and the curve fills from left to right while riding.
        """
        canvas = getattr(self, "fr_mini_profile", None)
        if canvas is None or not canvas.winfo_ismapped():
            return
        w = max(150, canvas.winfo_width())
        h = max(60, canvas.winfo_height())
        canvas.delete("all")
        ride = self.free_roam_ride
        if ride is None:
            canvas.create_text(
                w / 2, h / 2, text="Free-Roam profile (ridden distance)", fill=MUTED,
                font=("DejaVu Sans", 8),
            )
            return
        left, right, top, bottom = 34, 8, 10, 14
        pw, ph = max(10, w - left - right), max(10, h - top - bottom)

        # Build (distance_from_start_m, elevation_m) from the starting point and
        # the already ridden samples only (nothing from the future way).
        slat, slon, sele = getattr(ride, "start_point", (0.0, 0.0, 0.0))
        prof: list[tuple[float, float]] = [(0.0, float(sele))]
        prev_lat, prev_lon = float(slat), float(slon)
        cum = 0.0
        for s in ride.samples:
            step = haversine_m(prev_lat, prev_lon, s.lat, s.lon)
            prev_lat, prev_lon = s.lat, s.lon
            if step < 0.05 and len(prof) > 1:
                # Same place (or updated telemetry): keep the latest elevation.
                prof[-1] = (cum, float(s.ele))
                continue
            cum += step
            prof.append((cum, float(s.ele)))
        if len(prof) == 1:
            prof[0] = (0.0, float(ride.position(with_grade=False).ele))

        span = max(prof[-1][0], 1e-6)
        eles = [e for _d, e in prof]
        min_ele, max_ele = min(eles), max(eles)
        if abs(max_ele - min_ele) < 5:
            mid = (max_ele + min_ele) / 2.0
            min_ele, max_ele = mid - 5.0, mid + 5.0

        def x_of(dist_m: float) -> float:
            return left + (max(0.0, min(span, dist_m)) / span) * pw

        def y_of(ele: float) -> float:
            return top + (1.0 - (ele - min_ele) / (max_ele - min_ele)) * ph

        coords: list[float] = []
        for dist_m, ele in prof:
            coords.extend((x_of(dist_m), y_of(ele)))
        if len(prof) >= 2:
            canvas.create_polygon(
                *([coords[0], h - bottom] + coords + [coords[-2], h - bottom]),
                fill="#22384a", outline="",
            )
            canvas.create_line(*coords, fill=CYAN, width=2)
        # Current position marker at the right boundary (x = left + pw).
        cx = (w - right) if len(prof) == 1 else x_of(prof[-1][0])
        cy = y_of(prof[-1][1])
        canvas.create_line(cx, top, cx, h - bottom, fill=RED, width=2)
        canvas.create_oval(cx - 3, cy - 3, cx + 3, cy + 3, fill=RED, outline="white")

        canvas.create_text(left - 4, top, text=f"{max_ele:.0f}", anchor="e",
                           fill=MUTED, font=("DejaVu Sans", 7))
        canvas.create_text(left - 4, h - bottom, text=f"{min_ele:.0f}", anchor="e",
                           fill=MUTED, font=("DejaVu Sans", 7))
        canvas.create_text(left, h - 4, text="0", anchor="w",
                           fill=MUTED, font=("DejaVu Sans", 7))
        total_km = ride.traveled_m / 1000.0
        canvas.create_text(w - right, h - 4, text=f"{total_km:.2f} km", anchor="e",
                           fill=MUTED, font=("DejaVu Sans", 7))
        grade = float(getattr(self, "_fr_last_grade_pct", 0.0))
        canvas.create_text(left + 2, top + 1,
                           text=f"{prof[-1][1]:.0f} m  {grade:+.1f}%",
                           anchor="nw", fill=FG, font=("DejaVu Sans", 7, "bold"))

    # --------------------------------------------------------------- workout
    def _build_workout_tab(self) -> None:
        tab = ttk.Frame(self.notebook)
        self.notebook.add(tab, text="Workout")
        tab.columnconfigure(0, weight=1)
        tab.rowconfigure(1, weight=1)

        top = tk.Frame(tab, bg=BG)
        top.grid(row=0, column=0, sticky="ew", padx=12, pady=(12, 6))
        top.columnconfigure(1, weight=1)
        tk.Label(top, text="Name", bg=BG, fg=MUTED).grid(row=0, column=0,
                                                         sticky="w")
        ttk.Entry(top, textvariable=self.workout_name_var).grid(
            row=0, column=1, sticky="ew", padx=(8, 18)
        )
        tk.Label(top, text="Description", bg=BG, fg=MUTED).grid(row=0, column=2,
                                                                sticky="w")
        ttk.Entry(top, textvariable=self.workout_desc_var, width=42).grid(
            row=0, column=3, sticky="ew", padx=(8, 0)
        )
        top.columnconfigure(3, weight=1)

        body = tk.Frame(tab, bg=BG)
        body.grid(row=1, column=0, sticky="nsew", padx=12)
        body.columnconfigure(0, weight=1)
        body.rowconfigure(0, weight=1)

        tree_frame = tk.Frame(body, bg=PANEL, highlightbackground=BORDER,
                              highlightthickness=1)
        tree_frame.grid(row=0, column=0, sticky="nsew")
        tree_frame.columnconfigure(0, weight=1)
        tree_frame.rowconfigure(0, weight=1)
        columns = ("index", "duration", "watts", "label")
        self.workout_tree = ttk.Treeview(
            tree_frame, columns=columns, show="headings", height=14,
            selectmode="browse",
        )
        headings = {
            "index": "#",
            "duration": "Duration",
            "watts": "Target W",
            "label": "Label",
        }
        widths = {"index": 40, "duration": 90, "watts": 80, "label": 360}
        for col in columns:
            self.workout_tree.heading(col, text=headings[col])
            self.workout_tree.column(
                col, width=widths[col], anchor="w" if col == "label" else "center"
            )
        self.workout_tree.grid(row=0, column=0, sticky="nsew")
        scroll = ttk.Scrollbar(tree_frame, orient="vertical",
                               command=self.workout_tree.yview)
        scroll.grid(row=0, column=1, sticky="ns")
        self.workout_tree.configure(yscrollcommand=scroll.set)
        self.workout_tree.bind("<<TreeviewSelect>>", self._on_step_select)

        edit = tk.Frame(body, bg=BG)
        edit.grid(row=0, column=1, sticky="ns", padx=(10, 0))
        sec = self._section(edit, "Edit step")
        tk.Label(sec, text="Duration (mm:ss)", bg=PANEL, fg=MUTED).pack(
            anchor="w"
        )
        ttk.Entry(sec, textvariable=self.step_duration_var).pack(
            fill="x", pady=(2, 6)
        )
        tk.Label(sec, text="Target watts", bg=PANEL, fg=MUTED).pack(anchor="w")
        ttk.Spinbox(
            sec, from_=25, to=800, increment=5,
            textvariable=self.step_watts_var,
        ).pack(fill="x", pady=(2, 6))
        tk.Label(sec, text="Label", bg=PANEL, fg=MUTED).pack(anchor="w")
        ttk.Entry(sec, textvariable=self.step_label_var).pack(
            fill="x", pady=(2, 8)
        )
        ttk.Button(sec, text="Add step", command=self._add_step).pack(
            fill="x", pady=2
        )
        ttk.Button(sec, text="Update selected",
                   command=self._update_step).pack(fill="x", pady=2)
        row = tk.Frame(sec, bg=PANEL)
        row.pack(fill="x", pady=2)
        ttk.Button(row, text="Delete", command=self._delete_step).pack(
            side="left", expand=True, fill="x"
        )
        ttk.Button(row, text="Up", command=lambda: self._move_step(-1)).pack(
            side="left", expand=True, fill="x", padx=(4, 0)
        )
        ttk.Button(row, text="Down", command=lambda: self._move_step(1)).pack(
            side="left", expand=True, fill="x", padx=(4, 0)
        )

        bottom = tk.Frame(tab, bg=BG)
        bottom.grid(row=2, column=0, sticky="ew", padx=12, pady=10)
        bottom.columnconfigure(1, weight=1)

        left = tk.Frame(bottom, bg=BG)
        left.grid(row=0, column=0, sticky="w")
        tk.Label(left, text="Template", bg=BG, fg=MUTED).pack(side="left")
        ttk.Combobox(
            left, textvariable=self.template_var,
            values=[w.name for w in builtin_workouts()],
            state="readonly", width=30,
        ).pack(side="left", padx=(6, 4))
        ttk.Button(left, text="Load", command=self._load_template).pack(side="left")
        ttk.Button(left, text="Load file...", command=self._load_workout_file).pack(
            side="left", padx=(8, 0)
        )
        ttk.Button(left, text="Save file...", command=self._save_workout_file).pack(
            side="left", padx=(4, 0)
        )

        right = tk.Frame(bottom, bg=BG)
        right.grid(row=0, column=1, sticky="e")
        ttk.Checkbutton(
            right, text="Auto-record", variable=self.auto_record_var,
        ).pack(side="left", padx=(0, 10))
        self.workout_start_button = ttk.Button(
            right, text="Start workout", style="Accent.TButton",
            command=self._start_workout,
        )
        self.workout_start_button.pack(side="left")
        self.workout_pause_button = ttk.Button(
            right, text="Pause", command=self._pause_resume_workout,
        )
        self.workout_pause_button.pack(side="left", padx=4)
        ttk.Button(right, text="Stop", style="Danger.TButton",
                   command=self._stop_workout).pack(side="left", padx=4)

        progress = tk.Frame(tab, bg=BG)
        progress.grid(row=3, column=0, sticky="ew", padx=12, pady=(0, 12))
        progress.columnconfigure(0, weight=1)
        self.workout_progress = ttk.Progressbar(
            progress, orient="horizontal", mode="determinate"
        )
        self.workout_progress.grid(row=0, column=0, sticky="ew")
        tk.Label(
            progress, textvariable=self.workout_status_var, bg=BG, fg=MUTED,
            anchor="w",
        ).grid(row=1, column=0, sticky="ew", pady=(4, 0))

    # ------------------------------------------------------------------ user
    def _make_scrollable_frame(self, parent: tk.Misc) -> tuple[tk.Frame, tk.Frame]:
        """Scrollable form inside ``parent`` (always keeps buttons reachable)."""
        holder = tk.Frame(parent, bg=BG)
        holder.columnconfigure(0, weight=1)
        holder.rowconfigure(0, weight=1)
        canvas = tk.Canvas(holder, bg=BG, highlightthickness=0, bd=0)
        vscroll = ttk.Scrollbar(holder, orient="vertical", command=canvas.yview)
        hscroll = ttk.Scrollbar(holder, orient="horizontal", command=canvas.xview)
        canvas.configure(yscrollcommand=vscroll.set, xscrollcommand=hscroll.set)
        canvas.grid(row=0, column=0, sticky="nsew")
        vscroll.grid(row=0, column=1, sticky="ns")
        hscroll.grid(row=1, column=0, sticky="ew")
        form = tk.Frame(canvas, bg=BG)
        win = canvas.create_window((0, 0), window=form, anchor="nw")
        form.bind("<Configure>", lambda _e: canvas.configure(scrollregion=canvas.bbox("all")))
        canvas.bind(
            "<Configure>",
            lambda e: canvas.itemconfigure(
                win, width=max(e.width, form.winfo_reqwidth())
            ),
        )
        self._enable_mousewheel(canvas, form)
        return holder, form

    @staticmethod
    def _enable_mousewheel(canvas: tk.Canvas, form: tk.Frame) -> None:
        """Let the mouse wheel scroll the form, including over child widgets."""
        def _scroll(delta: int):
            canvas.yview_scroll(delta, "units")
            return "break"

        canvas.bind("<Button-4>", lambda _e: _scroll(-1))
        canvas.bind("<Button-5>", lambda _e: _scroll(1))
        canvas.bind("<MouseWheel>", lambda e: _scroll(-1 if e.delta > 0 else 1))

        def _add_tag(widget: tk.Misc) -> None:
            for child in widget.winfo_children():
                if not isinstance(child, (ttk.Spinbox, ttk.Combobox, ttk.Entry)):
                    tags = list(child.bindtags())
                    if canvas not in tags:
                        tags.insert(1, canvas)
                        child.bindtags(tuple(tags))
                _add_tag(child)

        form.bind("<Map>", lambda _e: _add_tag(form), add="+")

    def _build_user_tab(self) -> None:
        tab = ttk.Frame(self.notebook)
        self.notebook.add(tab, text="User data")
        tab.columnconfigure(0, weight=1)
        tab.rowconfigure(0, weight=1)
        tab.rowconfigure(1, weight=0)

        holder, form = self._make_scrollable_frame(tab)
        holder.grid(row=0, column=0, sticky="nsew")
        form.columnconfigure(0, weight=0)
        form.columnconfigure(1, weight=1)

        left = tk.Frame(form, bg=BG)
        left.grid(row=0, column=0, sticky="nw", padx=(12, 6), pady=12)
        right = tk.Frame(form, bg=BG)
        right.grid(row=0, column=1, sticky="nw", padx=(6, 12), pady=12)
        # Full-width panel for Resistance Calculation so long formulas fit.
        res_holder = tk.Frame(form, bg=BG)
        res_holder.grid(row=1, column=0, columnspan=2, sticky="ew",
                        padx=12, pady=(0, 12))
        fr_holder = tk.Frame(form, bg=BG)
        fr_holder.grid(row=2, column=0, columnspan=2, sticky="ew",
                       padx=12, pady=(0, 12))

        sec = self._section(left, "Identity")
        self._form_row(sec, 0, "Person slot (0 = guest, 1-4)", ttk.Spinbox(
            sec, from_=0, to=4, textvariable=self.person_var, width=8))
        self._form_row(sec, 1, "Age (0, 10-99)", ttk.Spinbox(
            sec, from_=0, to=99, textvariable=self.age_var, width=8))
        self._form_row(sec, 2, "Gender", ttk.Combobox(
            sec, textvariable=self.gender_var,
            values=["Male", "Female", "Unknown"], state="readonly", width=10))
        self._form_row(sec, 3, "Height (cm)", ttk.Spinbox(
            sec, from_=100, to=220, textvariable=self.height_var, width=8))
        self._form_row(sec, 4, "Weight (kg)", ttk.Spinbox(
            sec, from_=10, to=250, textvariable=self.weight_var, width=8))
        self._form_row(sec, 5, "Body fat (%)", ttk.Spinbox(
            sec, from_=0, to=110, textvariable=self.bodyfat_var, width=8))

        sec = self._section(left, "Coaching")
        self._form_row(sec, 0, "Performance level (0-3)", ttk.Spinbox(
            sec, from_=0, to=3, textvariable=self.perf_var, width=8))
        self._form_row(sec, 1, "Training frequency (3-7)", ttk.Spinbox(
            sec, from_=3, to=7, textvariable=self.freq_var, width=8))
        self._form_row(sec, 2, "Virtual rider power (W)", ttk.Spinbox(
            sec, from_=1, to=800, increment=5, textvariable=self.virtual_power_var, width=8))

        sec = self._section(right, "Limits")
        self._form_row(sec, 0, "Limit power (W, 0 = off)", ttk.Spinbox(
            sec, from_=0, to=800, increment=5,
            textvariable=self.limit_watts_var, width=8))
        self._form_row(sec, 1, "Limit pulse (bpm, 0 = off)", ttk.Spinbox(
            sec, from_=0, to=199, textvariable=self.limit_pulse_var, width=8))
        self._form_row(sec, 2, "Limit time (min, 0 = off)", ttk.Spinbox(
            sec, from_=0, to=99, textvariable=self.limit_time_var, width=8))
        self._form_row(sec, 3, "Limit distance (km, 0 = off)", ttk.Spinbox(
            sec, from_=0, to=99, textvariable=self.limit_dist_var, width=8))
        self._form_row(sec, 4, "Limit energy (kcal, 0 = off)", ttk.Spinbox(
            sec, from_=0, to=199, textvariable=self.limit_kcal_var, width=8))

        # Global resistance-calculation settings, shared with the GPX route tab.
        sec = self._section(res_holder, "Resistance Calculation")
        sec.columnconfigure(0, weight=1)
        sec.columnconfigure(1, weight=1)
        # Formula used for resistance power: m = mass (kg), v = speed (km/h
        # from selected gear + cadence), p = current slope/grade (%).
        tk.Label(
            sec, text="Formula (m in kg, v in m/s, p in %)", bg=PANEL, fg=MUTED, anchor="w",
        ).grid(row=0, column=0, sticky="w", pady=(0, 2))
        formula_row = tk.Frame(sec, bg=PANEL)
        formula_row.grid(row=1, column=0, columnspan=2, sticky="ew", pady=(0, 2))
        formula_row.columnconfigure(0, weight=1)
        self.resistance_formula_entry = ttk.Entry(
            formula_row, textvariable=self.resistance_formula_var, width=160
        )
        self.resistance_formula_entry.grid(row=0, column=0, sticky="ew")
        self.resistance_formula_entry.bind(
            "<Return>", lambda _e: self._on_resistance_refresh()
        )
        ttk.Button(
            formula_row, text="Refresh", width=9,
            command=self._on_resistance_refresh,
        ).grid(row=0, column=1, padx=(6, 0))
        tk.Label(
            sec, textvariable=self.resistance_status_var, bg=PANEL, fg=MUTED,
            anchor="w", justify="left", wraplength=1200, font=("DejaVu Sans", 8),
        ).grid(row=2, column=0, columnspan=2, sticky="ew")
        tk.Label(
            sec, textvariable=self.resistance_calc_var,
            bg=PANEL, fg=GREEN, justify="left", anchor="w",
            font=("DejaVu Sans", 9, "bold"),
        ).grid(row=3, column=0, columnspan=2, sticky="w", pady=(4, 4))

        cad_spin = ttk.Spinbox(
            sec, from_=0, to=180, increment=5, width=8,
            textvariable=self.virtual_cadence_var,
            command=self._on_virtual_cadence_changed,
        )
        self._form_row(sec, 4, "Fixed cadence for virtual rider (rpm)", cad_spin)
        cad_spin.bind("<Return>", lambda _e: self._on_virtual_cadence_changed())
        cad_spin.bind("<FocusOut>", lambda _e: self._on_virtual_cadence_changed())

        grade_spin = ttk.Spinbox(
            sec, from_=int(MIN_GRADE_WINDOW_M), to=int(MAX_GRADE_WINDOW_M),
            increment=50, width=8,
            textvariable=self.grade_window_var,
            command=self._on_grade_window_changed,
        )
        self._form_row(sec, 6, "Grade averaging interval (m, Gaussian weighted)", grade_spin)
        grade_spin.bind("<Return>", lambda _e: self._on_grade_window_changed())
        grade_spin.bind("<FocusOut>", lambda _e: self._on_grade_window_changed())

        # Ten gears: unfolding (rollout) in metres + radio for starting gear.
        gear_frame = tk.Frame(sec, bg=PANEL)
        gear_frame.grid(row=5, column=0, columnspan=2, sticky="ew", pady=(4, 0))
        for col in (2, 5):
            gear_frame.columnconfigure(col, weight=1)
        tk.Label(
            gear_frame, text="Gear unfolding (m / rev)   -   select starting gear",
            bg=PANEL, fg=FG, font=("DejaVu Sans", 9, "bold"), anchor="w",
        ).grid(row=0, column=0, columnspan=6, sticky="w", pady=(0, 4))
        for i in range(GEAR_COUNT):
            col = 0 if i < 5 else 3
            row = 1 + (i % 5)
            tk.Label(
                gear_frame, text=f"Gear {i + 1}", bg=PANEL, fg=MUTED, anchor="w",
            ).grid(row=row, column=col, sticky="w", padx=(0, 4), pady=1)
            spin = ttk.Spinbox(
                gear_frame, from_=0.1, to=30.0, increment=0.05, width=6,
                textvariable=self.gear_rollout_vars[i],
                command=self._on_gear_changed,
            )
            spin.grid(row=row, column=col + 1, sticky="w", pady=1)
            spin.bind("<Return>", lambda _e: self._on_gear_changed())
            spin.bind("<FocusOut>", lambda _e: self._on_gear_changed())
            tk.Radiobutton(
                gear_frame, text="start", variable=self.gear_start_var, value=i + 1,
                command=self._on_start_gear_changed,
                bg=PANEL, fg=FG, activebackground=PANEL, activeforeground=FG,
                selectcolor=BG, anchor="w",
            ).grid(row=row, column=col + 2, sticky="w", padx=(8, 0), pady=1)

        current_row = tk.Frame(gear_frame, bg=PANEL)
        current_row.grid(row=6, column=0, columnspan=6, sticky="ew", pady=(6, 2))
        ttk.Button(
            current_row, text="Gear -", width=8, padding=GEAR_BUTTON_PADDING,
            command=lambda: self._shift_gear(-1),
        ).pack(side="left")
        tk.Label(
            current_row, textvariable=self.gear_live_var,
            bg=PANEL, fg=GREEN, anchor="w", justify="left",
            font=("DejaVu Sans", 9, "bold"),
        ).pack(side="left", fill="x", expand=True, padx=8)
        ttk.Button(
            current_row, text="Gear +", width=8, padding=GEAR_BUTTON_PADDING,
            command=lambda: self._shift_gear(1),
        ).pack(side="left")

        tk.Label(
            sec,
            text=(
                "Current speed is shown in km/h: v = gear unfolding (m) * "
                "cadence (rpm) * 0.06 km/h. For the formula it is converted "
                "internally to m/s (v / 3.6). The formula uses m = Weight (kg), "
                "v (m/s) and p = current slope (%). Result is clamped to "
                "25..800 W and rounded to 5 W. The virtual rider uses the "
                "fixed cadence; shifting gears changes its speed and "
                "resistance power. Grade is Gaussian-averaged over the configured "
                "interval and speed is low-passed (-20 dB in 3 s) to smooth "
                "ascent and gear-shift power. Shortcuts: + = Gear +, "
                "- = Gear - (main keyboard or numpad). Global for all person "
                "slots; 'Save locally' "
                "keeps all values."
            ),
            bg=PANEL, fg=MUTED, wraplength=1200, justify="left",
            font=("DejaVu Sans", 8),
        ).grid(row=7, column=0, columnspan=2, sticky="w", pady=(6, 0))

        # Free-roam configuration panel (highways + shared route color).
        sec = self._section(fr_holder, "free-roam")
        sec.columnconfigure(0, weight=1)
        tk.Label(
            sec, text="Allowed OSM highways (Free-Roam map & crossing choices)",
            bg=PANEL, fg=MUTED, anchor="w",
        ).grid(row=0, column=0, columnspan=3, sticky="w", pady=(0, 4))
        for idx, hw in enumerate(HIGHWAY_TYPES):
            col = idx % 4
            row = 1 + idx // 4
            tk.Checkbutton(
                sec, text=hw, variable=self.free_roam_highway_vars[hw],
                command=self._on_free_roam_highways_changed,
                bg=PANEL, fg=FG, selectcolor=BG, activebackground=PANEL,
                activeforeground=FG, anchor="w",
            ).grid(row=row, column=col, sticky="w", padx=(0, 12), pady=2)
        color_row = tk.Frame(sec, bg=PANEL)
        color_row.grid(row=4, column=0, columnspan=3, sticky="w", pady=(8, 0))
        self.user_route_color_button = tk.Button(
            color_row, text="  ", bg=self.route_color_var.get(),
            activebackground=self.route_color_var.get(),
            relief="groove", bd=1, width=3, command=self._on_choose_route_color,
        )
        self.user_route_color_button.pack(side="left", padx=(0, 8))
        tk.Label(
            color_row, textvariable=self.route_color_var, bg=PANEL, fg=FG,
            font=("DejaVu Sans", 9, "bold"),
        ).pack(side="left", padx=(0, 12))
        ttk.Button(color_row, text="Choose Free-Roam way color",
                   command=self._on_choose_route_color).pack(side="left")
        gpx_color_row = tk.Frame(sec, bg=PANEL)
        gpx_color_row.grid(row=5, column=0, columnspan=3, sticky="w", pady=(6, 0))
        self.user_gpx_route_color_button = tk.Button(
            gpx_color_row, text="  ", bg=self.gpx_route_color_var.get(),
            activebackground=self.gpx_route_color_var.get(),
            relief="groove", bd=1, width=3, command=self._on_choose_gpx_route_color,
        )
        self.user_gpx_route_color_button.pack(side="left", padx=(0, 8))
        tk.Label(
            gpx_color_row, textvariable=self.gpx_route_color_var, bg=PANEL, fg=FG,
            font=("DejaVu Sans", 9, "bold"),
        ).pack(side="left", padx=(0, 12))
        ttk.Button(gpx_color_row, text="Choose GPX route color",
                   command=self._on_choose_gpx_route_color).pack(side="left")
        tk.Label(
            sec,
            text="The Free-Roam way color highlights allowed OSM ways on the Free-Roam "
                 "map. The GPX route color draws the loaded GPX route line in the GPX "
                 "route tab and (darker, as a reference) in the Free-Roam map. "
                 "Saved with 'Save locally'.",
            bg=PANEL, fg=MUTED, wraplength=1200, justify="left",
            font=("DejaVu Sans", 8),
        ).grid(row=6, column=0, columnspan=3, sticky="w", pady=(6, 0))

        note = tk.Frame(right, bg=BG)
        note.pack(fill="x", pady=(0, 10))
        tk.Label(
            note,
            text=(
                "Person 0 is the guest profile. Persons 1-4 are stored in the "
                "cockpit. The cockpit may only accept these values while it is "
                "not in a menu."
            ),
            bg=BG, fg=MUTED, wraplength=760, justify="left",
            font=("DejaVu Sans", 8),
        ).pack(fill="x")

        buttons = tk.Frame(tab, bg=BG)
        buttons.grid(row=1, column=0, sticky="ew", padx=12, pady=(6, 8))
        ttk.Button(
            buttons, text="Send user data to cockpit", style="Accent.TButton",
            command=self._send_user_data,
        ).pack(side="left")
        ttk.Button(
            buttons, text="Save locally", command=self._save_user_data_local,
        ).pack(side="left", padx=8)
        ttk.Button(
            buttons, text="Read current person/program",
            command=self._read_person_program,
        ).pack(side="left", padx=8)
        self.user_status = tk.Label(
            buttons, text="", bg=BG, fg=MUTED,
        )
        self.user_status.pack(side="left", padx=10)

    def _form_row(self, parent: tk.Misc, row: int, label: str,
                  widget: tk.Widget) -> None:
        tk.Label(
            parent, text=label, bg=PANEL, fg=MUTED, anchor="w",
        ).grid(row=row, column=0, sticky="w", pady=3)
        widget.grid(row=row, column=1, sticky="e", pady=3)
        parent.columnconfigure(0, weight=1)

    # --------------------------------------------------------------- cockpit
    def _build_cockpit_tab(self) -> None:
        tab = ttk.Frame(self.notebook)
        self.notebook.add(tab, text="Cockpit")
        tab.columnconfigure(0, weight=1)
        tab.rowconfigure(1, weight=1)

        sec = tk.Frame(tab, bg=BG)
        sec.grid(row=0, column=0, sticky="ew", padx=12, pady=(12, 6))
        sec.columnconfigure(0, weight=1)

        buttons = tk.Frame(sec, bg=BG)
        buttons.grid(row=0, column=0, sticky="w")
        for text, command in [
            ("Read version", self._read_version),
            ("Read program/person", self._read_person_program),
            ("Read language/clock/date", self._read_clock),
            ("Sync clock + date to PC", self._sync_clock),
        ]:
            ttk.Button(buttons, text=text, command=command).pack(
                side="left", padx=(0, 6), pady=2
            )

        buttons = tk.Frame(sec, bg=BG)
        buttons.grid(row=1, column=0, sticky="w", pady=(4, 0))
        tk.Label(buttons, text="Language", bg=BG, fg=MUTED).pack(side="left")
        ttk.Combobox(
            buttons, textvariable=self.language_var,
            values=["German", "English", "French", "Italian"],
            state="readonly", width=10,
        ).pack(side="left", padx=(6, 4))
        ttk.Button(buttons, text="Set language",
                   command=self._set_language).pack(side="left")
        ttk.Button(buttons, text="Read temperature",
                   command=self._read_temperature).pack(side="left", padx=(10, 0))

        buttons = tk.Frame(sec, bg=BG)
        buttons.grid(row=2, column=0, sticky="w", pady=(4, 0))
        tk.Label(buttons, text="Person data block", bg=BG, fg=MUTED).pack(
            side="left"
        )
        ttk.Spinbox(
            buttons, from_=0, to=30, textvariable=self.person_block_var, width=5,
        ).pack(side="left", padx=(6, 4))
        ttk.Button(buttons, text="Read raw block",
                   command=self._read_person_data).pack(side="left")
        ttk.Button(buttons, text="Wake up", command=self._wakeup).pack(
            side="left", padx=(10, 0)
        )
        ttk.Button(buttons, text="Sleep (experimental)",
                   command=self._sleep).pack(side="left", padx=(4, 0))
        ttk.Button(buttons, text="Reset cockpit", style="Danger.TButton",
                   command=self._reset_cockpit).pack(side="left", padx=(10, 0))

        info_frame = tk.Frame(tab, bg=PANEL, highlightbackground=BORDER,
                              highlightthickness=1)
        info_frame.grid(row=1, column=0, sticky="nsew", padx=12, pady=(6, 12))
        info_frame.columnconfigure(0, weight=1)
        info_frame.rowconfigure(0, weight=1)
        self.cockpit_text = tk.Text(
            info_frame, bg=PANEL, fg=FG, insertbackground=FG,
            relief="flat", bd=0, wrap="word",
            font=("DejaVu Sans Mono", 9),
        )
        self.cockpit_text.grid(row=0, column=0, sticky="nsew", padx=10, pady=10)
        scroll = ttk.Scrollbar(info_frame, orient="vertical",
                               command=self.cockpit_text.yview)
        scroll.grid(row=0, column=1, sticky="ns")
        self.cockpit_text.configure(yscrollcommand=scroll.set, state="disabled")

    # ------------------------------------------------------------- recording
    def _build_recording_tab(self) -> None:
        tab = ttk.Frame(self.notebook)
        self.notebook.add(tab, text="Recording & log")
        tab.columnconfigure(0, weight=1)
        tab.rowconfigure(2, weight=1)

        outer = tk.Frame(
            tab,
            bg=PANEL,
            highlightbackground=BORDER,
            highlightthickness=1,
            bd=0,
        )
        outer.grid(row=0, column=0, sticky="ew", padx=12, pady=(12, 0))
        sec = tk.Frame(outer, bg=PANEL)
        sec.pack(fill="both", expand=True, padx=12, pady=10)
        tk.Label(
            sec,
            text="Session recording",
            bg=PANEL,
            fg=FG,
            font=("DejaVu Sans", 10, "bold"),
            anchor="w",
        ).pack(fill="x", pady=(0, 8))

        row = tk.Frame(sec, bg=PANEL)
        row.pack(fill="x")
        tk.Label(row, text="Folder", bg=PANEL, fg=MUTED).pack(side="left")
        ttk.Entry(row, textvariable=self.record_folder_var).pack(
            side="left", fill="x", expand=True, padx=(8, 6)
        )
        ttk.Button(row, text="Browse...", command=self._choose_record_folder).pack(
            side="left"
        )
        ttk.Button(row, text="Open folder",
                   command=self._open_record_folder).pack(side="left", padx=(6, 0))

        row = tk.Frame(sec, bg=PANEL)
        row.pack(fill="x", pady=(6, 0))
        tk.Label(row, text="File base name", bg=PANEL, fg=MUTED).pack(side="left")
        ttk.Entry(row, textvariable=self.record_base_var, width=28).pack(
            side="left", padx=(8, 18)
        )
        tk.Label(row, text="Notes", bg=PANEL, fg=MUTED).pack(side="left")
        ttk.Entry(row, textvariable=self.record_notes_var).pack(
            side="left", fill="x", expand=True, padx=(8, 0)
        )

        row = tk.Frame(sec, bg=PANEL)
        row.pack(fill="x", pady=(8, 0))
        self.record_button = ttk.Button(
            row, text="Start recording", style="Accent.TButton",
            command=self._toggle_recording,
        )
        self.record_button.pack(side="left")
        ttk.Checkbutton(
            row, text="Auto-record when pedalling / workout starts",
            variable=self.auto_record_var, style="Panel.TCheckbutton",
        ).pack(side="left", padx=(12, 0))
        tk.Label(
            row, textvariable=self.record_file_var, bg=PANEL, fg=MUTED,
            font=("DejaVu Sans", 8),
        ).pack(side="right")

        stats = tk.Frame(tab, bg=BG)
        stats.grid(row=1, column=0, sticky="ew", padx=12, pady=(6, 6))
        tk.Label(
            stats, textvariable=self.record_stats_var, bg=BG, fg=MUTED,
            anchor="w", font=("DejaVu Sans", 9),
        ).pack(fill="x")

        log_frame = tk.Frame(tab, bg=PANEL, highlightbackground=BORDER,
                             highlightthickness=1)
        log_frame.grid(row=2, column=0, sticky="nsew", padx=12, pady=(0, 12))
        log_frame.columnconfigure(0, weight=1)
        log_frame.rowconfigure(1, weight=1)
        toolbar = tk.Frame(log_frame, bg=PANEL)
        toolbar.grid(row=0, column=0, sticky="ew", padx=10, pady=(8, 0))
        tk.Label(toolbar, text="Event log", bg=PANEL, fg=FG,
                 font=("DejaVu Sans", 10, "bold")).pack(side="left")
        ttk.Checkbutton(
            toolbar, text="Show raw frames", variable=self.raw_log_var,
            style="Panel.TCheckbutton",
        ).pack(side="right")

        self.log_text = tk.Text(
            log_frame, bg=PANEL, fg=FG, insertbackground=FG,
            relief="flat", bd=0, wrap="none",
            font=("DejaVu Sans Mono", 8),
        )
        self.log_text.grid(row=1, column=0, sticky="nsew", padx=10, pady=(4, 10))
        scroll = ttk.Scrollbar(log_frame, orient="vertical",
                               command=self.log_text.yview)
        scroll.grid(row=1, column=1, sticky="ns")
        self.log_text.configure(yscrollcommand=scroll.set, state="disabled")
        self.log_text.tag_configure("error", foreground=RED)
        self.log_text.tag_configure("ok", foreground=GREEN)
        self.log_text.tag_configure("raw", foreground=MUTED)
        self.log_text.tag_configure("info", foreground=FG)

    # ------------------------------------------------------------- connection
    def _refresh_ports(self) -> None:
        devices: list[str] = []
        try:
            from serial.tools import list_ports  # type: ignore

            devices = [p.device for p in list_ports.comports()]
        except ImportError:
            self._log(
                "pyserial is not installed. SIMULATION works, but real serial "
                "ports need pyserial: python3 -m pip install pyserial",
                "error",
            )
            devices = []
        except Exception as exc:
            self._log(f"Could not list serial ports: {exc}", "error")
            devices = []

        values = ["SIMULATION", "VIRTUAL RIDER"] + devices
        self.port_combo["values"] = values
        if self.port_var.get().strip() not in values:
            self.port_var.set(values[0])
        if devices:
            self._log(f"Serial ports: {', '.join(devices)}")
        else:
            self._log("No serial ports found. SIMULATION is available for testing.")

    def _toggle_connection(self) -> None:
        if self.worker is not None:
            self._set_status("Disconnecting...", YELLOW)
            self.connect_button.config(state="disabled")
            self.worker.stop()
            return

        port = self.port_var.get().strip()
        simulation = port.upper().startswith("SIM")
        virtual = port.upper().startswith("VIRT")
        if not simulation and not virtual and not port:
            messagebox.showwarning("No port", "Select a serial port first.")
            return

        self.virtual_mode = virtual
        if virtual:
            self.worker = VirtualRiderWorker(self.events)
        else:
            self.worker = ErgometerWorker(
                self.events,
                port=None if simulation else port,
                simulation=simulation,
            )
        self.worker.start()
        self.connect_button.config(text="Disconnect", state="disabled")
        self._set_status("Connecting...", YELLOW)
        self.info_var.set("")
        if virtual:
            self.bottom_var.set("Virtual rider connected - use START on the GPX tab")
        else:
            self.bottom_var.set(
                "Simulation mode" if simulation else f"Opening {port}..."
            )
        self._log(f"Connecting to {'virtual rider' if virtual else ('simulation' if simulation else port)}...")

    def _set_status(self, text: str, color: str) -> None:
        self.status_var.set(text)
        self.status_dot.config(fg=color)

    def _on_connected(self, payload: dict) -> None:
        self.connected = True
        self.connect_button.config(text="Disconnect", state="normal")
        self._set_status("Connected", GREEN)
        address = payload.get("address", 0)
        simulation = payload.get("simulation", False)
        virtual = bool(payload.get("virtual", False))
        source = payload.get("source", "serial")
        port = payload.get("port") or ""
        detail = f"Address 0x{int(address):02X} - {source}"
        if port:
            detail += f" {port}"
        if simulation:
            detail += " (simulation)"
        self.info_var.set(detail)
        if virtual:
            self.bottom_var.set(
                "Virtual rider connected - START rides the GPX track at your saved power"
            )
        else:
            self.bottom_var.set(
                "Simulation connected - data is generated, no hardware attached"
                if simulation
                else f"Connected to {port} at address 0x{int(address):02X}"
            )
        self._log(f"Connected: {detail}", "ok")

    def _on_disconnected(self) -> None:
        was_connected = self.connected
        self.connected = False
        self.worker = None
        self.virtual_mode = False
        self.in_control = False
        self.connect_button.config(text="Connect", state="normal")
        self._set_status("Disconnected", MUTED)
        self.info_var.set("")
        self.bottom_var.set("Not connected")
        self.control_label.config(text="not in control", fg=MUTED)
        if self.recorder is not None:
            self._stop_recording()
        if self.workout_running:
            # Do not keep a phantom workout running against a dead link.
            self.workout_running = False
            self.workout_paused = False
            self.workout_pause_button.config(text="Pause")
            self.workout_progress["value"] = 0
            self.workout_status_var.set("Stopped - disconnected")
            self._recorder_started_by_workout = False
        if self.gpx_running:
            self.gpx_running = False
            self.gpx_paused = False
            self.gpx_pause_button.config(text="Pause")
            self.gpx_status_var.set("Stopped - disconnected")
            self._recorder_started_by_workout = False
        self.virtual_ride_active = False
        if self.free_roam_running:
            self.free_roam_running = False
            self.free_roam_paused = False
            self._fr_dead_end_announced = False
            self._fr_auto_paused_dead_end = False
            self._fr_virtual_started = False
            self._fr_recorder_started = False
            self.fr_pause_button.config(text="Pause")
            self.free_roam_status_var.set("Free-Roam stopped - disconnected")
            self._update_free_roam_crossing_ui()
            if self.free_roam_ride is not None and self.free_roam_ride.samples:
                self._save_free_roam_gpx()
        if hasattr(self, "virtual_ride_status_var"):
            self.virtual_ride_status_var.set("Not running")
        if was_connected:
            self._log("Disconnected.", "error")

    # ------------------------------------------------------------------ events
    def _poll_events(self) -> None:
        for _ in range(200):
            try:
                kind, payload = self.events.get_nowait()
            except queue.Empty:
                break
            try:
                self._handle_event(kind, payload)
            except Exception:
                log.exception("Error while handling event %s", kind)
        self.after(50, self._poll_events)

    def _active_session_name(self) -> str:
        if self.virtual_ride_active and self.gpx_route is not None:
            return f"Virtual: {self.gpx_route.name}"
        if self.gpx_running and self.gpx_route is not None:
            return f"GPX: {self.gpx_route.name}"
        if self.workout_running and self.workout is not None:
            return self.workout.name
        if self.free_roam_running:
            return "Free-Roam"
        return ""

    def _handle_event(self, kind: str, payload: Any) -> None:
        if kind == "connected":
            self._on_connected(payload or {})
        elif kind == "disconnected":
            self._on_disconnected()
        elif kind == "data":
            self._handle_data(payload)
        elif kind == "error":
            self._log(f"Error: {payload}", "error")
            self._set_status("Error", RED)
            if not self.connected:
                messagebox.showerror("Ergometer error", str(payload))
        elif kind == "link_lost":
            self._log(f"Link lost: {payload}", "error")
            messagebox.showwarning("Link lost", str(payload))
        elif kind == "version":
            self._show_version(payload)
        elif kind == "program":
            if payload is not None:
                program = int(payload)
                self.tile_program.set(f"{program:02d}")
                name = (
                    PROGRAM_NAMES[program]
                    if 0 <= program < len(PROGRAM_NAMES)
                    else str(program)
                )
                self._cockpit_line(f"Program: {program:02d} {name}")
        elif kind == "person":
            if payload is not None:
                self.tile_person.set(str(payload))
                self.person_var.set(int(payload))
                self._cockpit_line(f"Person: {int(payload)}")
        elif kind == "language":
            if payload is not None:
                names = ["German", "English", "French", "Italian"]
                name = names[payload] if 0 <= payload < len(names) else str(payload)
                self.language_var.set(name)
                self._cockpit_line(f"Language: {name}")
        elif kind == "timer":
            if payload is not None:
                h, m, s = payload
                self._cockpit_line(f"Cockpit clock: {h:02d}:{m:02d}:{s:02d}")
        elif kind == "date":
            if payload is not None:
                y, m, d = payload
                self._cockpit_line(f"Cockpit date: {y:04d}-{m:02d}-{d:02d}")
        elif kind == "temperature":
            if payload is not None:
                self._cockpit_line(f"Cockpit temperature: {payload:.1f} degC")
            else:
                self._cockpit_line("Temperature is not supported by this cockpit.")
        elif kind == "person_data":
            block, data = payload
            if data is None:
                self._cockpit_line(f"Person data block {block}: no answer")
            else:
                hexed = " ".join(f"{b:02X}" for b in data)
                self._cockpit_line(f"Person data block {block}: {hexed}")
        elif kind == "clock_synced":
            self._cockpit_line(f"Clock synced to PC: {payload}")
            self._log("Cockpit clock and date synced to PC.", "ok")
        elif kind == "person_sent":
            self._log("User data sent to cockpit.", "ok")
            self.user_status.config(text="User data sent.")
        elif kind == "control":
            self.in_control = bool(payload)
            self.control_label.config(
                text="IN CONTROL (program 0)" if self.in_control else "not in control",
                fg=GREEN if self.in_control else MUTED,
            )
        elif kind == "command_ok":
            if payload not in ("set_watt",):
                self._log(f"Command OK: {payload}")
        elif kind == "command_error":
            name, message = payload
            if name == "take_control":
                self.in_control = False
                self.control_label.config(text="not in control", fg=MUTED)
                if self.workout_running:
                    self.workout_running = False
                    self.workout_paused = False
                    self.workout_status_var.set("Could not start workout")
                    self.workout_pause_button.config(text="Pause")
                if self.gpx_running:
                    self.gpx_running = False
                    self.gpx_paused = False
                    self.gpx_status_var.set("Could not start GPX route")
                    self.gpx_pause_button.config(text="Pause")
            self._log(f"Command {name} failed: {message}", "error")
        elif kind == "ping":
            self._log(f"Ping: {'OK' if payload else 'no answer'}", "ok" if payload else "error")
        elif kind == "cockpit_program_started":
            self._log(f"Cockpit program {int(payload):02d} started.", "ok")
        elif kind == "cockpit_program_stopped":
            self._log("Cockpit program stopped.", "ok")
        else:
            log.debug("Unhandled event %s: %r", kind, payload)

    def _handle_data(self, data: RunData) -> None:
        self.last_data = data
        self.last_data_time = time.monotonic()
        # Update route position and (in virtual mode) the live calculated
        # resistance before refreshing the tiles/readouts and recorder.
        if self.gpx_running and not self.gpx_paused:
            self._update_gpx_from_data(data)
        if self.free_roam_running and not self.free_roam_paused:
            self._update_free_roam_from_data(data)
        self._update_tiles(data)
        self._refresh_gpx_live_values()
        if (self.free_roam_ride is not None and self._free_roam_tab_selected()
                and not (self.free_roam_running and not self.free_roam_paused)):
            # Running rides already refreshed the readouts in _update_free_roam_from_data.
            self._refresh_free_roam_live_values()
        # Chart timestamps are wall-clock values so the x-axis labels are
        # meaningful (monotonic values are relative to boot, not to 1970).
        self.chart_data.append(
            (time.time(), data.power_w, data.cadence_rpm, data.heart_rate)
        )
        self.bottom_var.set(
            f"Last frame {datetime.now().strftime('%H:%M:%S')} - "
            f"program {data.program:02d}, person {data.person}, "
            f"gear {data.gear}"
        )
        if self.raw_log_var.get():
            self._log(f"RX {data.raw_hex}", "raw")

        if self.recorder is not None:
            try:
                self.recorder.write(data, self.target_watts)
            except Exception as exc:
                self._log(f"Recording error: {exc}", "error")
                self._stop_recording()
            else:
                self._update_record_stats()
        elif self.auto_record_var.get() and (
            data.pedaling or self.workout_running or self.gpx_running or self.free_roam_running
        ):
            self._start_recording(auto=True, workout_name=self._active_session_name())

    def _update_tiles(self, data: RunData) -> None:
        self.tile_power.set(f"{data.power_w:.0f}")
        self.tile_hr.set(f"{data.heart_rate}" if data.heart_rate else "--")
        self.tile_cadence.set(f"{data.cadence_rpm:.0f}")
        self.tile_speed.set(f"{data.speed_kmh:.1f}")
        self.tile_distance.set(f"{data.distance_km:.1f}")
        self.tile_time.set(format_seconds(data.time_s))
        self.tile_energy.set(f"{data.energy_kj:.1f}")
        self.tile_gear.set(str(data.gear) if data.gear else "--")
        self.tile_program.set(f"{data.program:02d}")
        self.tile_person.set(str(data.person))
        self.tile_target.set(str(self.target_watts))
        if data.pedaling:
            self.tile_state.set("PEDALING")
            self.tile_state.set_color(GREEN)
        else:
            self.tile_state.set("STANDSTILL")
            self.tile_state.set_color(MUTED)

    def _update_target_tile(self) -> None:
        try:
            self.target_watts = int(self.target_var.get())
        except Exception:
            return
        self.tile_target.set(str(self.target_watts))

    # -------------------------------------------------------------- dashboard
    def _require_connected(self) -> bool:
        if not self.connected or self.worker is None:
            messagebox.showwarning(
                "Not connected", "Connect to the ergometer first."
            )
            return False
        return True

    def _submit(self, name: str, *args: Any) -> bool:
        if self.worker is None or not self.connected:
            self._log(f"Cannot send {name}: not connected.", "error")
            return False
        self.worker.submit(name, *args)
        return True

    def _virtual_submit(self, name: str, *args: Any) -> bool:
        """Send a virtual-rider command (no-op unless virtual mode is active)."""
        if not self.virtual_mode or self.worker is None:
            return False
        self.worker.submit(name, *args)
        return True

    def _get_int(self, var: tk.Variable, default: int) -> int:
        try:
            return int(var.get())
        except Exception:
            return default

    def _apply_watts(self) -> None:
        if not self._require_connected():
            return
        watts = max(25, min(800, self._get_int(self.target_var, 100)))
        self.target_var.set(watts)
        self.target_watts = watts
        self.tile_target.set(str(watts))
        if self.in_control:
            self._submit("set_watt", watts)
        else:
            self._submit("take_control", watts)
            self.in_control = True
            self.control_label.config(
                text="IN CONTROL (program 0)", fg=GREEN
            )
        self._log(f"Target power: {watts} W")

    def _adjust_watts(self, delta: int) -> None:
        watts = max(25, min(800, self._get_int(self.target_var, 100) + delta))
        self.target_var.set(watts)
        self.target_watts = watts
        self.tile_target.set(str(watts))
        self._apply_watts()

    def _take_control(self) -> None:
        if not self._require_connected():
            return
        watts = max(25, min(800, self._get_int(self.target_var, 100)))
        self.target_watts = watts
        self._submit("take_control", watts)
        self.in_control = True
        self.control_label.config(text="IN CONTROL (program 0)", fg=GREEN)
        self._log(f"Taking control at {watts} W (program 0).")

    def _release_control(self) -> None:
        if not self._require_connected():
            return
        self._submit("release_control")
        self.in_control = False
        self.control_label.config(text="not in control", fg=MUTED)
        if self.gpx_running:
            self.gpx_running = False
            self.gpx_paused = False
            self.gpx_pause_button.config(text="Pause")
            self.gpx_status_var.set("Stopped - control released")
            self._recorder_started_by_workout = False
        self._log("Released control; cockpit returned to program 0.")

    def _set_gear(self) -> None:
        if not self._require_connected():
            return
        gear = max(1, min(28, self._get_int(self.gear_var, 1)))
        self.gear_var.set(gear)
        self._submit("set_gear", gear)
        self._log(f"Gear set to {gear}.")

    def _selected_program(self) -> int:
        text = self.program_var.get().strip()
        try:
            return max(0, min(79, int(text.split()[0])))
        except Exception:
            return 0

    def _start_cockpit_program(self) -> None:
        if not self._require_connected():
            return
        program = self._selected_program()
        if program == 0:
            messagebox.showinfo(
                "Program 0",
                "Program 0 is free training. Use 'Take control' and a target "
                "power instead.",
            )
            return
        if not messagebox.askokcancel(
            "Start cockpit program",
            "For a safe start, stop pedalling before starting a cockpit "
            "program. The cockpit will reset its program variables.\n\n"
            f"Start program {program:02d}?",
        ):
            return
        self._submit("start_cockpit_program", program)
        self.in_control = False
        self.control_label.config(text="cockpit program", fg=YELLOW)
        self._log(f"Starting cockpit program {program:02d}.")

    def _stop_cockpit_program(self) -> None:
        if not self._require_connected():
            return
        self._submit("stop_cockpit_program")
        self._log("Stopping cockpit program.")

    def _set_pulse_limit(self) -> None:
        if not self._require_connected():
            return
        pulse = max(80, min(199, self._get_int(self.pulse_limit_var, 150)))
        self.pulse_limit_var.set(pulse)
        self._submit("set_pulse", pulse)
        self._log(f"Pulse limit: {pulse}.")

    def _set_speed_limit(self) -> None:
        if not self._require_connected():
            return
        speed = max(5, min(99, self._get_int(self.speed_limit_var, 30)))
        self.speed_limit_var.set(speed)
        self._submit("set_speed", speed)
        self._log(f"Speed target: {speed}.")

    def _emergency_stop(self) -> None:
        self.workout_running = False
        self.workout_paused = False
        self.workout_progress["value"] = 0
        self.workout_status_var.set("Emergency stop")
        self.gpx_running = False
        self.gpx_paused = False
        self.gpx_pause_button.config(text="Pause")
        self.gpx_status_var.set("Emergency stop")
        self._recorder_started_by_workout = False
        if self.worker is not None and self.connected:
            self._submit("release_control")
            self.in_control = False
            self.control_label.config(text="not in control", fg=MUTED)
        self._log("EMERGENCY STOP: released control.", "error")

    # --------------------------------------------------------------- user data
    def _collect_user_profile(self) -> dict:
        """Collect all user-data values for local storage."""
        profile = self._rider_params()
        profile.update({
            "gender": self.gender_var.get(),
            "height_cm": self._get_int(self.height_var, 175),
            "body_fat_pct": self._get_int(self.bodyfat_var, 0),
            "performance_level": self._get_int(self.perf_var, 0),
            "training_frequency": self._get_int(self.freq_var, 3),
            "limit_watts": self._get_int(self.limit_watts_var, 0),
            "limit_pulse": self._get_int(self.limit_pulse_var, 0),
            "limit_time_min": self._get_int(self.limit_time_var, 0),
            "limit_distance_km": self._get_int(self.limit_dist_var, 0),
            "limit_kcal": self._get_int(self.limit_kcal_var, 0),
        })
        return profile

    def _save_user_data_local(self) -> None:
        profile = self._collect_user_profile()
        altitude = self._collect_altitude_settings()
        try:
            update_settings({
                "user_profile": profile,
                "altitude_resistance": altitude,
                "route_color": self.route_color_var.get().strip() or DEFAULT_ROUTE_COLOR,
                "gpx_route_color": (
                    self.gpx_route_color_var.get().strip() or DEFAULT_GPX_ROUTE_COLOR
                ),
                "free_roam": {
                    "allowed_highways": self._selected_free_roam_highways(),
                },
            })
        except Exception as exc:
            self.user_status.config(text="Save failed")
            self._log(f"Could not save user data locally: {exc}", "error")
            return
        self.user_status.config(text="Saved locally.")
        self._sync_virtual_ride_params()
        self._apply_route_color_to_buttons()
        self._map_render_key = None
        self._fr_map_render_key = None
        self._draw_gpx_map(force_full=True)
        self._draw_free_roam_map(force_full=True)
        self._refresh_gpx_live_values()
        self._refresh_free_roam_live_values()
        self._log(
            f"User data saved locally (virtual rider power {profile['power_w']} W, "
            f"fixed cadence {altitude['virtual_cadence_rpm']} rpm, "
            f"gear {altitude['gear_current']}, grade averaging "
            f"{altitude['grade_window_m']} m, formula active).",
            "ok",
        )

    def _send_user_data(self) -> None:
        if self.virtual_mode:
            messagebox.showinfo(
                "Virtual rider",
                "No cockpit is attached. User data is used by the virtual rider; "
                "connect to a real port to send it to the ergometer.",
            )
            return
        if not self._require_connected():
            return
        gender_map = {"Male": 0, "Female": 1, "Unknown": 2}
        person = PersonData(
            person=self._get_int(self.person_var, 0),
            age=self._get_int(self.age_var, 35),
            gender=gender_map.get(self.gender_var.get(), 2),
            height_cm=self._get_int(self.height_var, 175),
            weight_kg=self._get_int(self.weight_var, 75),
            body_fat_pct=self._get_int(self.bodyfat_var, 0),
            performance_level=self._get_int(self.perf_var, 0),
            training_frequency=self._get_int(self.freq_var, 3),
            limit_watts=self._get_int(self.limit_watts_var, 0),
            limit_pulse=self._get_int(self.limit_pulse_var, 0),
            limit_time_min=self._get_int(self.limit_time_var, 0),
            limit_distance_km=self._get_int(self.limit_dist_var, 0),
            limit_kcal=self._get_int(self.limit_kcal_var, 0),
        )
        clamped = person.clamped()
        self.person_var.set(clamped.person)
        self.user_status.config(text="Sending...")
        self._submit("set_person", clamped)
        self._log(
            f"Sending user data: person {clamped.person}, "
            f"{clamped.age} y, {clamped.weight_kg} kg, "
            f"{clamped.height_cm} cm."
        )

    def _read_person_program(self) -> None:
        if not self._require_connected():
            return
        self._submit("get_person")
        self._submit("get_program")
        self._log("Reading current person and program.")

    # ----------------------------------------------------------------- cockpit
    def _cockpit_line(self, text: str) -> None:
        self.cockpit_text.configure(state="normal")
        self.cockpit_text.insert("end", text + "\n")
        self.cockpit_text.see("end")
        self.cockpit_text.configure(state="disabled")

    def _show_version(self, version: Optional[dict]) -> None:
        if not version:
            self._cockpit_line("Version: no answer")
            return
        self._cockpit_line(
            "Cockpit: type {type_name} (code {type_code}), "
            "serial {serial_hex} [{serial_ascii}]".format(**version)
        )

    def _read_version(self) -> None:
        if self._require_connected():
            self._submit("get_version")

    def _read_clock(self) -> None:
        if not self._require_connected():
            return
        self._submit("get_language")
        self._submit("get_timer")
        self._submit("get_date")
        self._log("Reading language, clock and date.")

    def _sync_clock(self) -> None:
        if self._require_connected():
            self._submit("sync_clock")
            self._log("Syncing cockpit clock and date to PC.")

    def _set_language(self) -> None:
        if not self._require_connected():
            return
        mapping = {"German": 0, "English": 1, "French": 2, "Italian": 3}
        language = mapping.get(self.language_var.get(), 1)
        self._submit("set_language", language)
        self._log(f"Setting cockpit language to {self.language_var.get()}.")

    def _read_temperature(self) -> None:
        if self._require_connected():
            self._submit("get_temperature")

    def _read_person_data(self) -> None:
        if not self._require_connected():
            return
        block = max(0, min(30, self._get_int(self.person_block_var, 0)))
        self.person_block_var.set(block)
        self._submit("get_person_data", block)
        self._log(f"Reading person data block {block}.")

    def _wakeup(self) -> None:
        if self._require_connected():
            self._submit("wakeup")
            self._log("Wakeup command sent.")

    def _sleep(self) -> None:
        if not self._require_connected():
            return
        if messagebox.askokcancel(
            "Sleep", "The cockpit may stop answering in sleep mode. Continue?"
        ):
            self._submit("sleep")
            self._log("Sleep command sent.")

    def _reset_cockpit(self) -> None:
        if not self._require_connected():
            return
        if not messagebox.askokcancel(
            "Reset cockpit",
            "This sends the documented Reset_Device command. It resets the "
            "cockpit software (not a hardware reset). Continue?",
        ):
            return
        self._submit("reset")
        self.in_control = False
        self.control_label.config(text="not in control", fg=MUTED)
        self._log("Reset_Device sent.", "error")

    # ----------------------------------------------------------------- workout
    def _workout_from_ui(self) -> Workout:
        return Workout(
            name=self.workout_name_var.get().strip() or "Untitled workout",
            description=self.workout_desc_var.get().strip(),
            steps=[s for s in self.workout_steps],
        )

    def _refresh_workout_tree(self) -> None:
        for item in self.workout_tree.get_children():
            self.workout_tree.delete(item)
        for idx, step in enumerate(self.workout_steps):
            self.workout_tree.insert(
                "", "end",
                values=(idx + 1, format_seconds(step.duration_s),
                        step.watts, step.label),
            )

    def _parse_duration(self, text: str) -> int:
        text = text.strip()
        if not text:
            raise ValueError("Duration is empty")
        if ":" in text:
            parts = text.split(":")
            if len(parts) == 2:
                minutes, seconds = int(parts[0]), int(parts[1])
                return max(1, minutes * 60 + seconds)
            if len(parts) == 3:
                hours, minutes, seconds = map(int, parts)
                return max(1, hours * 3600 + minutes * 60 + seconds)
            raise ValueError("Use mm:ss or h:mm:ss")
        return max(1, int(float(text)))

    def _read_step_fields(self) -> WorkoutStep:
        duration = self._parse_duration(self.step_duration_var.get())
        watts = max(25, min(800, self._get_int(self.step_watts_var, 150)))
        label = self.step_label_var.get().strip()
        return WorkoutStep(duration, watts, label)

    def _selected_step_index(self) -> Optional[int]:
        selection = self.workout_tree.selection()
        if not selection:
            return None
        item = selection[0]
        values = self.workout_tree.item(item, "values")
        try:
            return int(values[0]) - 1
        except Exception:
            return None

    def _on_step_select(self, _event: Any = None) -> None:
        idx = self._selected_step_index()
        if idx is None or not (0 <= idx < len(self.workout_steps)):
            return
        step = self.workout_steps[idx]
        self.step_duration_var.set(format_seconds(step.duration_s))
        self.step_watts_var.set(step.watts)
        self.step_label_var.set(step.label)

    def _add_step(self) -> None:
        try:
            step = self._read_step_fields()
        except Exception as exc:
            messagebox.showerror("Invalid step", str(exc))
            return
        self.workout_steps.append(step)
        self._refresh_workout_tree()
        self._log(f"Added step: {format_seconds(step.duration_s)} @ {step.watts} W.")

    def _update_step(self) -> None:
        idx = self._selected_step_index()
        if idx is None:
            messagebox.showinfo("No selection", "Select a step first.")
            return
        try:
            step = self._read_step_fields()
        except Exception as exc:
            messagebox.showerror("Invalid step", str(exc))
            return
        self.workout_steps[idx] = step
        self._refresh_workout_tree()
        self.workout_tree.selection_set(self.workout_tree.get_children()[idx])
        self._log("Step updated.")

    def _delete_step(self) -> None:
        idx = self._selected_step_index()
        if idx is None:
            messagebox.showinfo("No selection", "Select a step first.")
            return
        del self.workout_steps[idx]
        self._refresh_workout_tree()
        self._log("Step deleted.")

    def _move_step(self, delta: int) -> None:
        idx = self._selected_step_index()
        if idx is None:
            return
        new_idx = idx + delta
        if not (0 <= new_idx < len(self.workout_steps)):
            return
        self.workout_steps[idx], self.workout_steps[new_idx] = (
            self.workout_steps[new_idx], self.workout_steps[idx]
        )
        self._refresh_workout_tree()
        children = self.workout_tree.get_children()
        if 0 <= new_idx < len(children):
            self.workout_tree.selection_set(children[new_idx])

    def _load_template(self) -> None:
        name = self.template_var.get()
        for workout in builtin_workouts():
            if workout.name == name:
                self.workout = workout.copy()
                self.workout_steps = [s for s in self.workout.steps]
                self.workout_name_var.set(self.workout.name)
                self.workout_desc_var.set(self.workout.description)
                self._refresh_workout_tree()
                self._log(f"Loaded template: {workout.name}")
                return

    def _load_workout_file(self) -> None:
        path = filedialog.askopenfilename(
            title="Load workout",
            filetypes=[("Workout JSON", "*.json"), ("All files", "*.*")],
        )
        if not path:
            return
        try:
            workout = Workout.load(path)
        except Exception as exc:
            messagebox.showerror("Could not load workout", str(exc))
            return
        self.workout = workout
        self.workout_steps = [s for s in workout.steps]
        self.workout_name_var.set(workout.name)
        self.workout_desc_var.set(workout.description)
        self._refresh_workout_tree()
        self._log(f"Loaded workout: {workout.name} ({path})")

    def _save_workout_file(self) -> None:
        path = filedialog.asksaveasfilename(
            title="Save workout",
            defaultextension=".json",
            filetypes=[("Workout JSON", "*.json"), ("All files", "*.*")],
        )
        if not path:
            return
        try:
            self._workout_from_ui().save(path)
        except Exception as exc:
            messagebox.showerror("Could not save workout", str(exc))
            return
        self._log(f"Saved workout: {path}")

    def _start_workout(self) -> None:
        if not self._require_connected():
            return
        if self.gpx_running:
            messagebox.showinfo("GPX route active", "Stop the GPX route first. Only one automatic control mode can run at a time.")
            return
        if self.workout_running:
            messagebox.showinfo("Workout", "A workout is already running.")
            return
        workout = self._workout_from_ui()
        if workout.is_empty:
            messagebox.showwarning(
                "Empty workout", "Add at least one step to the workout."
            )
            return
        self.workout = workout
        self.workout_running = True
        self.workout_paused = False
        self.workout_start = time.monotonic()
        self.workout_step_idx = -1
        self.workout_progress["value"] = 0
        self._recorder_started_by_workout = False
        first = workout.steps[0]
        self.target_watts = first.watts
        self.target_var.set(first.watts)
        self._submit("take_control", first.watts)
        self.in_control = True
        self.control_label.config(text="IN CONTROL (program 0)", fg=GREEN)
        self.workout_pause_button.config(text="Pause")
        self.workout_status_var.set("Starting...")
        self._log(
            f"Workout started: {workout.name} "
            f"({len(workout.steps)} steps, {format_seconds(workout.total_duration_s)})"
        )
        if self.auto_record_var.get() and self.recorder is None:
            self._start_recording(auto=True, workout_name=workout.name)
            self._recorder_started_by_workout = self.recorder is not None

    def _pause_resume_workout(self) -> None:
        if not self.workout_running:
            return
        if not self.workout_paused:
            self.workout_paused = True
            self.workout_pause_start = time.monotonic()
            self.workout_pause_button.config(text="Resume")
            self.workout_status_var.set("Paused - target reduced to 25 W")
            self._submit("set_watt", 25)
            self._log("Workout paused.")
        else:
            self.workout_start += time.monotonic() - self.workout_pause_start
            self.workout_paused = False
            self.workout_pause_button.config(text="Pause")
            if self.workout is not None:
                idx, _start, step = self.workout.step_at(
                    time.monotonic() - self.workout_start
                )
                if step is not None:
                    self.target_watts = step.watts
                    self.target_var.set(step.watts)
                    self._submit("set_watt", step.watts)
            self._log("Workout resumed.")

    def _tick_workout(self) -> None:
        if self.workout_running and not self.workout_paused and self.workout:
            elapsed = time.monotonic() - self.workout_start
            total = max(1, self.workout.total_duration_s)
            if elapsed >= total:
                self._finish_workout()
            else:
                idx, step_start, step = self.workout.step_at(elapsed)
                if step is not None and idx != self.workout_step_idx:
                    self.workout_step_idx = idx
                    self.target_watts = step.watts
                    self.target_var.set(step.watts)
                    self._submit("set_watt", step.watts)
                    self._log(
                        f"Step {idx + 1}/{len(self.workout.steps)}: "
                        f"{step.watts} W - {step.label}"
                    )
                if step is not None:
                    step_elapsed = elapsed - step_start
                    self.workout_progress["value"] = 100.0 * elapsed / total
                    self.workout_status_var.set(
                        f"Step {idx + 1}/{len(self.workout.steps)}  |  "
                        f"{step.label}  |  {step.watts} W  |  "
                        f"{format_seconds(step_elapsed)} / "
                        f"{format_seconds(step.duration_s)}  |  "
                        f"total {format_seconds(elapsed)} / {format_seconds(total)}"
                    )
        self.after(250, self._tick_workout)

    def _finish_workout(self) -> None:
        if not self.workout_running:
            return
        self.workout_running = False
        self.workout_paused = False
        self.workout_pause_button.config(text="Pause")
        self.workout_progress["value"] = 100
        self.workout_status_var.set("Workout complete")
        self._submit("release_control")
        self.in_control = False
        self.control_label.config(text="not in control", fg=MUTED)
        self._log("Workout complete.", "ok")
        if self._recorder_started_by_workout:
            self._stop_recording()
            self._recorder_started_by_workout = False
        messagebox.showinfo("Workout complete", "The workout is finished.")

    def _stop_workout(self) -> None:
        if not self.workout_running:
            return
        self.workout_running = False
        self.workout_paused = False
        self.workout_pause_button.config(text="Pause")
        self.workout_progress["value"] = 0
        self.workout_status_var.set("Workout stopped")
        self._submit("release_control")
        self.in_control = False
        self.control_label.config(text="not in control", fg=MUTED)
        if self._recorder_started_by_workout:
            self._stop_recording()
            self._recorder_started_by_workout = False
        self._log("Workout stopped.")

    # --------------------------------------------------------------- recording
    def _choose_record_folder(self) -> None:
        folder = filedialog.askdirectory(
            initialdir=self.record_folder_var.get() or os.path.expanduser("~")
        )
        if folder:
            self.record_folder_var.set(folder)

    def _open_record_folder(self) -> None:
        folder = os.path.expanduser(self.record_folder_var.get().strip())
        try:
            os.makedirs(folder, exist_ok=True)
            subprocess.Popen(["xdg-open", folder])
        except Exception as exc:
            messagebox.showerror("Could not open folder", str(exc))

    def _start_recording(self, auto: bool = False,
                         workout_name: Optional[str] = None) -> None:
        if self.recorder is not None:
            return
        folder = os.path.expanduser(self.record_folder_var.get().strip())
        if not folder:
            folder = os.path.expanduser("~/DaumTraining")
            self.record_folder_var.set(folder)
        try:
            os.makedirs(folder, exist_ok=True)
        except Exception as exc:
            self._report_record_error(
                auto, f"Could not create recording folder {folder}: {exc}"
            )
            return

        base = safe_filename(self.record_base_var.get(), "daum_training")
        stamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
        path = os.path.join(folder, f"{base}_{stamp}.csv")
        suffix = 1
        while os.path.exists(path):
            suffix += 1
            path = os.path.join(folder, f"{base}_{stamp}_{suffix}.csv")
        source = "simulation" if self.port_var.get().upper().startswith("SIM") else "serial"
        metadata = {
            "notes": self.record_notes_var.get().strip(),
            "workout": workout_name or self._active_session_name(),
            "port": self.port_var.get(),
            "person": self._get_int(self.person_var, 0),
            "weight_kg": self._get_int(self.weight_var, 75),
        }
        try:
            self.recorder = TrainingRecorder(path, metadata=metadata, source=source)
        except Exception as exc:
            self._report_record_error(auto, f"Could not start recording: {exc}")
            return
        self._record_error_logged = False
        self.record_button.config(text="Stop recording", style="Danger.TButton")
        self.record_file_var.set(os.path.basename(path))
        self.record_stats_var.set("Recording started...")
        self._log(f"Recording to {path}", "ok")

    def _report_record_error(self, auto: bool, message: str) -> None:
        if auto:
            # Auto-record is attempted on every Run_Data frame.  Log the
            # first failure only, otherwise a bad folder would flood the log.
            if not self._record_error_logged:
                self._log(f"Auto-record failed: {message}", "error")
                self._record_error_logged = True
        else:
            messagebox.showerror("Could not start recording", message)

    def _stop_recording(self) -> None:
        if self.recorder is None:
            return
        recorder = self.recorder
        self.recorder = None
        summary = recorder.close(
            {
                "notes": self.record_notes_var.get().strip(),
                "workout": self.workout.name if self.workout_running and self.workout else "",
            }
        )
        self.record_button.config(text="Start recording", style="Accent.TButton")
        self.record_file_var.set(f"last: {os.path.basename(recorder.path)}")
        self._update_record_stats(recorder=recorder)
        self._log(
            f"Recording stopped: {recorder.path} "
            f"(summary: {recorder.summary_path})",
            "ok",
        )
        self.record_stats_var.set(
            "Stopped - "
            + self._format_stats(summary.get("statistics", {}))
        )

    def _toggle_recording(self) -> None:
        if self.recorder is not None:
            self._stop_recording()
        else:
            if not self.connected and not self.last_data:
                messagebox.showwarning(
                    "Not connected", "Connect to the ergometer first."
                )
                return
            self._start_recording(auto=False)

    def _update_record_stats(
        self, recorder: Optional[TrainingRecorder] = None
    ) -> None:
        rec = recorder or self.recorder
        if rec is None:
            return
        self.record_stats_var.set(self._format_stats(rec.stats.as_dict()))
        self.record_file_var.set(os.path.basename(rec.path))

    def _format_stats(self, stats: dict) -> str:
        if not stats or not stats.get("samples"):
            return "No samples yet"
        return (
            f"Samples {stats.get('samples', 0)}  |  "
            f"avg {stats.get('avg_power_w', 0):.0f} W  |  "
            f"max {stats.get('max_power_w', 0):.0f} W  |  "
            f"HR avg {stats.get('avg_heart_rate_bpm', 0):.0f} / "
            f"max {stats.get('max_heart_rate_bpm', 0)}  |  "
            f"cadence avg {stats.get('avg_cadence_rpm', 0):.0f}  |  "
            f"distance {stats.get('distance_km', 0):.2f} km  |  "
            f"energy {stats.get('energy_kj', 0):.0f} kJ"
        )

    # -------------------------------------------------------------------- log
    # ------------------------------------------------------------------- GPX
    def _load_gpx_file(self, from_free_roam: bool = False) -> None:
        if self.gpx_running:
            messagebox.showwarning("Route running", "Stop the GPX route before loading another file.")
            return
        if from_free_roam and self.free_roam_running:
            messagebox.showwarning(
                "Free-Roam running", "Stop the Free-Roam ride before loading another GPX file."
            )
            return
        path = self._ask_gpx_file()
        if not path:
            return
        if from_free_roam:
            self._fr_take_next_gpx_start = True
        ok = self._load_gpx_from_path(path, remember=True)
        if not ok:
            self._fr_take_next_gpx_start = False

    def _load_gpx_from_path(self, path: str, remember: bool = True) -> bool:
        try:
            route = load_gpx(path)
        except Exception as exc:
            if remember:
                messagebox.showerror("Could not load GPX", str(exc))
            else:
                self._log(f"Could not auto-load GPX '{path}': {exc}", "error")
            return False
        if not route.has_elevation:
            # Fetch terrain elevations in the background so the GUI stays responsive.
            self._elevation_gen += 1
            gen = self._elevation_gen
            self._pending_elevation_remember = remember
            self.gpx_status_var.set(f"Adding elevation data to {route.name}...")
            self._log("GPX has no elevation data; fetching terrain elevations...", "info")

            def worker():
                try:
                    enriched, source = enrich_route_elevation(route)
                    self._elevation_queue.put(("done", gen, enriched, source, None))
                except Exception as exc:
                    self._elevation_queue.put(("done", gen, route, "", str(exc)))

            threading.Thread(target=worker, name="ElevationFetch", daemon=True).start()
            return True
        if route.elevation_added:
            self._apply_loaded_gpx(route, remember=remember)
            messagebox.showinfo(
                "Elevation data added",
                f"Elevation data added to '{route.name}' ({route.elevation_source}).",
            )
            return True
        self._apply_loaded_gpx(route, remember=remember)
        return True

    def _poll_elevation_queue(self) -> None:
        """Apply completed elevation enrichment on the Tk main thread."""
        try:
            while True:
                kind, gen, route, source, error = self._elevation_queue.get_nowait()
                if kind != "done" or gen != self._elevation_gen:
                    continue
                self._apply_loaded_gpx(route, remember=self._pending_elevation_remember)
                if error:
                    self._log(f"Could not add elevation data: {error}", "error")
                    self.gpx_status_var.set(
                        f"Loaded: {route.name} (elevation unavailable: {error})"
                    )
                else:
                    messagebox.showinfo(
                        "Elevation data added",
                        f"Elevation data added to '{route.name}' ({source}).",
                    )
        except queue.Empty:
            pass
        finally:
            try:
                self.after(100, self._poll_elevation_queue)
            except Exception:
                pass

    def _apply_loaded_gpx(self, route: GpxRoute, remember: bool = True) -> None:
        self.gpx_route = route
        try:
            offset_km = float(self.gpx_distance_offset_var.get())
        except Exception:
            offset_km = 0.0
        self.gpx_distance_m = max(0.0, offset_km * 1000.0)
        self.gpx_last_applied_watts = None
        self._map_render_key = None
        self.gpx_map_center = None
        self.gpx_file_var.set(route.path)
        self.gpx_name_var.set(route.name)
        self.gpx_status_var.set(
            f"Loaded: {route.name} ({route.total_distance_m/1000:.2f} km)"
        )
        self._log(
            f"GPX loaded: {route.name} - {route.total_distance_m/1000:.2f} km, "
            f"ascent {route.total_ascent_m:.0f} m, descent {route.total_descent_m:.0f} m",
            "ok",
        )
        if remember:
            self.gpx_last_file = os.path.abspath(route.path)
            self.gpx_last_dir = os.path.dirname(self.gpx_last_file)
            self._save_gpx_autoload_setting()
        self._refresh_gpx_info()
        self._redraw_gpx_route()
        self._draw_gpx_map()
        # The GPX track also defines the Free-Roam starting point, the Free-Roam
        # map area and the reference route shown there.
        take = bool(getattr(self, "_fr_take_next_gpx_start", False))
        self._fr_take_next_gpx_start = False
        if take:
            self._fr_coords_auto_from_gpx = False
        self._sync_free_roam_coords_from_gpx(force=take)
        self._fr_prefetch_failures = 0
        center = self._gpx_route_center()
        if center is not None and not self.free_roam_running:
            self.free_roam_center = center
            self._fr_view_auto_gpx = True
            self._fr_gpx_map_mode = True
            self._fr_gpx_route_left = False
            self._fr_map_render_key = None
            if hasattr(self, "fr_zoom_combo"):
                self.fr_zoom_combo.set("auto")
        elif not self.free_roam_running:
            self._fr_gpx_route_left = False
        if not self.free_roam_running:
            # The new GPX file defines a new Free-Roam map area.
            self._reset_free_roam_network()
            if self._free_roam_tab_selected() and center is not None:
                coords = self._gpx_start_coords()
                if coords is not None:
                    self._load_free_roam_area(
                        coords[0], coords[1], reset=True, view_center=center
                    )
        # After loading a route, fetch Mapillary for the current/start position immediately.
        self._mly_reset("gpx")
        self._maybe_update_mapillary(force=bool(self.mapillary_auto_var.get()))
        if self._free_roam_tab_selected():
            self._maybe_update_mapillary(pane="free_roam")

    def _save_gpx_autoload_setting(self) -> None:
        try:
            update_settings({
                "last_gpx_dir": self.gpx_last_dir,
                "last_gpx_file": getattr(self, "gpx_last_file", ""),
                "auto_load_last_gpx": bool(self.gpx_auto_load_var.get()),
                "gpx_split_view": bool(getattr(self, "gpx_split_view_var", None) and self.gpx_split_view_var.get()),
                "gpx_center_map": bool(getattr(self, "gpx_center_map_var", None) and self.gpx_center_map_var.get()),
                "gpx_map_refresh_hz": self._map_refresh_hz(),
                "gpx_mapillary_refresh_hz": self._mapillary_refresh_hz(),
                "gpx_auto_tile_download_s": self._auto_tile_download_s(),
                "altitude_resistance": self._collect_altitude_settings(),
            })
        except Exception:
            pass

    def _autoload_last_gpx(self) -> None:
        if not bool(self.gpx_auto_load_var.get()):
            return
        path = (getattr(self, "gpx_last_file", "") or "").strip()
        if not path:
            return
        if not os.path.exists(path):
            self._log(f"Auto-load GPX skipped (file not found): {path}", "error")
            return
        if self.gpx_route is not None:
            return
        self._load_gpx_from_path(path, remember=False)
        # keep remembered path as-is
        self.gpx_last_file = os.path.abspath(path)

    def _ask_gpx_file(self) -> str:
        """Custom GPX file picker.

        - remembers last directory across restarts
        - remembers dialog size (after user resize)
        - supports hiding dotfiles
        """
        initial_dir = self.gpx_last_dir or os.path.expanduser("~")
        if not os.path.isdir(initial_dir):
            initial_dir = os.path.expanduser("~")

        dlg = tk.Toplevel(self)
        dlg.title("Load GPX track")
        dlg.configure(bg=BG)
        dlg.transient(self)
        dlg.grab_set()
        dlg.geometry(f"{self.gpx_dialog_width}x{self.gpx_dialog_height}")
        dlg.minsize(640, 360)

        current_dir = tk.StringVar(value=initial_dir)
        filter_var = tk.StringVar(value="GPX files (*.gpx)")
        hide_dotfiles = tk.BooleanVar(value=bool(self.gpx_hide_dotfiles_var.get()))
        selected: dict[str, str] = {"path": ""}

        top = tk.Frame(dlg, bg=BG)
        top.pack(fill="x", padx=10, pady=(10, 6))
        top.columnconfigure(1, weight=1)
        tk.Label(top, text="Folder", bg=BG, fg=MUTED).grid(row=0, column=0, sticky="w")
        dir_entry = ttk.Entry(top, textvariable=current_dir)
        dir_entry.grid(row=0, column=1, sticky="ew", padx=8)
        def go_up():
            parent = os.path.dirname(current_dir.get().rstrip(os.sep)) or os.sep
            if os.path.isdir(parent):
                current_dir.set(parent)
                refresh()
        ttk.Button(top, text="Up", command=go_up).grid(row=0, column=2)

        mid = tk.Frame(dlg, bg=BG)
        mid.pack(fill="both", expand=True, padx=10)
        mid.columnconfigure(0, weight=1)
        mid.rowconfigure(0, weight=1)
        tree = ttk.Treeview(mid, columns=("name", "type", "size"), show="headings", selectmode="browse")
        tree.heading("name", text="Name")
        tree.heading("type", text="Type")
        tree.heading("size", text="Size")
        tree.column("name", width=520, anchor="w")
        tree.column("type", width=90, anchor="w")
        tree.column("size", width=90, anchor="e")
        tree.grid(row=0, column=0, sticky="nsew")
        scroll = ttk.Scrollbar(mid, orient="vertical", command=tree.yview)
        scroll.grid(row=0, column=1, sticky="ns")
        tree.configure(yscrollcommand=scroll.set)

        bottom = tk.Frame(dlg, bg=BG)
        bottom.pack(fill="x", padx=10, pady=10)
        bottom.columnconfigure(1, weight=1)
        tk.Checkbutton(
            bottom,
            text="Hide dotfiles (names starting with '.')",
            variable=hide_dotfiles,
            bg=BG, fg=FG, selectcolor=PANEL, activebackground=BG, activeforeground=FG,
            command=lambda: refresh(),
        ).grid(row=0, column=0, columnspan=2, sticky="w")
        tk.Label(bottom, text="Filter", bg=BG, fg=MUTED).grid(row=1, column=0, sticky="w", pady=(6, 0))
        filt = ttk.Combobox(bottom, textvariable=filter_var, state="readonly",
                            values=["GPX files (*.gpx)", "All files (*)"])
        filt.grid(row=1, column=1, sticky="ew", padx=8, pady=(6, 0))
        filt.bind("<<ComboboxSelected>>", lambda _e: refresh())

        btns = tk.Frame(bottom, bg=BG)
        btns.grid(row=1, column=2, sticky="e", pady=(6, 0))
        def save_dialog_state():
            try:
                if dlg.winfo_exists():
                    self.gpx_dialog_width = max(500, int(dlg.winfo_width()))
                    self.gpx_dialog_height = max(300, int(dlg.winfo_height()))
            except Exception:
                pass
            self.gpx_hide_dotfiles_var.set(bool(hide_dotfiles.get()))
            try:
                update_settings({
                    "last_gpx_dir": self.gpx_last_dir,
                    "gpx_dialog": {
                        "width": self.gpx_dialog_width,
                        "height": self.gpx_dialog_height,
                        "hide_dotfiles": bool(self.gpx_hide_dotfiles_var.get()),
                    },
                })
            except Exception:
                pass

        def on_cancel():
            selected["path"] = ""
            save_dialog_state()
            dlg.destroy()
        def on_open():
            choice = selected_path()
            if not choice:
                return
            if os.path.isdir(choice):
                current_dir.set(choice)
                refresh()
                return
            if not os.path.isfile(choice):
                messagebox.showerror("Open GPX", f"File not found:\n{choice}", parent=dlg)
                return
            selected["path"] = choice
            save_dialog_state()
            dlg.destroy()
        ttk.Button(btns, text="Cancel", command=on_cancel).pack(side="left")
        ttk.Button(btns, text="Open", style="Accent.TButton", command=on_open).pack(side="left", padx=(6, 0))

        name_map: dict[str, str] = {}

        def selected_path() -> str:
            sel = tree.selection()
            if not sel:
                return ""
            return name_map.get(sel[0], "")

        def refresh() -> None:
            path = os.path.expanduser(current_dir.get().strip() or "~")
            if not os.path.isdir(path):
                return
            try:
                entries = list(os.scandir(path))
            except Exception as exc:
                messagebox.showerror("Open folder", str(exc), parent=dlg)
                return
            show_all = filter_var.get().startswith("All")
            hide = bool(hide_dotfiles.get())
            rows = []
            for ent in entries:
                name = ent.name
                if hide and name.startswith('.'):
                    continue
                try:
                    is_dir = ent.is_dir()
                except Exception:
                    is_dir = False
                if is_dir:
                    rows.append((name.lower(), 0, name, "Folder", ""))
                else:
                    if (not show_all) and (not name.lower().endswith('.gpx')):
                        continue
                    try:
                        size = ent.stat().st_size
                        size_s = f"{size/1024:.0f} KB" if size >= 1024 else f"{size} B"
                    except Exception:
                        size_s = ""
                    rows.append((name.lower(), 1, name, "GPX" if name.lower().endswith('.gpx') else "File", size_s))
            rows.sort()
            tree.delete(*tree.get_children())
            name_map.clear()
            for _, _, name, typ, size_s in rows:
                full = os.path.join(path, name)
                iid = tree.insert("", "end", values=(name, typ, size_s))
                name_map[iid] = full
            current_dir.set(path)

        def on_activate(_event=None):
            choice = selected_path()
            if not choice:
                return
            if os.path.isdir(choice):
                current_dir.set(choice)
                refresh()
            else:
                on_open()

        tree.bind("<Double-1>", on_activate)
        tree.bind("<Return>", on_activate)

        def on_close():
            save_dialog_state()
            dlg.destroy()
        dlg.protocol("WM_DELETE_WINDOW", on_close)

        refresh()
        dir_entry.focus_set()
        dlg.wait_window()

        # persist final state (directory remembered across restart)
        if selected["path"]:
            self.gpx_last_dir = os.path.dirname(os.path.abspath(selected["path"]))
        else:
            # keep current dir as last dir if user navigated
            if os.path.isdir(current_dir.get()):
                self.gpx_last_dir = current_dir.get()
        self.gpx_hide_dotfiles_var.set(bool(hide_dotfiles.get()))
        try:
            update_settings({
                "last_gpx_dir": self.gpx_last_dir,
                "last_gpx_file": getattr(self, "gpx_last_file", ""),
                "auto_load_last_gpx": bool(self.gpx_auto_load_var.get()),
                "gpx_split_view": bool(getattr(self, "gpx_split_view_var", None) and self.gpx_split_view_var.get()),
                "gpx_center_map": bool(getattr(self, "gpx_center_map_var", None) and self.gpx_center_map_var.get()),
                "gpx_dialog": {
                    "width": self.gpx_dialog_width,
                    "height": self.gpx_dialog_height,
                    "hide_dotfiles": bool(self.gpx_hide_dotfiles_var.get()),
                },
            })
        except Exception:
            pass
        return selected["path"]

    def _clear_gpx(self) -> None:
        if self.gpx_running:
            messagebox.showwarning("Route running", "Stop the GPX route before clearing it.")
            return
        self.gpx_route = None
        self.gpx_distance_m = 0.0
        self.gpx_last_applied_watts = None
        self._map_render_key = None
        self.gpx_map_center = None
        self._mly_reset("gpx")
        self._mapillary_photo = None
        if getattr(self, "_fr_coords_auto_from_gpx", False):
            self.free_roam_lat_var.set("")
            self.free_roam_lon_var.set("")
            self._fr_coords_auto_from_gpx = False
        self.gpx_file_var.set("No GPX loaded")
        self.gpx_name_var.set("-")
        self.gpx_status_var.set("No GPX route loaded")
        self._set_gpx_info_text("Load a GPX track to use altitude as the training base.")
        self._refresh_gpx_live_values()
        self.gpx_map_status_var.set("Load a GPX track, then download map tiles for offline use.")
        self.mapillary_status_var.set("Mapillary: load a GPX route and set access token to fetch street imagery.")
        if hasattr(self, "mapillary_image_label"):
            self.mapillary_image_label.config(image="", text="No Mapillary image loaded.\n\nSet a Mapillary access token and load a GPX route.")
        self._redraw_gpx_route()
        self._draw_gpx_map()

    # --------------------------------------------------- resistance / gears
    @staticmethod
    def _gear_value(var, default: int = DEFAULT_START_GEAR) -> int:
        try:
            return max(1, min(GEAR_COUNT, int(var.get())))
        except (TypeError, ValueError):
            return default

    def _current_gear(self) -> int:
        return self._gear_value(self.gear_current_var)

    def _current_rollout_m(self, gear: Optional[int] = None) -> float:
        g = self._current_gear() if gear is None else max(1, min(GEAR_COUNT, int(gear)))
        try:
            return max(0.0, float(self.gear_rollout_vars[g - 1].get()))
        except (TypeError, ValueError):
            return DEFAULT_GEAR_ROLLOUTS_M[g - 1]

    def _current_cadence_rpm(self) -> float:
        if self.virtual_mode:
            return float(max(0, min(180, self._get_int(self.virtual_cadence_var, 90))))
        data = self.last_data
        return max(0.0, float(data.cadence_rpm)) if data is not None else 0.0

    def _grade_window_m(self) -> int:
        """Grade averaging interval in metres (bounded to avoid DEM noise)."""
        return max(int(MIN_GRADE_WINDOW_M), min(int(MAX_GRADE_WINDOW_M), self._get_int(
            self.grade_window_var, int(DEFAULT_GRADE_WINDOW_M)
        )))

    def _route_grade_pct(self, distance_m: Optional[float] = None) -> float:
        """Signed Gaussian-averaged grade at ``distance_m`` in travel direction."""
        route = self.gpx_route
        if route is None:
            return 0.0
        d = self.gpx_distance_m if distance_m is None else float(distance_m)
        grade = route.grade_at_distance(d, self._grade_window_m())
        return -grade if bool(getattr(self, "gpx_reverse_var", None) and self.gpx_reverse_var.get()) else grade

    def _raw_speed_kmh(self) -> float:
        """Instantaneous speed from the selected gear's unfolding and cadence."""
        return speed_from_gear(self._current_rollout_m(), self._current_cadence_rpm())

    def _update_speed_filter(self, target_kmh: Optional[float] = None) -> float:
        """Low-pass the gear/cadence speed so gear shifts ramp smoothly (-20 dB / 3 s)."""
        target = self._raw_speed_kmh() if target_kmh is None else float(target_kmh)
        now = time.monotonic()
        prev = self._filtered_speed_kmh
        last_t = self._speed_filter_time
        if not self.gpx_running or prev is None or last_t is None or (now - last_t) > 5.0:
            self._filtered_speed_kmh = target
        else:
            self._filtered_speed_kmh = lowpass_speed(prev, target, now - last_t)
        self._speed_filter_time = now
        return self._filtered_speed_kmh

    def _computed_speed_kmh(self) -> float:
        """Current low-passed speed v (km/h) used for display and resistance."""
        return self._update_speed_filter()

    def _compiled_resistance_formula(self):
        """Return (compiled_code, expression, error) using a small cache."""
        expr = self.resistance_formula_var.get().strip() or DEFAULT_FORMULA
        if self._formula_compiled_expr == expr:
            return self._formula_code, expr, ""
        try:
            code = validate_formula(expr)
        except FormulaError as exc:
            self._formula_compiled_expr = None
            self._formula_code = None
            return None, expr, str(exc)
        self._formula_compiled_expr = expr
        self._formula_code = code
        return code, expr, ""

    def _resistance_watts(self, grade_pct: float = 0.0,
                          speed_kmh: Optional[float] = None) -> int:
        """Compute target watts from the user's formula (m, v, p)."""
        v = self._computed_speed_kmh() if speed_kmh is None else float(speed_kmh)
        mass = self._rider_params()["weight_kg"]
        code, expr, err = self._compiled_resistance_formula()
        status_key = (expr, err)
        if getattr(self, "_formula_status_key", None) != status_key:
            self._formula_status_key = status_key
            if err:
                self.resistance_status_var.set(
                    f"Formula error: {err} (using virtual rider power)"
                )
            else:
                self.resistance_status_var.set(f"Formula active: {expr}")
        if code is not None:
            try:
                return evaluate_compiled_formula(
                    code, mass, v, grade_pct,
                    MIN_RESISTANCE_WATTS, MAX_RESISTANCE_WATTS,
                )
            except FormulaError as exc:
                self._formula_status_key = None
                self.resistance_status_var.set(
                    f"Formula error: {exc} (using virtual rider power)"
                )
        return max(
            MIN_RESISTANCE_WATTS,
            min(MAX_RESISTANCE_WATTS, self._rider_params()["power_w"]),
        )

    def _virtual_ride_params(self) -> dict:
        """Parameters for the virtual rider (fixed cadence, gear, formula)."""
        params = self._rider_params()
        params.update({
            "cadence_rpm": max(0, min(180, self._get_int(self.virtual_cadence_var, 90))),
            "rollout_m": self._current_rollout_m(),
            "gear": self._current_gear(),
            "formula": self.resistance_formula_var.get().strip() or DEFAULT_FORMULA,
            "mass_kg": params["weight_kg"],
            "min_watts": MIN_RESISTANCE_WATTS,
            "max_watts": MAX_RESISTANCE_WATTS,
            "grade_window_m": self._grade_window_m(),
        })
        return params

    def _sync_virtual_ride_params(self) -> None:
        """Push gear/cadence/formula changes into an active virtual ride."""
        if not (self.virtual_ride_active and self.virtual_mode):
            return
        params = self._virtual_ride_params()
        self._virtual_submit("set_ride_params", params)
        v = (
            float(self.last_data.speed_kmh)
            if self.last_data is not None and self.last_data.speed_kmh > 0
            else speed_from_gear(params["rollout_m"], params["cadence_rpm"])
        )
        grade = 0.0
        if self.gpx_route is not None:
            point = self.gpx_route.point_at_distance(self.gpx_distance_m)
            grade = self._route_grade_pct(point.distance_m) if point else 0.0
        self.target_watts = self._resistance_watts(grade, speed_kmh=v)
        self.target_var.set(self.target_watts)
        self.tile_target.set(str(self.target_watts))

    def _on_resistance_refresh(self) -> None:
        """Re-read the formula and apply the new resistance immediately."""
        self._formula_compiled_expr = None
        self._formula_code = None
        self._formula_status_key = None
        code, _expr, err = self._compiled_resistance_formula()
        if err:
            self._log(f"Resistance formula error: {err}", "error")
        else:
            self._log("Resistance formula refreshed.", "ok")
        self._refresh_gpx_live_values()
        self._refresh_free_roam_live_values()
        if self.gpx_route is not None:
            self._refresh_gpx_info()
        self._refresh_free_roam_info()
        self._sync_virtual_ride_params()
        if self.gpx_running and not self.gpx_paused and self.in_control:
            self._apply_gpx_target(force=True)
        if self.free_roam_running and not self.free_roam_paused and not self.virtual_mode:
            self._apply_free_roam_target(force=True)

    def _on_start_gear_changed(self) -> None:
        self.gear_current_var.set(self._gear_value(self.gear_start_var))
        self._on_gear_changed()

    def _on_virtual_cadence_changed(self) -> None:
        self._on_gear_changed()

    def _on_grade_window_changed(self) -> None:
        self._on_gear_changed()

    def _on_gear_changed(self) -> None:
        self._refresh_gpx_live_values()
        self._refresh_free_roam_live_values()
        if self.gpx_route is not None:
            self._refresh_gpx_info()
        self._refresh_free_roam_info()
        self._sync_virtual_ride_params()
        if self.gpx_running and not self.gpx_paused and self.in_control:
            self._apply_gpx_target(force=True)
        if self.free_roam_running and not self.free_roam_paused and not self.virtual_mode:
            self._apply_free_roam_target(force=True)

    def _shift_gear(self, delta: int) -> None:
        current = self._current_gear()
        new = max(1, min(GEAR_COUNT, current + delta))
        if new != current:
            self.gear_current_var.set(new)
            self._on_gear_changed()

    def _zoom_gpx_map_by(self, delta: int) -> bool:
        """Zoom the GPX-route OSM map one level in/out (keyboard shortcut)."""
        if self.gpx_route is None:
            return False
        old_zoom = int(getattr(self, "gpx_map_zoom", 13))
        new_zoom = max(2, min(17, old_zoom + int(delta)))
        if new_zoom == old_zoom:
            return False
        if self.gpx_map_center is None:
            bounds = self._gpx_bounds()
            if not bounds:
                return False
            self.gpx_map_center = (
                (bounds[0] + bounds[2]) / 2.0, (bounds[1] + bounds[3]) / 2.0
            )
        self.gpx_map_zoom = new_zoom
        self.gpx_map_auto_zoom = False
        if hasattr(self, "gpx_zoom_combo"):
            self.gpx_zoom_combo.set(str(new_zoom))
        self._map_render_key = None
        self._draw_gpx_map(force_full=True)
        return True

    def _zoom_free_roam_map_by(self, delta: int) -> bool:
        """Zoom the Free-Roam OSM map one level in/out (keyboard shortcut)."""
        if self.free_roam_network is None:
            return False
        if self._free_roam_map_params() is None:
            return False
        old_zoom = int(getattr(self, "_fr_map_zoom", 16))
        new_zoom = max(2, min(17, old_zoom + int(delta)))
        if new_zoom == old_zoom:
            return False
        if hasattr(self, "fr_zoom_combo"):
            self.fr_zoom_combo.set(str(new_zoom))
        self._fr_map_render_key = None
        self._draw_free_roam_map(force_full=True)
        return True

    def _zoom_map_shortcut(self, delta: int) -> bool:
        """Numpad * / numpad / zoom the OSM map of the visible GPX/Free-Roam tab."""
        try:
            selected = str(self.notebook.select())
        except Exception:
            return False
        if selected == str(getattr(self, "free_roam_tab", None)):
            return self._zoom_free_roam_map_by(delta)
        if selected == str(getattr(self, "gpx_tab", None)):
            return self._zoom_gpx_map_by(delta)
        return False

    def _on_gear_shortcut(self, event: "tk.Event") -> str:
        """Keyboard shortcuts.

        '+' / '-' (also numpad) = Gear +/-; numpad '*' / '/' = map zoom in/out;
        '0' = immediate turn around in Free-Roam; 1..9 = upcoming junction choice.
        """
        if (event.state or 0) & (0x4 | 0x8 | 0x20 | 0x40 | 0x80):
            return ""  # ignore Ctrl/Alt/Meta combinations
        key = (event.keysym or "").lower()
        char = getattr(event, "char", "") or ""
        focus = self.focus_get()
        if focus is not None and focus.winfo_class() in (
            "Entry", "TEntry", "Spinbox", "TSpinbox", "TCombobox", "Text", "Treeview"
        ):
            return ""  # do not hijack typing, spinboxes, lists or comboboxes
        if key in ("plus", "kp_add") or char == "+":
            self._shift_gear(1)
            return "break"
        if key in ("minus", "kp_subtract") or char == "-":
            self._shift_gear(-1)
            return "break"
        if key in ("kp_multiply", "asterisk") or char == "*":
            self._zoom_map_shortcut(1)
            return "break"
        if key in ("kp_divide", "slash") or char == "/":
            self._zoom_map_shortcut(-1)
            return "break"
        # Digits: regular number row and numeric keypad (NumLock on gives
        # KP_0..KP_9; NumLock off gives navigation keysyms like KP_Insert for
        # keypad 0).  Map both to 0..9.
        digit: Optional[int] = None
        if len(key) == 1 and key.isdigit():
            digit = int(key)
        else:
            numpad_digits = {
                "kp_0": 0, "kp_insert": 0,
                "kp_1": 1, "kp_end": 1,
                "kp_2": 2, "kp_down": 2,
                "kp_3": 3, "kp_next": 3,
                "kp_4": 4, "kp_left": 4,
                "kp_5": 5, "kp_begin": 5,
                "kp_6": 6, "kp_right": 6,
                "kp_7": 7, "kp_home": 7,
                "kp_8": 8, "kp_up": 8,
                "kp_9": 9, "kp_prior": 9,
            }
            digit = numpad_digits.get(key)
            if (digit is None and len(char) == 1 and char.isdigit()
                    and (key.startswith("kp") or key in (
                        "insert", "end", "down", "next", "left",
                        "begin", "right", "home", "up", "prior",
                    ))):
                # Some Tk/X11 layouts report the navigation keysym even with
                # NumLock active; the character still identifies the digit.
                digit = int(char)
        if digit == 0:
            ride = getattr(self, "free_roam_ride", None)
            if ride is not None and self.free_roam_running:
                self._turn_around_free_roam_now()
                return "break"
        elif digit is not None:
            ride = getattr(self, "free_roam_ride", None)
            if ride is not None and self.free_roam_running and ride.crossing is not None:
                if self._choose_free_roam_way(digit):
                    return "break"
        return ""

    def _gpx_target_watts(self, grade_pct: float, speed_kmh: Optional[float] = None) -> int:
        """Target watts from the formula using gear/cadence speed and slope."""
        return self._resistance_watts(grade_pct, speed_kmh)

    def _refresh_gpx_live_values(self) -> None:
        """Update the live HEARTRATE/CADENCE and POWER/DIST/SPEED readouts."""
        label = getattr(self, "gpx_live_label", None)
        if label is None:
            return
        data = self.last_data
        if data is not None:
            power_w = int(round(float(data.power_w)))
            speed = float(data.speed_kmh)
            hr = int(data.heart_rate) if data.heart_rate else 0
            cadence = int(round(float(data.cadence_rpm)))
            if self.gpx_route is not None:
                distance_km = self.gpx_distance_m / 1000.0
            else:
                distance_km = float(data.distance_km)
        else:
            power_w = 0
            speed = 0.0
            hr = 0
            cadence = 0
            distance_km = self.gpx_distance_m / 1000.0 if self.gpx_route is not None else 0.0
        if self.gpx_running and self.gpx_route is not None:
            # In route mode the cockpit may report generated power as 0 (and its
            # own speed).  Show the resistance sent to the ergometer and the
            # speed derived from cadence and the selected gear instead.
            power_w = (
                self.gpx_last_applied_watts
                if self.gpx_last_applied_watts is not None
                else self.target_watts
            )
            speed = self._computed_speed_kmh()
            if self.virtual_mode and data is not None:
                speed = float(data.speed_kmh)
        hr_label = getattr(self, "gpx_hr_label", None)
        cad_label = getattr(self, "gpx_cadence_label", None)
        if hr_label is not None:
            hr_label.config(text=f"HEARTRATE {hr if hr else '--'} bpm")
        if cad_label is not None:
            cad_label.config(text=f"CADENCE {cadence if cadence else '--'} rpm")
        label.config(
            text=f"POWER {power_w} W    DIST {distance_km:.2f} km    SPEED {speed:.1f} km/h"
        )
        self._update_resistance_calculation(
            speed=float(data.speed_kmh) if (self.virtual_mode and data is not None) else None
        )
        self._on_gpx_stats_configure()

    def _update_resistance_calculation(self, point=None, speed: Optional[float] = None,
                                       grade_pct: Optional[float] = None) -> None:
        """Live formula result with m, v (gear * cadence) and p in User data."""
        var = getattr(self, "resistance_calc_var", None)
        if var is None:
            return
        route = getattr(self, "gpx_route", None)
        gear = self._current_gear()
        rollout = self._current_rollout_m(gear)
        cadence = self._current_cadence_rpm()
        v = self._computed_speed_kmh() if speed is None else float(speed)
        mass = self._rider_params()["weight_kg"]
        grade = 0.0
        if grade_pct is not None:
            # Free-Roam (or any caller with an explicit grade): do not mix in
            # the GPX route grade even if a GPX track is also loaded.
            grade = float(grade_pct)
        elif route is not None:
            if point is None:
                point = route.point_at_distance(self.gpx_distance_m)
            if point is not None:
                grade = self._route_grade_pct(point.distance_m)
        watts = self._resistance_watts(grade, speed_kmh=v)
        v_ms = speed_kmh_to_ms(v)
        var.set(
            f"Resistance: {watts} W  "
            f"(m {mass:.0f} kg, {v:.1f} km/h = {v_ms:.2f} m/s, "
            f"p {grade:+.1f}%; limits {MIN_RESISTANCE_WATTS}..{MAX_RESISTANCE_WATTS} W)"
        )
        gear_var = getattr(self, "gear_live_var", None)
        if gear_var is not None:
            gear_var.set(
                f"Gear {gear}/{GEAR_COUNT}  {rollout:.2f} m  {cadence:.0f} rpm  v {v:.1f} km/h"
            )
        badge_var = getattr(self, "gear_badge_var", None)
        if badge_var is not None:
            badge_var.set(f"GEAR {gear}/{GEAR_COUNT}")

    def _set_gpx_info_text(self, txt: str) -> None:
        """Store the full route/progress text so it can be fitted on resize."""
        self._gpx_info_text = txt
        self.gpx_info_label.config(text=txt)
        self._on_gpx_stats_configure()

    def _refresh_gpx_info(self, point=None) -> None:
        route = self.gpx_route
        if route is None:
            self._set_gpx_info_text("Load a GPX track to use altitude as the training base.")
            return
        if point is None:
            point = route.point_at_distance(self.gpx_distance_m)
        grade = self._route_grade_pct(point.distance_m) if point else 0.0
        target = self._gpx_target_watts(grade)
        remaining = max(0.0, route.total_distance_m - self.gpx_distance_m)
        progress = route.progress(self.gpx_distance_m) * 100.0
        direction = "reverse" if bool(getattr(self, 'gpx_reverse_var', None) and self.gpx_reverse_var.get()) else "forward"
        # Two compact rows instead of four, so the OSM / Mapillary panes keep
        # most of the window height.
        txt = (
            f"Route: {route.name} ({direction})  |  "
            f"Dist: {self.gpx_distance_m/1000:.2f} / {route.total_distance_m/1000:.2f} km "
            f"({progress:.1f}%, rem {remaining/1000:.2f} km)\n"
            f"Alt: {(point.ele if point else 0.0):.0f} m  "
            f"Grade: {grade:+.1f}%  Target: {target} W  |  "
            f"Ascent: {route.total_ascent_m:.0f} m  Descent: {route.total_descent_m:.0f} m  "
            f"Range: {route.min_ele:.0f}..{route.max_ele:.0f} m"
        )
        self._set_gpx_info_text(txt)
        self._update_resistance_calculation(point=point)
        self._refresh_gpx_live_values()
        self._maybe_update_mapillary(point)

    def _start_gpx_route(self) -> None:
        if self.virtual_mode:
            messagebox.showinfo(
                "Virtual rider",
                "Use START in the Virtual rider section for this connection mode.",
            )
            return
        if not self._require_connected():
            return
        if self.workout_running:
            messagebox.showinfo("Workout active", "Stop the workout first. Only one automatic control mode can run at a time.")
            return
        if self.gpx_running:
            messagebox.showinfo("GPX route", "A GPX route is already running.")
            return
        if self.gpx_route is None:
            messagebox.showwarning("No GPX", "Load a GPX file first.")
            return
        route = self.gpx_route
        try:
            offset_km = float(self.gpx_distance_offset_var.get())
        except Exception:
            offset_km = 0.0
        offset_km = max(0.0, min(route.total_distance_m / 1000.0, offset_km))
        self.gpx_distance_offset_var.set(round(offset_km, 3))
        self.gpx_start_route_m = offset_km * 1000.0
        self.gpx_distance_m = self.gpx_start_route_m
        # use cockpit distance as baseline when available, so progress follows real pedaling
        start_distance = self.last_data.distance_km if self.last_data else 0.0
        self.gpx_start_distance_km = float(start_distance)
        self.gpx_running = True
        self.gpx_paused = False
        self.gpx_last_applied_watts = None
        self.gpx_last_apply_time = 0.0
        self._filtered_speed_kmh = None
        self._speed_filter_time = None

        point = route.point_at_distance(self.gpx_distance_m)
        grade = self._route_grade_pct(self.gpx_distance_m)
        watts = self._gpx_target_watts(grade)
        self.target_watts = watts
        self.target_var.set(watts)
        self._submit("take_control", watts)
        self.gpx_last_applied_watts = watts
        self.gpx_last_apply_time = time.monotonic()
        self.in_control = True
        self.control_label.config(text="IN CONTROL (program 0)", fg=GREEN)
        self.gpx_pause_button.config(text="Pause")
        direction = "reverse" if self.gpx_reverse_var.get() else "forward"
        self.gpx_status_var.set(f"Running ({direction}): {route.name}")
        self._log(
            f"GPX route started ({direction}): {route.name} at {offset_km:.2f} km, target {watts} W",
            "ok",
        )
        if self.auto_record_var.get() and self.recorder is None:
            self._start_recording(auto=True, workout_name=self._active_session_name())
            self._recorder_started_by_workout = self.recorder is not None
        self._refresh_gpx_info(point)
        self._maybe_center_map_on_position(point)
        self._redraw_gpx_route()

    def _rider_params(self) -> dict:
        """User-data values used by the virtual rider."""
        return {
            "power_w": max(1, self._get_int(self.virtual_power_var, 180)),
            "weight_kg": max(40, self._get_int(self.weight_var, 75)),
            "age": self._get_int(self.age_var, 35),
            "person": self._get_int(self.person_var, 0),
        }

    def _start_virtual_ride(self) -> None:
        if not self.virtual_mode or self.worker is None or not self.connected:
            messagebox.showwarning(
                "Virtual rider",
                "Select 'VIRTUAL RIDER' in the connection drop-down and press Connect first.",
            )
            return
        if self.workout_running or self.gpx_running:
            messagebox.showinfo(
                "Already active", "Stop the current workout or GPX route first."
            )
            return
        if self.gpx_route is None:
            messagebox.showwarning("No GPX", "Load a GPX file first.")
            return

        route = self.gpx_route
        start_m = max(0.0, min(route.total_distance_m, float(self.gpx_distance_m)))
        self.gpx_distance_m = start_m
        self.gpx_start_route_m = start_m
        # Virtual rider distances start at zero; progress is measured from there.
        self.gpx_start_distance_km = 0.0
        self.gpx_running = True
        self.gpx_paused = False
        self.virtual_ride_active = True
        self.gpx_last_applied_watts = None
        self.gpx_last_apply_time = 0.0
        self._filtered_speed_kmh = None
        self._speed_filter_time = None

        params = self._virtual_ride_params()
        point = route.point_at_distance(start_m)
        grade = self._route_grade_pct(start_m) if point else 0.0
        v = speed_from_gear(params["rollout_m"], params["cadence_rpm"])
        self.target_watts = self._resistance_watts(grade, speed_kmh=v)
        self.target_var.set(self.target_watts)
        self.tile_target.set(str(self.target_watts))
        reverse = bool(self.gpx_reverse_var.get())
        self.worker.submit(
            "start_ride", route, start_m, reverse, params
        )

        direction = "reverse" if reverse else "forward"
        status = (
            f"Virtual ride running ({direction}) at {self.target_watts} W, "
            f"gear {params['gear']}, {params['cadence_rpm']:.0f} rpm, v {v:.1f} km/h"
        )
        self.gpx_status_var.set(status)
        self.virtual_ride_status_var.set(status)
        self.gpx_pause_button.config(text="Pause")
        self._mly_reset("gpx")
        self._log(
            f"Virtual ride started ({direction}): {route.name} at "
            f"{start_m/1000:.2f} km, {self.target_watts} W",
            "ok",
        )
        if self.auto_record_var.get() and self.recorder is None:
            self._start_recording(auto=True, workout_name=self._active_session_name())
            self._recorder_started_by_workout = self.recorder is not None
        self._refresh_gpx_info()
        self._maybe_center_map_on_position(
            route.point_at_distance(self.gpx_distance_m)
        )
        self._redraw_gpx_route()
        self._draw_gpx_map(force_full=True)

    def _stop_virtual_ride(self, finished: bool = False) -> None:
        if not self.virtual_ride_active:
            return
        self._virtual_submit("stop_ride")
        self.virtual_ride_active = False
        self.gpx_running = False
        self.gpx_paused = False
        self.gpx_pause_button.config(text="Pause")
        if finished:
            self.gpx_status_var.set("Virtual ride complete")
            self.virtual_ride_status_var.set("Complete")
            self._log("Virtual ride complete.", "ok")
            messagebox.showinfo("Virtual ride complete", "You reached the end of the GPX track.")
        else:
            self.gpx_status_var.set("Virtual ride stopped")
            self.virtual_ride_status_var.set("Stopped")
            self._log("Virtual ride stopped.")
        if self._recorder_started_by_workout:
            self._stop_recording()
            self._recorder_started_by_workout = False
        self._refresh_gpx_info()
        self._redraw_gpx_route()

    def _pause_resume_gpx(self) -> None:
        if not self.gpx_running:
            return
        if self.virtual_ride_active:
            if not self.gpx_paused:
                self.gpx_paused = True
                self._virtual_submit("pause_ride")
                self.gpx_pause_button.config(text="Resume")
                self.gpx_status_var.set("Virtual ride paused")
                self.virtual_ride_status_var.set("Paused")
            else:
                self.gpx_paused = False
                self._virtual_submit("resume_ride")
                self.gpx_pause_button.config(text="Pause")
                self.gpx_status_var.set("Virtual ride running")
                self.virtual_ride_status_var.set("Running")
            self._log("Virtual ride paused." if self.gpx_paused else "Virtual ride resumed.")
            return
        if not self.gpx_paused:
            self.gpx_paused = True
            self.gpx_pause_button.config(text="Resume")
            self.gpx_status_var.set("Paused - target reduced to 25 W")
            self._filtered_speed_kmh = None
            self._speed_filter_time = None
            self._submit("set_watt", 25)
            self._log("GPX route paused.")
        else:
            self.gpx_paused = False
            self.gpx_pause_button.config(text="Pause")
            self.gpx_status_var.set("Running")
            self._filtered_speed_kmh = None
            self._speed_filter_time = None
            # re-apply based on current position
            self._apply_gpx_target(force=True)
            self._log("GPX route resumed.")

    def _stop_gpx(self, finished: bool = False) -> None:
        if self.virtual_ride_active:
            self._stop_virtual_ride(finished=finished)
            return
        if not self.gpx_running:
            if finished:
                self.gpx_status_var.set("Route complete")
            return
        self.gpx_running = False
        self.gpx_paused = False
        self.gpx_pause_button.config(text="Pause")
        self._submit("release_control")
        self.in_control = False
        self.control_label.config(text="not in control", fg=MUTED)
        if finished:
            self.gpx_status_var.set("Route complete")
            self._log("GPX route complete.", "ok")
            messagebox.showinfo("GPX route complete", "You reached the end of the GPX route.")
        else:
            self.gpx_status_var.set("Stopped")
            self._log("GPX route stopped.")
        if self._recorder_started_by_workout:
            self._stop_recording()
            self._recorder_started_by_workout = False
        self._refresh_gpx_info()
        self._redraw_gpx_route()

    def _update_gpx_from_data(self, data: RunData) -> None:
        route = self.gpx_route
        if route is None or not self.gpx_running or self.gpx_paused:
            return
        # Progress follows distance: cockpit distance with a real bike/simulation,
        # synthetic distance with the virtual rider.
        traveled_m = (float(data.distance_km) - float(self.gpx_start_distance_km)) * 1000.0
        traveled_m = max(0.0, traveled_m)
        if bool(self.gpx_reverse_var.get()):
            distance_m = float(getattr(self, "gpx_start_route_m", 0.0)) - traveled_m
            finished = distance_m <= 1.0
        else:
            distance_m = float(getattr(self, "gpx_start_route_m", 0.0)) + traveled_m
            finished = distance_m >= route.total_distance_m - 1.0
        distance_m = max(0.0, min(route.total_distance_m, distance_m))
        self.gpx_distance_m = distance_m
        if finished:
            end_m = 0.0 if bool(self.gpx_reverse_var.get()) else route.total_distance_m
            self.gpx_distance_m = end_m
            self._refresh_gpx_info(route.point_at_distance(end_m))
            self._redraw_gpx_route()
            self._draw_gpx_map(force_full=False)
            self._stop_gpx(finished=True)
            return
        self._apply_gpx_target(force=False)
        if self.virtual_mode:
            # The virtual worker evaluates the formula (Gaussian-averaged grade
            # and low-passed speed).  Mirror its calculated resistance so the
            # POWER readout, target field and recording show live changes.
            watts = int(round(float(data.power_w)))
            self.target_watts = watts
            self.target_var.set(watts)
            self.tile_target.set(str(watts))
        self._refresh_gpx_info()
        self._maybe_center_map_on_position(
            route.point_at_distance(self.gpx_distance_m)
        )
        # Keep the altitude profile live on every data frame (~0.5 s);
        # OSM redraws at the refresh rate chosen in the GPX tab.
        self._draw_gpx_route()

    def _effective_gpx_heading(self, point) -> Optional[float]:
        route = self.gpx_route
        if route is None or point is None:
            return None
        step = 25.0
        if bool(getattr(self, "gpx_reverse_var", None) and self.gpx_reverse_var.get()):
            look_m = max(0.0, self.gpx_distance_m - step)
        else:
            look_m = min(route.total_distance_m, self.gpx_distance_m + step)
        next_pt = route.point_at_distance(look_m)
        if next_pt is None:
            return None
        if abs(next_pt.lat - point.lat) <= 1e-7 and abs(next_pt.lon - point.lon) <= 1e-7:
            return None
        return bearing_deg(point.lat, point.lon, next_pt.lat, next_pt.lon)

    def _apply_gpx_target(self, force: bool) -> None:
        route = self.gpx_route
        if route is None or self.virtual_mode:
            # The virtual rider computes its own power from gear/cadence/formula.
            return
        point = route.point_at_distance(self.gpx_distance_m)
        if point is None:
            return
        watts = self._gpx_target_watts(self._route_grade_pct(self.gpx_distance_m))
        now = time.monotonic()
        changed = self.gpx_last_applied_watts is None or abs(watts - self.gpx_last_applied_watts) >= 5
        # rate-limit updates to avoid flooding the cockpit
        if force or (changed and (now - self.gpx_last_apply_time) >= 2.0):
            self.target_watts = watts
            self.target_var.set(watts)
            self.tile_target.set(str(watts))
            self._submit("set_watt", watts)
            self.gpx_last_applied_watts = watts
            self.gpx_last_apply_time = now

    @staticmethod
    def _choose_font_size(font, lines: list[str], max_px: int,
                          max_size: int, min_size: int) -> int:
        """Configure ``font`` to the largest size whose lines fit in ``max_px``.

        Starts from the current size so the common case (text still fits at the
        current size) performs no font reconfiguration at all.  Repeatedly
        stepping through every size on each update caused Tk <Configure> storms.
        """
        if max_px <= 0:
            if int(font.cget("size")) != min_size:
                font.configure(size=min_size)
            return min_size
        try:
            current = int(font.cget("size"))
        except Exception:
            current = min_size
        current = max(min_size, min(max_size, abs(current) or min_size))
        if int(font.cget("size")) != current:
            font.configure(size=current)
        fits = all(font.measure(line) <= max_px for line in lines)
        if fits:
            best = current
            for size in range(current + 1, max_size + 1):
                font.configure(size=size)
                if all(font.measure(line) <= max_px for line in lines):
                    best = size
                else:
                    break
            if int(font.cget("size")) != best:
                font.configure(size=best)
            return best
        for size in range(current - 1, min_size - 1, -1):
            font.configure(size=size)
            if all(font.measure(line) <= max_px for line in lines):
                return size
        if int(font.cget("size")) != min_size:
            font.configure(size=min_size)
        return min_size

    @staticmethod
    def _elide_to_width(font, text: str, max_px: int) -> str:
        """Shorten ``text`` with an ellipsis so Tk never wraps it."""
        if max_px <= 20 or font.measure(text) <= max_px:
            return text
        lo, hi = 0, len(text)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if font.measure(text[:mid] + "...") <= max_px:
                lo = mid
            else:
                hi = mid - 1
        return text[:lo] + "..."

    def _gpx_display_height(self) -> int:
        """Height of the currently mapped OSM / Mapillary image display."""
        heights = []
        for widget in (getattr(self, "gpx_map_canvas", None),
                       getattr(self, "mapillary_image_label", None)):
            if widget is not None and widget.winfo_ismapped():
                h = widget.winfo_height()
                if h > 10:
                    heights.append(h)
        if heights:
            return max(heights)
        notebook = getattr(self, "gpx_notebook", None)
        if notebook is not None and notebook.winfo_ismapped():
            return max(100, notebook.winfo_height() - 90)
        return 0

    def _free_roam_display_height(self) -> int:
        """Height of the currently mapped Free-Roam OSM / Mapillary display."""
        heights = []
        for widget in (getattr(self, "fr_map_canvas", None),
                       getattr(self, "fr_mapillary_image_label", None)):
            if widget is not None and widget.winfo_ismapped():
                h = widget.winfo_height()
                if h > 10:
                    heights.append(h)
        return max(heights) if heights else 0

    def _on_app_configure(self, _event=None) -> None:
        """Keep the GPX and Free-Roam lower panels compact on window resize."""
        self._on_gpx_stats_configure()
        self._on_free_roam_stats_configure()

    def _schedule_free_roam_stats_configure(self, _event=None) -> None:
        """Debounce <Configure> so font fitting cannot re-trigger itself in a loop."""
        after_id = getattr(self, "_fr_stats_after_id", None)
        if after_id:
            try:
                self.after_cancel(after_id)
            except Exception:
                pass
        try:
            self._fr_stats_after_id = self.after(40, self._run_free_roam_stats_configure)
        except Exception:
            self._fr_stats_after_id = None

    def _run_free_roam_stats_configure(self) -> None:
        self._fr_stats_after_id = None
        self._on_free_roam_stats_configure()

    def _on_free_roam_stats_configure(self, event=None) -> None:
        """Fit POWER/DIST/SPEED on one row, route info on two, map >= 1/3 height."""
        stats = getattr(self, "fr_stats_frame", None)
        live_label = getattr(self, "fr_live_label", None)
        info_label = getattr(self, "fr_info_label", None)
        hr_label = getattr(self, "fr_hr_label", None)
        cad_label = getattr(self, "fr_cadence_label", None)
        grade_label = getattr(self, "fr_grade_label", None)
        mini = getattr(self, "fr_mini_profile", None)
        live_font = getattr(self, "_fr_live_font", None)
        hr_font = getattr(self, "_fr_hr_font", None)
        info_font = getattr(self, "_fr_info_font", None)
        if not all((stats, live_label, info_label, hr_label, cad_label,
                    grade_label, mini, live_font, hr_font, info_font)):
            return
        if not stats.winfo_ismapped():
            return
        stats_w = event.width if event is not None and event.width > 10 else stats.winfo_width()
        if stats_w <= 10:
            return
        win_h = self.winfo_height()
        stats_h = stats.winfo_height()
        display_h = self._free_roam_display_height()
        if win_h <= 10 or stats_h <= 10 or display_h <= 10:
            return

        target_display = max(150.0, win_h / 3.0)
        max_stats_h = max(70, int(stats_h + display_h - target_display - 8))
        profile_w = min(300, max(150, int(stats_w * 0.22))) if stats_w >= 700 else 0
        live_budget = stats_w - 20 - (profile_w + 10 if profile_w else 0) - 8
        live_size = self._choose_font_size(
            live_font, [live_label.cget("text")], live_budget, 28, 8
        )
        hr_size = self._choose_font_size(
            hr_font,
            [hr_label.cget("text"), cad_label.cget("text"), grade_label.cget("text")],
            stats_w - 28, 22, 8,
        )
        hr_size = min(hr_size, live_size + 2)
        if int(hr_font.cget("size")) != hr_size:
            hr_font.configure(size=hr_size)

        full_info = getattr(self, "_fr_info_text", info_label.cget("text"))
        lines = full_info.splitlines()[:2]
        while len(lines) < 2:
            lines.append("")
        info_size = self._choose_font_size(info_font, lines, stats_w - 28, 9, 7)
        lines = [self._elide_to_width(info_font, ln, stats_w - 28) for ln in lines]
        info_text = "\n".join(lines)
        if str(info_label.cget("text")) != info_text:
            info_label.config(text=info_text)

        fixed_h = 40
        profile_h = 64

        def needed_h() -> int:
            return (fixed_h + 2 * info_font.metrics("linespace")
                    + hr_font.metrics("linespace")
                    + max(live_font.metrics("linespace"), profile_h))

        while needed_h() > max_stats_h and (
            live_size > 9 or hr_size > 8 or info_size > 7 or profile_h > 34
        ):
            if live_size > 9:
                live_size -= 2
                live_font.configure(size=live_size)
            elif hr_size > 8:
                hr_size -= 2
                hr_font.configure(size=hr_size)
            elif info_size > 7:
                info_size -= 1
                info_font.configure(size=info_size)
            elif profile_h > 34:
                profile_h -= 8

        if self._fr_mini_profile_width != profile_w:
            self._fr_mini_profile_width = profile_w
            if profile_w <= 0:
                mini.grid_remove()
            else:
                mini.grid()
                mini.config(width=profile_w)
        if self._fr_mini_profile_height != profile_h:
            self._fr_mini_profile_height = profile_h
            mini.config(height=profile_h)

    def _on_gpx_stats_configure(self, event=None) -> None:
        """Fit POWER/DIST/SPEED on one row, route info on two, and keep maps >= 1/3 height."""
        stats = getattr(self, "gpx_stats_frame", None)
        live_label = getattr(self, "gpx_live_label", None)
        info_label = getattr(self, "gpx_info_label", None)
        hr_label = getattr(self, "gpx_hr_label", None)
        cad_label = getattr(self, "gpx_cadence_label", None)
        mini = getattr(self, "gpx_mini_profile", None)
        live_font = getattr(self, "_gpx_live_font", None)
        hr_font = getattr(self, "_gpx_hr_font", None)
        info_font = getattr(self, "_gpx_info_font", None)
        if not all((stats, live_label, info_label, hr_label, cad_label, mini,
                    live_font, hr_font, info_font)):
            return
        stats_w = event.width if event is not None and event.width > 10 else stats.winfo_width()
        if stats_w <= 10:
            return
        win_h = self.winfo_height()
        stats_h = stats.winfo_height()
        display_h = self._gpx_display_height()
        if win_h <= 10 or stats_h <= 10:
            return

        # stats_h + display_h is fixed for a given window size, so the height
        # budget is independent of the current font sizes (no oscillation).
        target_display = max(150.0, win_h / 3.0)
        max_stats_h = (max(70, int(stats_h + display_h - target_display - 8))
                       if display_h > 10 else stats_h)

        # Compact altitude profile directly to the right of POWER/DIST/SPEED.
        profile_w = min(300, max(150, int(stats_w * 0.22))) if stats_w >= 700 else 0
        live_budget = stats_w - 20 - (profile_w + 10 if profile_w else 0) - 8
        live_size = self._choose_font_size(
            live_font, [live_label.cget("text")], live_budget, 28, 8
        )
        hr_budget = stats_w - 28
        hr_size = self._choose_font_size(
            hr_font, [hr_label.cget("text"), cad_label.cget("text")],
            hr_budget, 22, 8,
        )
        hr_size = min(hr_size, live_size + 2)
        if int(hr_font.cget("size")) != hr_size:
            hr_font.configure(size=hr_size)

        # Route / progress: exactly two compact rows, fitted to the panel width.
        full_info = getattr(self, "_gpx_info_text", info_label.cget("text"))
        lines = full_info.splitlines()[:2]
        while len(lines) < 2:
            lines.append("")
        info_size = self._choose_font_size(info_font, lines, stats_w - 28, 9, 7)
        lines = [self._elide_to_width(info_font, ln, stats_w - 28) for ln in lines]
        info_text = "\n".join(lines)
        if str(info_label.cget("text")) != info_text:
            info_label.config(text=info_text)

        # Step down lower-panel fonts / profile height until the map panes are
        # at least one third of the application window height.
        fixed_h = 40  # title, row paddings, border
        profile_h = 64

        def needed_h() -> int:
            return (fixed_h + 2 * info_font.metrics("linespace")
                    + hr_font.metrics("linespace")
                    + max(live_font.metrics("linespace"), profile_h))

        while needed_h() > max_stats_h and (
            live_size > 9 or hr_size > 8 or info_size > 7 or profile_h > 34
        ):
            if live_size > 9:
                live_size -= 2
                live_font.configure(size=live_size)
            elif hr_size > 8:
                hr_size -= 2
                hr_font.configure(size=hr_size)
            elif info_size > 7:
                info_size -= 1
                info_font.configure(size=info_size)
            elif profile_h > 34:
                profile_h -= 8

        if self._mini_profile_width != profile_w:
            self._mini_profile_width = profile_w
            if profile_w <= 0:
                mini.grid_remove()
            else:
                mini.grid()
                mini.config(width=profile_w)
        if self._mini_profile_height != profile_h:
            self._mini_profile_height = profile_h
            mini.config(height=profile_h)

    def _redraw_gpx_route(self) -> None:
        self._draw_gpx_route()
        self.after(1000, self._redraw_gpx_route)

    def _draw_gpx_route(self) -> None:
        canvas = getattr(self, "gpx_canvas", None)
        if canvas is not None:
            self._draw_gpx_route_on(canvas, compact=False)
        mini = getattr(self, "gpx_mini_profile", None)
        if mini is not None and mini.winfo_ismapped():
            self._draw_gpx_route_on(mini, compact=True)

    def _draw_gpx_route_on(self, canvas, compact: bool = False) -> None:
        if compact:
            w = max(160, canvas.winfo_width())
            h = max(70, canvas.winfo_height())
            left, right, top, bottom = 36, 8, 12, 16
            grid_n = 3
            grid_font = ("DejaVu Sans", 7)
            label_font = ("DejaVu Sans", 8, "bold")
        else:
            w = max(300, canvas.winfo_width())
            h = max(180, canvas.winfo_height())
            left, right, top, bottom = 50, 20, 20, 30
            grid_n = 5
            grid_font = ("DejaVu Sans", 8)
            label_font = ("DejaVu Sans", 9, "bold")
        canvas.delete("all")
        pw = max(10, w - left - right)
        ph = max(10, h - top - bottom)

        route = self.gpx_route
        if route is None or not route.points:
            canvas.create_text(
                w / 2, h / 2,
                text="Load GPX for altitude" if compact else "Load a GPX file to see the altitude profile",
                fill=MUTED, font=("DejaVu Sans", 8 if compact else 11),
            )
            return

        min_ele = route.min_ele
        max_ele = route.max_ele
        if abs(max_ele - min_ele) < 5:
            min_ele -= 5
            max_ele += 5
        total = max(1.0, route.total_distance_m)

        def x_of(d):
            return left + (d / total) * pw
        def y_of(ele):
            return top + (1.0 - (ele - min_ele) / (max_ele - min_ele)) * ph

        # grid
        for i in range(grid_n):
            frac = i / (grid_n - 1)
            y = top + ph * frac
            canvas.create_line(left, y, w - right, y, fill=BORDER)
            ele = max_ele - (max_ele - min_ele) * frac
            canvas.create_text(left - 5, y, text=f"{ele:.0f}", anchor="e", fill=MUTED, font=grid_font)
            x = left + pw * frac
            canvas.create_line(x, top, x, h - bottom, fill=BORDER)
            d = total * frac / 1000.0
            canvas.create_text(x, h - 9, text=f"{d:.1f}km", fill=MUTED, font=grid_font)

        # profile polyline + fill
        coords = []
        for p in route.points:
            coords.extend((x_of(p.distance_m), y_of(p.ele)))
        if len(coords) >= 4:
            fill_coords = [coords[0], h - bottom] + coords + [coords[-2], h - bottom]
            canvas.create_polygon(*fill_coords, fill="#22384a", outline="")
            canvas.create_line(*coords, fill=CYAN, width=2, smooth=False)

        # current position
        cur = route.point_at_distance(self.gpx_distance_m)
        if cur is not None:
            x = x_of(cur.distance_m)
            y = y_of(cur.ele)
            canvas.create_line(x, top, x, h - bottom, fill=RED, width=2)
            r = 4 if compact else 5
            canvas.create_oval(x - r, y - r, x + r, y + r, fill=RED, outline=FG)
            if compact:
                txt = f"{cur.ele:.0f}m {cur.grade_pct:+.1f}% {self.gpx_distance_m/1000:.2f}km"
                canvas.create_text(
                    max(4, min(w - 120, x + 6)), top + 2,
                    text=txt, anchor="w", fill=FG, font=label_font,
                )
            else:
                canvas.create_text(
                    min(w - 120, x + 8), top + 12,
                    text=f"{cur.ele:.0f} m  {cur.grade_pct:+.1f}%  {self.gpx_distance_m/1000:.2f} km",
                    anchor="w", fill=FG, font=label_font,
                )

        if not compact:
            canvas.create_text(w - 16, h - 10, text="distance", anchor="e", fill=MUTED, font=grid_font)
            canvas.create_text(8, 10, text="m", anchor="w", fill=MUTED, font=grid_font)

    # ------------------------------------------------------------------- MAP
    def _gpx_bounds(self):
        route = self.gpx_route
        if route is None:
            return None
        return bounds_for_points(((p.lat, p.lon) for p in route.points), margin=0.08)

    def _selected_map_zoom(self, bounds, width_px: int, height_px: int) -> int:
        choice = (self.gpx_zoom_combo.get() if hasattr(self, "gpx_zoom_combo") else "auto").strip().lower()
        if choice != "auto":
            try:
                z = int(choice)
                return max(2, min(17, z))
            except Exception:
                pass
        return choose_zoom(bounds, width_px, height_px, pad_px=40)

    def _current_gpx_position(self):
        """Return the current position on the loaded GPX route, if any."""
        route = self.gpx_route
        if route is None or not route.points:
            return None
        try:
            return route.point_at_distance(self.gpx_distance_m)
        except Exception:
            return None

    def _on_center_map_toggled(self) -> None:
        """Save the setting and center immediately when re-enabled."""
        self._save_gpx_autoload_setting()
        if bool(getattr(self, "gpx_center_map_var", None) and self.gpx_center_map_var.get()):
            self._maybe_center_map_on_position(self._current_gpx_position(), force=True)
            self._draw_gpx_map()
            if self._free_roam_tab_selected():
                # Re-center on the red crosshair position (live ride position,
                # or the selected starting point before a ride starts).
                pos = self._free_roam_crosshair_position()
                if pos is not None:
                    self._maybe_center_free_roam_on_position(pos, force=True)
                    self._draw_free_roam_map(force_full=True)

    def _maybe_center_map_on_position(self, point, force: bool = False) -> None:
        """Recenter the OSM view when the rider drifts >10% off center.

        Only active while a route/virtual ride is actually running and the
        "Center map" checkbox is enabled.  The threshold is measured against
        the current visible canvas size, not the whole GPX route.  ``force``
        is used when the checkbox is re-enabled: it centers on the current
        position immediately, even while paused or between ride updates.
        """
        if point is None:
            return
        if not bool(getattr(self, "gpx_center_map_var", None) and self.gpx_center_map_var.get()):
            return
        if not force:
            if not getattr(self, "gpx_running", False):
                return
            if getattr(self, "gpx_paused", False):
                return
        view = getattr(self, "_map_view", None)
        if not view:
            if force:
                self.gpx_map_center = (point.lat, point.lon)
                self._map_render_key = None
            return
        try:
            zoom = int(view["zoom"])
            w = float(view["width"])
            h = float(view["height"])
            view_min_px = float(view["view_min_px"])
            view_min_py = float(view["view_min_py"])
        except Exception:
            return
        if w <= 0 or h <= 0:
            return

        if not force and not is_off_center(
            point.lat, point.lon, zoom,
            view_min_px, view_min_py, w, h, threshold=0.10,
        ):
            return
        px, py = latlon_to_pixel(point.lat, point.lon, zoom)

        # Convert back to a center lat/lon, wrapping longitude like the
        # pan/zoom handlers do.
        n = 2 ** zoom
        center_px = px % (n * TILE_SIZE)
        center_py = max(0.0, min((n * TILE_SIZE) - 1.0, py))
        self.gpx_map_center = tile_to_latlon(
            center_px / TILE_SIZE, center_py / TILE_SIZE, zoom
        )
        self._map_render_key = None

    def _on_map_zoom_changed(self, _event=None) -> None:
        choice = (self.gpx_zoom_combo.get() if hasattr(self, "gpx_zoom_combo") else "auto").strip().lower()
        self.gpx_map_auto_zoom = (choice == "auto")
        self._map_render_key = None
        self._draw_gpx_map()

    def _reload_gpx_map(self) -> None:
        """Force a full map redraw and re-center on the GPX route."""
        self._map_render_key = None
        self._map_photo_cache.clear()
        self._map_tile_missing.clear()
        # Recenter on route for the "full map area" view; keep selected zoom.
        self.gpx_map_center = None
        self._draw_gpx_map(force_full=True)
        self._log("Map reloaded/recentered for current view.", "ok")

    def _open_map_cache_folder(self) -> None:
        folder = os.path.expanduser(self.gpx_map_cache_var.get().strip() or default_cache_dir())
        try:
            os.makedirs(folder, exist_ok=True)
            subprocess.Popen(["xdg-open", folder])
        except Exception as exc:
            messagebox.showerror("Could not open folder", str(exc))

    def _visible_map_bounds(self):
        """Return (view_bounds, zoom, cache_dir) for the currently visible OSM view."""
        bounds = self._gpx_bounds()
        if bounds is None:
            return None
        canvas = getattr(self, "gpx_map_canvas", None)
        w = max(320, int(canvas.winfo_width())) if canvas else 900
        h = max(220, int(canvas.winfo_height())) if canvas else 500
        zoom = self._selected_map_zoom(bounds, w, h)
        center = self.gpx_map_center or ((bounds[0] + bounds[2]) / 2.0, (bounds[1] + bounds[3]) / 2.0)
        view_bounds = bounds_for_center_view(center[0], center[1], w, h, zoom)
        cache_dir = os.path.expanduser(self.gpx_map_cache_var.get().strip() or default_cache_dir())
        return view_bounds, zoom, cache_dir

    def _tile_is_cached(self, cache_dir: str, zoom: int, x: int, y: int) -> bool:
        path = tile_path(cache_dir, "opentopomap", zoom, x, y)
        try:
            return os.path.exists(path) and os.path.getsize(path) > 0
        except OSError:
            return False

    def _download_gpx_map(self) -> None:
        if self.gpx_route is None or not self.gpx_route.points:
            messagebox.showwarning("No GPX", "Load a GPX track first.")
            return
        params = self._visible_map_bounds()
        if params is None:
            messagebox.showwarning("No GPX", "The loaded GPX track has no points.")
            return
        view_bounds, zoom, cache_dir = params
        self.gpx_map_cache_var.set(cache_dir)
        try:
            needed = tiles_for_bounds(view_bounds, zoom, padding_tiles=1)
        except Exception as exc:
            messagebox.showerror("Map download", str(exc))
            return
        if len(needed) > 500:
            if not messagebox.askokcancel(
                "Many tiles",
                f"This will download up to {len(needed)} tiles at zoom {zoom} (full visible map area). "
                "This may take a while and uses OpenTopoMap bandwidth.\n\nContinue?",
            ):
                return
        self._start_tile_download(view_bounds, zoom, cache_dir, needed=len(needed), auto=False)

    def _start_tile_download(self, view_bounds, zoom: int, cache_dir: str,
                             needed: int, auto: bool) -> None:
        if self._tile_download_inflight:
            return
        self._tile_download_inflight = True
        if auto:
            self.gpx_map_status_var.set(f"Auto-downloading {needed} missing map tiles (zoom {zoom})...")
        else:
            self.gpx_map_status_var.set(f"Downloading {needed} map tiles (zoom {zoom}, full view)...")

        def worker():
            try:
                result = download_tiles(view_bounds, zoom, cache_dir=cache_dir, max_tiles=800)
                if auto:
                    msg = (
                        f"Auto tiles (zoom {zoom}): {result.downloaded} downloaded, "
                        f"{result.cached} cached, {result.failed} failed."
                    )
                else:
                    msg = (
                        f"Map ready (zoom {zoom}): {result.downloaded} downloaded, "
                        f"{result.cached} cached, {result.failed} failed. Cache: {cache_dir}"
                    )
                self._tile_download_queue.put(("done", auto, msg, result.downloaded, result.failed))
            except Exception as exc:
                self._tile_download_queue.put(("done", auto, f"Map download failed: {exc}", 0, 1))

        threading.Thread(target=worker, name="MapDownload", daemon=True).start()

    def _poll_tile_download_queue(self) -> None:
        """Apply completed tile downloads on the Tk main thread."""
        try:
            while True:
                kind, auto, msg, downloaded, failed = self._tile_download_queue.get_nowait()
                if kind != "done":
                    continue
                self._tile_download_inflight = False
                self._last_auto_tile_download_time = time.monotonic()
                self.gpx_map_status_var.set(msg)
                if downloaded or failed or not auto:
                    self._log(msg, "ok" if failed == 0 else "error")
                if downloaded:
                    self._map_render_key = None
                    self._fr_map_render_key = None
                    self._map_photo_cache.clear()
                    self._map_tile_missing.clear()
                    self._draw_gpx_map()
                    self._draw_free_roam_map()
        except queue.Empty:
            pass
        finally:
            try:
                self.after(100, self._poll_tile_download_queue)
            except Exception:
                pass

    def _maybe_auto_download_tiles(self) -> None:
        """Fetch missing tiles for the current visible view every N seconds."""
        interval_s = self._auto_tile_download_s()
        if interval_s <= 0 or self._tile_download_inflight:
            return
        now = time.monotonic()
        if now - self._last_auto_tile_download_time < interval_s:
            return
        if self._free_roam_tab_selected():
            fr_params = self._free_roam_map_params()
            if fr_params is None:
                return
            view_bounds, zoom, cache_dir = fr_params[:3]
        else:
            canvas = getattr(self, "gpx_map_canvas", None)
            if canvas is None or not canvas.winfo_ismapped():
                return
            params = self._visible_map_bounds()
            if params is None:
                return
            view_bounds, zoom, cache_dir = params
        try:
            tiles = tiles_for_bounds(view_bounds, zoom, padding_tiles=1)
        except Exception:
            return
        missing = sum(1 for x, y in tiles if not self._tile_is_cached(cache_dir, zoom, x, y))
        if missing == 0:
            self._last_auto_tile_download_time = now
            return
        self._start_tile_download(view_bounds, zoom, cache_dir, needed=missing, auto=True)

    def _map_refresh_interval_ms(self) -> int:
        return max(100, int(round(1000.0 / self._map_refresh_hz())))

    def _schedule_gpx_map_redraw(self, delay_ms: Optional[int] = None) -> None:
        after_id = getattr(self, "_map_redraw_after_id", None)
        if after_id:
            try:
                self.after_cancel(after_id)
            except Exception:
                pass
        self._map_redraw_after_id = self.after(
            self._map_refresh_interval_ms() if delay_ms is None else delay_ms,
            self._redraw_gpx_map,
        )

    def _on_map_refresh_changed(self, _event=None) -> None:
        self._save_gpx_autoload_setting()
        self._schedule_gpx_map_redraw()

    def _on_mapillary_refresh_changed(self, _event=None) -> None:
        for pane in self._mapillary_state:
            self._mly_state(pane)["last_auto"] = 0.0
        self._save_gpx_autoload_setting()

    def _on_auto_tile_download_changed(self, _event=None) -> None:
        self.gpx_auto_tile_download_var.set(self._auto_tile_download_s())
        self._last_auto_tile_download_time = 0.0
        self._save_gpx_autoload_setting()

    def _redraw_gpx_map(self) -> None:
        # lightweight periodic redraw at the selected OSM refresh rate (1-10 Hz);
        # heavy tile redraw is keyed so cached tiles are not re-decoded needlessly
        self._map_redraw_after_id = None
        self._refresh_gpx_live_values()
        self._draw_gpx_map()
        self._draw_free_roam_map()
        self._maybe_auto_download_tiles()
        self._schedule_gpx_map_redraw()

    def _draw_map_tiles(self, canvas, zoom: int, view_min_px: float, view_min_py: float,
                        w: int, h: int, cache_dir: str, scale: float = 1.0) -> tuple[int, int]:
        """Paint all cached OpenTopoMap tiles covering the visible canvas area."""
        view_max_px = view_min_px + w / scale
        view_max_py = view_min_py + h / scale
        tx_min = int(math.floor(view_min_px / TILE_SIZE))
        tx_max = int(math.floor(view_max_px / TILE_SIZE))
        ty_min = int(math.floor(view_min_py / TILE_SIZE))
        ty_max = int(math.floor(view_max_py / TILE_SIZE))
        missing = 0
        drawn = 0
        n = 2 ** zoom
        for tx in range(tx_min, tx_max + 1):
            tx_wrapped = tx % n
            for ty in range(ty_min, ty_max + 1):
                if ty < 0 or ty >= n:
                    continue
                key = (zoom, tx_wrapped, ty)
                path = tile_path(cache_dir, "opentopomap", zoom, tx_wrapped, ty)
                img = self._map_photo_cache.get(key)
                if img is None and os.path.exists(path) and key not in self._map_tile_missing:
                    try:
                        img = tk.PhotoImage(file=path)
                        self._map_photo_cache[key] = img
                    except Exception:
                        # Tk can't decode this PNG in some builds; mark missing
                        self._map_tile_missing.add(key)
                        img = None
                x0 = (tx * TILE_SIZE - view_min_px) * scale
                y0 = (ty * TILE_SIZE - view_min_py) * scale
                x1t = x0 + TILE_SIZE * scale
                y1t = y0 + TILE_SIZE * scale
                if img is None:
                    missing += 1
                    canvas.create_rectangle(x0, y0, x1t, y1t, outline="#c8d4c0", fill="#e7efe2")
                    continue
                # Snap to integer pixels to avoid 1px seams between tiles.
                canvas.create_image(int(round(x0)), int(round(y0)), image=img, anchor="nw")
                drawn += 1
        return drawn, missing

    def _draw_gpx_map(self, force_full: bool = False) -> None:
        canvas = getattr(self, "gpx_map_canvas", None)
        if canvas is None:
            return
        w = max(320, int(canvas.winfo_width()))
        h = max(220, int(canvas.winfo_height()))
        route = self.gpx_route
        if route is None or not route.points:
            canvas.delete("all")
            canvas.create_rectangle(0, 0, w, h, fill="#dfe8d8", outline="")
            canvas.create_text(w / 2, h / 2, text="Load a GPX file to show the map", fill="#445",
                               font=("DejaVu Sans", 11))
            return

        bounds = self._gpx_bounds()
        if bounds is None:
            return
        zoom = self._selected_map_zoom(bounds, w, h)
        self.gpx_map_zoom = zoom
        # Center defaults to route center; user can pan/zoom afterwards.
        if self.gpx_map_center is None:
            self.gpx_map_center = ((bounds[0] + bounds[2]) / 2.0, (bounds[1] + bounds[3]) / 2.0)
        center_lat, center_lon = self.gpx_map_center
        # Native tile scale (1:1) to avoid seams in Tk PhotoImage rendering.
        scale = 1.0
        cx_px, cy_px = latlon_to_pixel(center_lat, center_lon, zoom)
        view_min_px = cx_px - w / 2.0
        view_max_px = cx_px + w / 2.0
        view_min_py = cy_px - h / 2.0
        view_max_py = cy_px + h / 2.0
        self._map_view = {
            "zoom": float(zoom),
            "view_min_px": float(view_min_px),
            "view_min_py": float(view_min_py),
            "width": float(w),
            "height": float(h),
        }

        def to_canvas(lat, lon):
            px, py = latlon_to_pixel(lat, lon, zoom)
            return (px - view_min_px), (py - view_min_py)

        gpx_color = self.gpx_route_color_var.get().strip() or DEFAULT_GPX_ROUTE_COLOR
        render_key = (zoom, w, h, round(view_min_px, 2), round(view_min_py, 2),
                      round(scale, 6), len(route.points), gpx_color)
        if force_full or render_key != self._map_render_key:
            canvas.delete("all")
            canvas.create_rectangle(0, 0, w, h, fill="#dfe8d8", outline="")
            cache_dir = os.path.expanduser(self.gpx_map_cache_var.get().strip() or default_cache_dir())
            drawn, missing = self._draw_map_tiles(
                canvas, zoom, view_min_px, view_min_py, w, h, cache_dir, scale=scale
            )

            # route line
            coords = []
            step = max(1, len(route.points) // 1500)
            for p in route.points[::step]:
                x, y = to_canvas(p.lat, p.lon)
                coords.extend((x, y))
            p_last = route.points[-1]
            x, y = to_canvas(p_last.lat, p_last.lon)
            if len(coords) >= 2 and (coords[-2] != x or coords[-1] != y):
                coords.extend((x, y))
            if len(coords) >= 4:
                canvas.create_line(*coords, fill="#0e2438", width=6, smooth=False)
                canvas.create_line(*coords, fill=gpx_color, width=3, smooth=False)

            # start/end
            spt = route.points[0]
            ept = route.points[-1]
            sx, sy = to_canvas(spt.lat, spt.lon)
            ex, ey = to_canvas(ept.lat, ept.lon)
            canvas.create_oval(sx - 5, sy - 5, sx + 5, sy + 5, fill="#3ddc84", outline="#0b2")
            canvas.create_text(sx + 8, sy - 8, text="Start", anchor="sw", fill="#134", font=("DejaVu Sans", 8, "bold"))
            canvas.create_oval(ex - 5, ey - 5, ex + 5, ey + 5, fill="#ffcc00", outline="#a60")
            canvas.create_text(ex + 8, ey - 8, text="End", anchor="sw", fill="#432", font=("DejaVu Sans", 8, "bold"))

            # attribution
            canvas.create_rectangle(6, h - 24, 430, h - 6, fill="#f4f4f0", outline="#bbb")
            canvas.create_text(10, h - 15, anchor="w",
                               text="Map: © OpenStreetMap contributors, style © OpenTopoMap (CC-BY-SA)",
                               fill="#333", font=("DejaVu Sans", 8))

            self._map_render_key = render_key
            self._map_drawn_tiles = drawn
            self._map_missing_tiles = missing
            status = f"Map zoom {zoom}: {drawn} tiles shown, {missing} missing (full view)."
            if missing:
                status += " Click 'Download map section' to cache missing tiles."
            cur_status = self.gpx_map_status_var.get()
            if not cur_status.lower().startswith(("downloading", "auto-downloading")):
                self.gpx_map_status_var.set(status)

        # live marker: draw on top each time by removing old marker items
        canvas.delete("gpx_marker")
        cur = route.point_at_distance(self.gpx_distance_m)
        if cur is not None:
            x, y = to_canvas(cur.lat, cur.lon)
            canvas.create_line(x - 10, y, x + 10, y, fill=RED, width=2, tags="gpx_marker")
            canvas.create_line(x, y - 10, x, y + 10, fill=RED, width=2, tags="gpx_marker")
            canvas.create_oval(x - 7, y - 7, x + 7, y + 7, outline=RED, width=2, tags="gpx_marker")
            canvas.create_oval(x - 3, y - 3, x + 3, y + 3, fill=RED, outline="white", tags="gpx_marker")
            label = f"{self.gpx_distance_m/1000:.2f} km  {cur.ele:.0f} m  {cur.grade_pct:+.1f}%"
            canvas.create_rectangle(x + 8, y - 20, x + 8 + 8 * len(label), y - 4, fill="#111827", outline="", tags="gpx_marker")
            canvas.create_text(x + 10, y - 12, text=label, anchor="w", fill="white",
                               font=("DejaVu Sans", 8, "bold"), tags="gpx_marker")

    def _on_map_press(self, event) -> None:
        self._gpx_map_drag_last = (int(event.x), int(event.y))
        try:
            self.gpx_map_canvas.focus_set()
            self.gpx_map_canvas.configure(cursor="fleur")
        except Exception:
            pass

    def _on_map_drag(self, event) -> None:
        if self._gpx_map_drag_last is None or self.gpx_map_center is None:
            return
        last_x, last_y = self._gpx_map_drag_last
        dx = int(event.x) - last_x
        dy = int(event.y) - last_y
        if dx == 0 and dy == 0:
            return
        self._gpx_map_drag_last = (int(event.x), int(event.y))
        zoom = int(getattr(self, "gpx_map_zoom", 13))
        center_lat, center_lon = self.gpx_map_center
        cx_px, cy_px = latlon_to_pixel(center_lat, center_lon, zoom)
        # Drag map: move view opposite to cursor movement.
        new_cx = cx_px - dx
        new_cy = cy_px - dy
        n = 2 ** zoom
        new_cx = new_cx % (n * TILE_SIZE)
        new_cy = max(0.0, min((n * TILE_SIZE) - 1.0, new_cy))
        new_lat, new_lon = tile_to_latlon(new_cx / TILE_SIZE, new_cy / TILE_SIZE, zoom)
        self.gpx_map_center = (new_lat, new_lon)
        self._map_render_key = None
        self._draw_gpx_map(force_full=True)

    def _on_map_release(self, _event=None) -> None:
        self._gpx_map_drag_last = None
        try:
            self.gpx_map_canvas.configure(cursor="")
        except Exception:
            pass

    def _on_map_mousewheel(self, event) -> None:
        if self.gpx_route is None:
            return
        # Determine zoom direction (Linux uses Button-4/5, others use delta)
        delta = 0
        if hasattr(event, "num") and event.num in (4, 5):
            delta = 1 if event.num == 4 else -1
        elif hasattr(event, "delta"):
            try:
                d = int(event.delta)
            except Exception:
                d = 0
            if d != 0:
                delta = 1 if d > 0 else -1
        if delta == 0:
            return

        old_zoom = int(getattr(self, "gpx_map_zoom", 13))
        new_zoom = max(2, min(17, old_zoom + delta))
        if new_zoom == old_zoom:
            return

        canvas = getattr(self, "gpx_map_canvas", None)
        if canvas is None:
            return
        w = max(320, int(canvas.winfo_width()))
        h = max(220, int(canvas.winfo_height()))
        # Keep point under cursor fixed while zooming.
        if self.gpx_map_center is None:
            b = self._gpx_bounds()
            if b:
                self.gpx_map_center = ((b[0] + b[2]) / 2.0, (b[1] + b[3]) / 2.0)
        if self.gpx_map_center is None:
            return
        center_lat, center_lon = self.gpx_map_center
        cx_px, cy_px = latlon_to_pixel(center_lat, center_lon, old_zoom)
        view_min_px = cx_px - w / 2.0
        view_min_py = cy_px - h / 2.0
        mouse_world_x = view_min_px + float(getattr(event, "x", w / 2))
        mouse_world_y = view_min_py + float(getattr(event, "y", h / 2))
        mouse_lat, mouse_lon = tile_to_latlon(mouse_world_x / TILE_SIZE, mouse_world_y / TILE_SIZE, old_zoom)

        # Recompute center so same lat/lon stays under cursor at new zoom.
        mouse_new_px, mouse_new_py = latlon_to_pixel(mouse_lat, mouse_lon, new_zoom)
        new_cx = mouse_new_px - (float(getattr(event, "x", w / 2)) - w / 2.0)
        new_cy = mouse_new_py - (float(getattr(event, "y", h / 2)) - h / 2.0)
        n = 2 ** new_zoom
        new_cx = new_cx % (n * TILE_SIZE)
        new_cy = max(0.0, min((n * TILE_SIZE) - 1.0, new_cy))
        new_center_lat, new_center_lon = tile_to_latlon(new_cx / TILE_SIZE, new_cy / TILE_SIZE, new_zoom)

        self.gpx_map_center = (new_center_lat, new_center_lon)
        self.gpx_map_zoom = new_zoom
        self.gpx_map_auto_zoom = False
        if hasattr(self, "gpx_zoom_combo"):
            self.gpx_zoom_combo.set(str(new_zoom))
        self._map_render_key = None
        self._draw_gpx_map(force_full=True)

    def _on_map_right_click(self, event) -> None:
        if self.gpx_route is None:
            return
        self._map_context_menu_xy = (int(event.x), int(event.y))
        try:
            self.gpx_map_menu.tk_popup(int(event.x_root), int(event.y_root))
        finally:
            try:
                self.gpx_map_menu.grab_release()
            except Exception:
                pass

    def _map_canvas_to_latlon(self, x: int, y: int):
        view = getattr(self, "_map_view", None)
        if not view:
            return None
        zoom = int(view["zoom"])
        px = float(view["view_min_px"]) + float(x)
        py = float(view["view_min_py"]) + float(y)
        return tile_to_latlon(px / TILE_SIZE, py / TILE_SIZE, zoom)

    def _nearest_gpx_point(self, lat: float, lon: float):
        route = self.gpx_route
        if route is None or not route.points:
            return None
        best = None
        best_d = None
        coslat = math.cos(math.radians(lat))
        for p in route.points:
            dx = (p.lon - lon) * coslat
            dy = (p.lat - lat)
            d = dx * dx + dy * dy
            if best_d is None or d < best_d:
                best_d = d
                best = p
        return best

    def _set_gpx_start_distance_m(self, distance_m: float, log: bool = True) -> None:
        route = self.gpx_route
        if route is None:
            return
        distance_m = max(0.0, min(route.total_distance_m, float(distance_m)))
        self.gpx_distance_m = distance_m
        self.gpx_distance_offset_var.set(round(distance_m / 1000.0, 3))
        if self.gpx_running:
            if self.virtual_mode:
                self.gpx_start_distance_km = 0.0
                self._virtual_submit(
                    "set_position", distance_m, bool(self.gpx_reverse_var.get())
                )
            else:
                cur_dist = self.last_data.distance_km if self.last_data else 0.0
                self.gpx_start_distance_km = float(cur_dist)
                self._apply_gpx_target(force=True)
            self.gpx_start_route_m = distance_m
        else:
            self.gpx_start_route_m = distance_m
        point = route.point_at_distance(distance_m)
        self._refresh_gpx_info(point)
        self._redraw_gpx_route()
        self._draw_gpx_map(force_full=True)
        self._sync_free_roam_coords_from_gpx()
        self._mly_reset("gpx")
        self._maybe_update_mapillary(point, force=True)
        if log:
            self._log(f"GPX start/current point set to {distance_m/1000:.3f} km.", "ok")

    def _set_gpx_start_from_map_click(self) -> None:
        if self.gpx_route is None or not self._map_context_menu_xy:
            return
        x, y = self._map_context_menu_xy
        ll = self._map_canvas_to_latlon(x, y)
        if not ll:
            return
        lat, lon = ll
        point = self._nearest_gpx_point(lat, lon)
        if point is None:
            return
        self._set_gpx_start_distance_m(point.distance_m, log=True)

    def _reverse_gpx_direction(self) -> None:
        if self.gpx_route is None:
            return
        current = float(self.gpx_distance_m)
        self.gpx_reverse_var.set(not bool(self.gpx_reverse_var.get()))
        new_reverse = bool(self.gpx_reverse_var.get())
        if self.gpx_running:
            if self.virtual_mode:
                self.gpx_start_distance_km = 0.0
                self._virtual_submit("set_position", current, new_reverse)
            else:
                cur_dist = self.last_data.distance_km if self.last_data else 0.0
                self.gpx_start_distance_km = float(cur_dist)
                self._apply_gpx_target(force=True)
            self.gpx_start_route_m = current
        else:
            self.gpx_start_route_m = current
        direction = "reverse" if self.gpx_reverse_var.get() else "forward"
        state = "Running" if self.gpx_running else "Ready"
        if self.gpx_running and self.gpx_paused:
            state = "Paused"
        self.gpx_status_var.set(f"{state} ({direction})")
        if self.virtual_ride_active:
            self.virtual_ride_status_var.set(f"Virtual ride {state.lower()} ({direction})")
        self._log(f"GPX direction set to {direction}.", "ok")
        self._refresh_gpx_info()
        self._redraw_gpx_route()
        self._draw_gpx_map(force_full=True)
        self._sync_free_roam_coords_from_gpx()
        self._mly_reset("gpx")
        self._maybe_update_mapillary(force=True)

    # ---------------------------------------------------------------- Mapillary
    def _mly_state(self, pane: str) -> dict:
        return self._mapillary_state.setdefault(
            pane, {"key": None, "inflight": False, "gen": 0,
                   "last_auto": 0.0, "image_path": None,
                   "base_photo": None, "meta": None, "how": ""}
        )

    def _mly_reset(self, pane: str) -> None:
        """Invalidate a pane's in-flight Mapillary fetch and rate-limit state."""
        st = self._mly_state(pane)
        st["key"] = None
        st["gen"] += 1
        st["inflight"] = False
        st["last_auto"] = 0.0

    @staticmethod
    def _mly_label_for(root, pane: str):
        return getattr(
            root, "fr_mapillary_image_label" if pane == "free_roam" else "mapillary_image_label",
            None,
        )

    def _mly_status_var(self, pane: str):
        return getattr(
            self, "fr_mapillary_status_var" if pane == "free_roam" else "mapillary_status_var",
            None,
        )

    def _mapillary_target_box(self, pane: str) -> tuple[int, int]:
        """Pixel box available for the Mapillary image in the selected pane."""
        label = self._mly_label_for(self, pane)
        w = h = 0
        if label is not None:
            try:
                w, h = label.winfo_width(), label.winfo_height()
            except Exception:
                w = h = 0
        if w <= 20 or h <= 20:
            win_w = max(640, int(self.winfo_width() or 1000))
            win_h = max(480, int(self.winfo_height() or 700))
            w = max(240, int((win_w - 360) * 0.46))
            h = max(180, int(win_h * 0.40))
        return max(120, min(1400, w)), max(90, min(1000, h))

    @staticmethod
    def _prepare_mapillary_bytes(data: bytes, box_w: int, box_h: int) -> tuple[Optional[bytes], str]:
        """Decode + downscale a JPEG in a worker thread (never on the Tk thread)."""
        try:
            from PIL import Image  # optional
            with Image.open(io.BytesIO(data)) as im:
                im = im.convert("RGB")
                scale = min(box_w / max(1, im.width), box_h / max(1, im.height), 1.0)
                if scale < 0.995:
                    nw = max(1, int(round(im.width * scale)))
                    nh = max(1, int(round(im.height * scale)))
                    resample = getattr(getattr(Image, "Resampling", Image), "LANCZOS", Image.BILINEAR)
                    im = im.resize((nw, nh), resample)
                out = io.BytesIO()
                im.save(out, format="PNG")
                return out.getvalue(), "Pillow"
        except ImportError:
            pass
        except Exception:
            pass
        return jpeg_to_tk_compatible_bytes(data)

    def _save_mapillary_settings(self) -> None:
        try:
            radius = max(10, min(500, int(self.mapillary_radius_var.get())))
        except Exception:
            radius = 60
        self.mapillary_radius_var.set(radius)
        token = self.mapillary_token_var.get().strip()
        try:
            update_settings({
                "mapillary": {
                    "access_token": token,
                    "radius_m": radius,
                    "auto_fetch": bool(self.mapillary_auto_var.get()),
                }
            })
            self.mapillary_status_var.set("Mapillary settings saved (token stored in config).")
            self._mly_reset("gpx")
            self._mly_reset("free_roam")
            # After token/config is set, fetch for the active positions (both
            # panes have independent fetch state, so neither cancels the other).
            if token:
                if self.gpx_route is not None:
                    self._maybe_update_mapillary(force=True, pane="gpx")
                if self._free_roam_position() is not None:
                    self._maybe_update_mapillary(force=True, pane="free_roam")
                elif self.fr_mapillary_status_var is not None:
                    self.fr_mapillary_status_var.set(
                        "Mapillary: load an OSM area and start a ride to fetch live imagery."
                    )
        except Exception as exc:
            self.mapillary_status_var.set(f"Could not save Mapillary settings: {exc}")

    def _force_fetch_mapillary(self) -> None:
        self._mly_reset("gpx")
        self._maybe_update_mapillary(force=True, pane="gpx")

    def _force_fetch_free_roam_mapillary(self) -> None:
        self._mly_reset("free_roam")
        self._maybe_update_mapillary(force=True, pane="free_roam")

    def _maybe_update_mapillary(self, point=None, force: bool = False,
                                pane: str = "gpx") -> None:
        is_fr = pane == "free_roam"
        status_var = self._mly_status_var(pane)
        if status_var is None:
            return
        if is_fr:
            ride = self.free_roam_ride
            if point is None and ride is not None:
                point = self._free_roam_position()
            if point is None:
                # Before/after a ride: use the Free-Roam start coordinates (or
                # the map center) so imagery is available while browsing.
                coords = self._free_roam_coords_from_ui() or self.free_roam_center
                if coords is not None:
                    point = GpxPoint(lat=float(coords[0]), lon=float(coords[1]), ele=0.0)
            heading = ride.heading_deg() if ride is not None else None
            # Only refresh the pane while the Free-Roam tab is visible: a
            # hidden canvas should not trigger network requests/redraws.
            if not self._free_roam_tab_selected():
                return
        else:
            route = self.gpx_route
            if route is None:
                return
            if point is None:
                point = route.point_at_distance(self.gpx_distance_m)
            heading = self._effective_gpx_heading(point) if point is not None else None
        if point is None:
            status_var.set("Mapillary: no position yet")
            return
        st = self._mly_state(pane)
        if not force:
            if not bool(self.mapillary_auto_var.get()):
                return
            # Mapillary auto-updates run at their own (usually much slower)
            # rate, independent of the OSM position-indicator refresh rate.
            interval_s = 1.0 / self._mapillary_refresh_hz()
            now = time.monotonic()
            if now - st["last_auto"] < interval_s:
                return
        token = get_access_token(self.mapillary_token_var.get())
        if not token:
            msg = ("Mapillary: set an access token (or MAPILLARY_ACCESS_TOKEN env var) "
                   "to fetch live imagery.")
            if status_var.get() != msg:
                status_var.set(msg)
            return

        try:
            radius = max(10, min(500, int(self.mapillary_radius_var.get())))
        except Exception:
            radius = 60

        # Avoid spamming API: fetch when moved enough / heading changed / forced.
        # The bucket is coarser (3 decimals ~ 110 m) so small steps of the live
        # position indicator do not retrigger the image at every refresh tick.
        key = (round(point.lat, 3), round(point.lon, 3),
               None if heading is None else int(heading // 30), radius)
        if not force and key == st["key"]:
            return
        if st["inflight"] and not force:
            return
        # A forced fetch (e.g. corrected token) supersedes any in-flight one;
        # the generation bump below makes the old result stale.  This is
        # tracked per pane, so GPX and Free-Roam never invalidate each other.
        st["key"] = key
        st["last_auto"] = time.monotonic()
        st["inflight"] = True
        st["gen"] += 1
        gen = st["gen"]
        box_w, box_h = self._mapillary_target_box(pane)
        status_var.set(f"Mapillary: fetching image near {point.lat:.5f}, {point.lon:.5f}...")

        def worker():
            # Network, JPEG decoding (ffmpeg/Pillow) and scaling all happen off
            # the Tk main thread so the GUI never freezes during a fetch.
            try:
                data, best = fetch_best_image(
                    point.lat, point.lon,
                    access_token=token,
                    radius_m=radius,
                    limit=20,
                    heading_deg=heading,
                    timeout=15.0,
                )
                meta = {
                    "id": best.id,
                    "lat": best.lat,
                    "lon": best.lon,
                    "compass_angle": best.compass_angle,
                    "captured_at": best.captured_at,
                    "is_pano": best.is_pano,
                    "heading": heading,
                    "url": best.thumb_url,
                }
                saved_path = self._save_mapillary_jpeg(data, str(best.id or ""))
                display, how = self._prepare_mapillary_bytes(data, box_w, box_h)
                self._mapillary_queue.put(
                    ("result", gen, display, meta, heading, pane, how, saved_path)
                )
            except Exception as exc:
                self._mapillary_queue.put(("error", gen, str(exc), pane))

        try:
            threading.Thread(target=worker, name="MapillaryFetch", daemon=True).start()
        except Exception as exc:
            st["inflight"] = False
            self._on_mapillary_error(str(exc), pane)

    def _poll_mapillary_queue(self) -> None:
        """Apply completed Mapillary fetches on the Tk main thread."""
        try:
            while True:
                item = self._mapillary_queue.get_nowait()
                kind = item[0] if item else ""
                gen = item[1] if len(item) > 1 else None
                pane = item[5] if kind == "result" and len(item) > 5 else (
                    item[3] if kind == "error" and len(item) > 3 else "gpx"
                )
                if pane not in ("gpx", "free_roam"):
                    continue
                st = self._mly_state(pane)
                if gen != st["gen"]:
                    continue  # stale result from an older request in this pane
                st["inflight"] = False
                if kind == "result":
                    how = item[6] if len(item) > 6 else ""
                    saved_path = item[7] if len(item) > 7 else None
                    self._on_mapillary_result(item[2], item[3], item[4], None, pane,
                                              how=how, saved_path=saved_path)
                elif kind == "error":
                    self._on_mapillary_error(item[2], pane)
                elif kind == "note":
                    var = self._mly_status_var(pane)
                    if var is not None:
                        var.set(f"Mapillary: {item[2]}")
        except queue.Empty:
            pass
        finally:
            try:
                self.after(100, self._poll_mapillary_queue)
            except Exception:
                pass

    def _on_mapillary_error(self, message: str, pane: str = "gpx") -> None:
        var = self._mly_status_var(pane)
        if var is not None:
            var.set(f"Mapillary fetch failed: {message}")

    def _save_mapillary_jpeg(self, image_bytes: bytes, image_id: str) -> Optional[str]:
        """Keep the fetched JPEG in the app cache so 'Open image' always works."""
        safe_id = "".join(ch for ch in str(image_id or "img") if ch.isalnum() or ch in "-_")[:40] or "img"
        cache_dir = os.path.join(os.path.dirname(default_cache_dir()), "mapillary")
        for directory in (cache_dir, tempfile.gettempdir()):
            path = os.path.join(directory, f"mapillary_{safe_id}.jpg")
            try:
                os.makedirs(directory, exist_ok=True)
                with open(path, "wb") as fh:
                    fh.write(image_bytes)
                return path
            except Exception:
                continue
        return None

    def _jpeg_to_tk_compatible_bytes(self, image_bytes: bytes) -> tuple[Optional[bytes], str]:
        """Return Tk-readable image bytes (PNG/PPM/GIF) and the converter used."""
        return jpeg_to_tk_compatible_bytes(image_bytes)

    def _photo_from_image_bytes(self, image_bytes: bytes) -> tuple[Optional["tk.PhotoImage"], str]:
        # Pass raw bytes (not base64): Tk's PPM/PGM handler reads byte arrays
        # only, while PNG/GIF accept raw bytes as well.
        try:
            return tk.PhotoImage(data=image_bytes), "Tk/JPEG"
        except Exception:
            pass
        converted, how = self._jpeg_to_tk_compatible_bytes(image_bytes)
        if converted is None:
            return None, how
        try:
            return tk.PhotoImage(data=converted), how
        except Exception as exc:
            return None, f"{how}: {exc}"

    @staticmethod
    def _fit_mapillary_photo(photo, box_w: int, box_h: int):
        """Downscale a PhotoImage with integer subsampling so it fits its pane."""
        try:
            pw, ph = photo.width(), photo.height()
        except Exception:
            return photo
        if pw <= 0 or ph <= 0:
            return photo
        scale = min(box_w / pw, box_h / ph, 1.0)
        if scale >= 0.999:
            return photo
        den = max(2, int(math.ceil(1.0 / max(scale, 1e-3))))
        try:
            return photo.subsample(den)
        except Exception:
            return photo

    def _on_mapillary_result(self, image_bytes: Optional[bytes], meta: Optional[dict],
                             heading: Optional[float], note: Optional[str],
                             pane: str = "gpx", how: str = "",
                             saved_path: Optional[str] = None) -> None:
        is_fr = pane == "free_roam"
        status_var = self._mly_status_var(pane)
        label = self._mly_label_for(self, pane)
        photo_attr = "_fr_mapillary_photo" if is_fr else "_mapillary_photo"
        st = self._mly_state(pane)
        if status_var is None:
            return
        if not image_bytes or not meta:
            status_var.set(f"Mapillary: {note or 'no image'}")
            return
        try:
            base = tk.PhotoImage(data=image_bytes)
        except Exception as exc:
            setattr(self, photo_attr, None)
            st["base_photo"] = None
            if label is not None:
                label.config(
                    image="",
                    text=(
                        "Mapillary image fetched, but Tk could not decode it.\n"
                        f"{how or exc}\n"
                        f"Image saved to: {saved_path or '(could not save)'}\n"
                        f"Image ID: {meta.get('id')}"
                    ),
                )
            status_var.set(
                f"Mapillary image found but not renderable: {how or exc} "
                f"id={meta.get('id')}"
            )
            return

        # Reference kept per pane so Tk does not garbage-collect the images.
        st["base_photo"] = base
        st["meta"] = meta
        st["how"] = how
        st["image_path"] = saved_path
        box_w, box_h = self._mapillary_target_box(pane)
        shown = self._fit_mapillary_photo(base, box_w, box_h)
        setattr(self, photo_attr, shown)
        if label is not None:
            label.config(image=shown, text="")

        ang = meta.get("compass_angle")
        hd = meta.get("heading")
        pano = " pano" if meta.get("is_pano") else ""
        if hd is not None:
            status_var.set(
                f"Mapillary{pano} id={meta.get('id')}  compass={ang if ang is not None else '-'}°  "
                f"route heading={hd:.0f}°  ({how})"
            )
        else:
            status_var.set(
                f"Mapillary{pano} id={meta.get('id')}  compass={ang if ang is not None else '-'}°  ({how})"
            )

    def _schedule_mapillary_redisplay(self, pane: str) -> None:
        """Debounced re-fit of the cached Mapillary image when its pane resizes."""
        attr = f"_mly_redisplay_after_{pane}"
        after_id = getattr(self, attr, None)
        if after_id:
            try:
                self.after_cancel(after_id)
            except Exception:
                pass
        try:
            setattr(self, attr, self.after(180, lambda p=pane: self._redisplay_mapillary(p)))
        except Exception:
            setattr(self, attr, None)

    def _redisplay_mapillary(self, pane: str) -> None:
        setattr(self, f"_mly_redisplay_after_{pane}", None)
        st = self._mly_state(pane)
        base = st.get("base_photo")
        label = self._mly_label_for(self, pane)
        if base is None or label is None or not label.winfo_ismapped():
            return
        box_w, box_h = self._mapillary_target_box(pane)
        shown = self._fit_mapillary_photo(base, box_w, box_h)
        setattr(self, "_fr_mapillary_photo" if pane == "free_roam" else "_mapillary_photo", shown)
        try:
            label.config(image=shown)
        except Exception:
            pass

    def _open_mapillary_image(self) -> None:
        pane = "free_roam" if self._free_roam_tab_selected() else "gpx"
        path = self._mly_state(pane).get("image_path")
        if not path or not os.path.exists(path):
            messagebox.showinfo("Mapillary image", "No fetched Mapillary image file available yet.")
            return
        try:
            subprocess.Popen(["xdg-open", path])
        except Exception as exc:
            messagebox.showerror("Open image", str(exc))

    def _toggle_gpx_split_view(self) -> None:
        self._save_gpx_autoload_setting()
        if bool(self.gpx_split_view_var.get()):
            self.gpx_notebook.select(self.gpx_split_tab)
        else:
            current = str(self.gpx_notebook.select())
            target = self._gpx_mly_tab if current == str(self._gpx_mly_tab) else self._gpx_map_tab
            self.gpx_notebook.select(target)
        self._layout_gpx_panes(self.gpx_notebook.select())

    def _on_gpx_tab_changed(self, _event=None) -> None:
        """Move the shared OSM/Mapillary panes into whichever tab is selected."""
        if not hasattr(self, "gpx_split_tab"):
            return
        selected = self.gpx_notebook.select()
        view_tabs = (str(self._gpx_map_tab), str(self._gpx_mly_tab), str(self.gpx_split_tab))
        if str(selected) not in view_tabs:
            return  # Altitude profile tab: keep the current pane placement
        split = str(selected) == str(self.gpx_split_tab)
        if bool(self.gpx_split_view_var.get()) != split:
            self.gpx_split_view_var.set(split)
            self._save_gpx_autoload_setting()
        if split != self._gpx_panes_in_split:
            self._layout_gpx_panes(selected)

    def _apply_gpx_split_view(self) -> None:
        if not hasattr(self, "gpx_split_tab") or not hasattr(self, "gpx_notebook"):
            return
        # Keep Split view tab registered; widgets are moved on tab changes.
        try:
            tabs = [str(t) for t in self.gpx_notebook.tabs()]
            if str(self.gpx_split_tab) not in tabs:
                self.gpx_notebook.add(self.gpx_split_tab, text="Split view")
        except Exception:
            pass
        if bool(getattr(self, "gpx_split_view_var", None) and self.gpx_split_view_var.get()):
            self.gpx_notebook.select(self.gpx_split_tab)
        self._layout_gpx_panes(self.gpx_notebook.select())

    def _layout_gpx_panes(self, selected) -> None:
        """Place the OSM and Mapillary panes in the selected tab's containers."""
        split = str(selected) == str(self.gpx_split_tab)
        self._gpx_panes_in_split = split
        try:
            self._gpx_map_bar.grid_forget()
            self._gpx_map_frame.grid_forget()
            self._gpx_mly_bar.grid_forget()
            self._gpx_mly_frame.grid_forget()
        except Exception:
            pass

        if split:
            # Side-by-side with equal columns in Split view
            self._gpx_map_bar.grid(in_=self.gpx_split_left, row=0, column=0, sticky="ew", pady=(0, 6))
            self._gpx_map_frame.grid(in_=self.gpx_split_left, row=1, column=0, sticky="nsew")
            self.gpx_split_left.columnconfigure(0, weight=1)
            self.gpx_split_left.rowconfigure(1, weight=1)

            self._gpx_mly_bar.grid(in_=self.gpx_split_right, row=0, column=0, sticky="ew", pady=(0, 6))
            self._gpx_mly_frame.grid(in_=self.gpx_split_right, row=1, column=0, sticky="nsew")
            self.gpx_split_right.columnconfigure(0, weight=1)
            self.gpx_split_right.rowconfigure(1, weight=1)
        else:
            # Full-size panes in their own OSM map / Mapillary tabs
            self._gpx_map_bar.grid(in_=self._gpx_map_tab, row=0, column=0, sticky="ew", pady=(0, 6))
            self._gpx_map_frame.grid(in_=self._gpx_map_tab, row=1, column=0, sticky="nsew")
            self._gpx_map_tab.columnconfigure(0, weight=1)
            self._gpx_map_tab.rowconfigure(1, weight=1)

            self._gpx_mly_bar.grid(in_=self._gpx_mly_tab, row=0, column=0, sticky="ew", pady=(0, 6))
            self._gpx_mly_frame.grid(in_=self._gpx_mly_tab, row=1, column=0, sticky="nsew")
            self._gpx_mly_tab.columnconfigure(0, weight=1)
            self._gpx_mly_tab.rowconfigure(1, weight=1)

        # Redraw after the container size/location changes
        try:
            self.after(50, lambda: self._draw_gpx_map(force_full=True))
        except Exception:
            pass

    def _log(self, message: str, level: str = "info") -> None:
        if level == "raw" and not self.raw_log_var.get():
            return
        stamp = datetime.now().strftime("%H:%M:%S")
        prefix = {"error": "ERR", "ok": " OK", "raw": " RX"}.get(level, "   ")
        self.log_text.configure(state="normal")
        self.log_text.insert("end", f"{stamp} {prefix} {message}\n", level)
        self.log_text.see("end")
        self.log_text.configure(state="disabled")
        try:
            lines = int(self.log_text.index("end-1c").split(".")[0])
            if lines > 1500:
                self.log_text.delete("1.0", "300.0")
        except Exception:
            pass
        log.info(message)

    # ------------------------------------------------------------------ chart
    def _redraw_chart(self) -> None:
        canvas = self.chart
        width = max(400, canvas.winfo_width())
        height = max(160, canvas.winfo_height())
        canvas.delete("all")

        left, right, top, bottom = 52, 14, 24, 24
        plot_w = max(10, width - left - right)
        plot_h = max(10, height - top - bottom)

        # grid
        for i in range(5):
            y = top + plot_h * i / 4
            canvas.create_line(left, y, width - right, y, fill=BORDER)
        for i in range(5):
            x = left + plot_w * i / 4
            canvas.create_line(x, top, x, height - bottom, fill=BORDER)

        if len(self.chart_data) < 2:
            canvas.create_text(
                left + plot_w / 2, top + plot_h / 2,
                text="Waiting for Run_Data ...",
                fill=MUTED, font=("DejaVu Sans", 11),
            )
            self.after(500, self._redraw_chart)
            return

        now = time.time()
        t1 = now
        t0 = max(self.chart_data[0][0], now - 600.0)
        if t1 - t0 < 1.0:
            t1 = t0 + 1.0

        pmax = max(300.0, max(p for _t, p, _c, _h in self.chart_data) * 1.10)
        pmax = max(50.0, float(int((pmax + 49) / 50) * 50))

        def x_of(t: float) -> float:
            return left + (t - t0) / (t1 - t0) * plot_w

        def y_power(value: float) -> float:
            return top + (1.0 - max(0.0, min(pmax, value)) / pmax) * plot_h

        def y_hr(value: float) -> float:
            v = max(40.0, min(200.0, value))
            return top + (1.0 - (v - 40.0) / 160.0) * plot_h

        def y_cadence(value: float) -> float:
            v = max(0.0, min(140.0, value))
            return top + (1.0 - v / 140.0) * plot_h

        points = [
            (t, p, c, h)
            for (t, p, c, h) in self.chart_data
            if t >= t0
        ]
        if len(points) < 2:
            canvas.create_text(
                left + plot_w / 2, top + plot_h / 2,
                text="Waiting for new Run_Data ...",
                fill=MUTED, font=("DejaVu Sans", 11),
            )
            self.after(500, self._redraw_chart)
            return
        power_coords: list[float] = []
        hr_coords: list[float] = []
        cadence_coords: list[float] = []
        for t, p, c, h in points:
            x = x_of(t)
            power_coords.extend((x, y_power(p)))
            hr_coords.extend((x, y_hr(h)))
            cadence_coords.extend((x, y_cadence(c)))
        canvas.create_line(*power_coords, fill=ACCENT, width=2, smooth=True)
        canvas.create_line(*hr_coords, fill=RED, width=2, smooth=True)
        canvas.create_line(*cadence_coords, fill=GREEN, width=2, smooth=True)

        # y labels for power
        for i in range(5):
            value = pmax * (1.0 - i / 4.0)
            y = top + plot_h * i / 4.0
            canvas.create_text(
                left - 6, y, text=f"{value:.0f}", anchor="e",
                fill=MUTED, font=("DejaVu Sans", 8),
            )

        # x labels
        for i in range(5):
            t = t0 + (t1 - t0) * i / 4.0
            x = left + plot_w * i / 4.0
            canvas.create_text(
                x, height - 8,
                text=time.strftime("%H:%M", time.localtime(t)),
                fill=MUTED, font=("DejaVu Sans", 8),
            )

        # legend
        last = points[-1]
        legend = [
            (f"Power {last[1]:.0f} W", ACCENT),
            (f"HR {last[3]} bpm", RED),
            (f"Cadence {last[2]:.0f} rpm", GREEN),
        ]
        x = left + 8
        for text, color in legend:
            canvas.create_rectangle(x, 6, x + 9, 15, fill=color, outline="")
            canvas.create_text(
                x + 13, 10, text=text, anchor="w",
                fill=FG, font=("DejaVu Sans", 9),
            )
            x += 110

        self.after(500, self._redraw_chart)

    # ---------------------------------------------------------------- IP-Radio
    def _build_ip_radio_tab(self) -> None:
        tab = ttk.Frame(self.notebook)
        self.radio_tab = tab
        self.notebook.add(tab, text="IP-Radio")
        tab.columnconfigure(0, weight=1)
        tab.rowconfigure(3, weight=1)

        self.radio_region_var = tk.StringVar(value="No map region selected")
        self.radio_status_var = tk.StringVar(value="Load a GPX track (or set coordinates) to find regional stations.")
        self.radio_lat_var = tk.StringVar(value="")
        self.radio_lon_var = tk.StringVar(value="")
        self.radio_filter_var = tk.StringVar(value="")
        self.radio_auto_var = tk.BooleanVar(value=True)
        self.radio_player_var = tk.StringVar(value=f"Player: {available_player() or 'none'}")

        top = tk.Frame(tab, bg=PANEL, highlightbackground=BORDER, highlightthickness=1)
        top.grid(row=0, column=0, sticky="ew", padx=12, pady=(12, 6))
        top.columnconfigure(2, weight=1)
        tk.Label(top, text="Map region", bg=PANEL, fg=MUTED).grid(
            row=0, column=0, sticky="w", padx=(10, 6), pady=(8, 2)
        )
        tk.Label(top, textvariable=self.radio_region_var, bg=PANEL, fg=FG,
                 font=("DejaVu Sans", 11, "bold"), anchor="w").grid(
            row=0, column=2, columnspan=4, sticky="ew", padx=(4, 10), pady=(8, 2)
        )
        tk.Label(top, text="Lat", bg=PANEL, fg=MUTED).grid(row=1, column=0, sticky="w", padx=(10, 4))
        ttk.Entry(top, textvariable=self.radio_lat_var, width=10).grid(row=1, column=1, sticky="w")
        tk.Label(top, text="Lon", bg=PANEL, fg=MUTED).grid(row=1, column=2, sticky="w", padx=(10, 4))
        ttk.Entry(top, textvariable=self.radio_lon_var, width=10).grid(row=1, column=3, sticky="w")
        ttk.Button(top, text="Use map view", command=self._on_radio_use_map).grid(
            row=1, column=4, padx=(10, 6), pady=6
        )
        ttk.Button(top, text="Find stations", command=self._on_radio_find).grid(
            row=1, column=5, padx=(0, 10), pady=6
        )

        info = tk.Frame(tab, bg=BG)
        info.grid(row=1, column=0, sticky="ew", padx=12, pady=(0, 6))
        info.columnconfigure(1, weight=1)
        tk.Label(info, textvariable=self.radio_status_var, bg=BG, fg=MUTED,
                 anchor="w").grid(row=0, column=0, columnspan=2, sticky="ew")
        tk.Label(info, textvariable=self.radio_player_var, bg=BG, fg=MUTED,
                 font=("DejaVu Sans", 8), anchor="e").grid(row=0, column=2, sticky="e")
        tk.Label(info, text="Filter", bg=BG, fg=MUTED).grid(row=1, column=0, sticky="w", pady=(4, 0))
        ttk.Entry(info, textvariable=self.radio_filter_var).grid(
            row=1, column=1, columnspan=2, sticky="ew", padx=(6, 0), pady=(4, 0)
        )
        self.radio_filter_var.trace_add("write", lambda *_a: self._populate_radio_stations())

        list_frame = tk.Frame(tab, bg=PANEL, highlightbackground=BORDER, highlightthickness=1)
        list_frame.grid(row=3, column=0, sticky="nsew", padx=12, pady=(0, 8))
        list_frame.columnconfigure(0, weight=1)
        list_frame.rowconfigure(0, weight=1)
        self.radio_tree = ttk.Treeview(
            list_frame,
            columns=("name", "location", "format", "votes"),
            show="headings",
            selectmode="browse",
        )
        self.radio_tree.heading("name", text="Station")
        self.radio_tree.heading("location", text="Region / Distance")
        self.radio_tree.heading("format", text="Codec")
        self.radio_tree.heading("votes", text="Votes")
        self.radio_tree.column("name", width=340, anchor="w")
        self.radio_tree.column("location", width=230, anchor="w")
        self.radio_tree.column("format", width=110, anchor="w")
        self.radio_tree.column("votes", width=80, anchor="e")
        self.radio_tree.grid(row=0, column=0, sticky="nsew", padx=(8, 0), pady=8)
        scroll = ttk.Scrollbar(list_frame, orient="vertical", command=self.radio_tree.yview)
        scroll.grid(row=0, column=1, sticky="ns", pady=8, padx=(0, 8))
        self.radio_tree.configure(yscrollcommand=scroll.set)
        self.radio_tree.bind("<Double-1>", lambda _e: self._on_radio_play())
        self._radio_item_to_station: dict[str, Station] = {}

        actions = tk.Frame(tab, bg=BG)
        actions.grid(row=4, column=0, sticky="ew", padx=12, pady=(0, 10))
        ttk.Button(actions, text="Play selected", command=self._on_radio_play).pack(side="left")
        ttk.Button(actions, text="Stop", command=self._on_radio_stop).pack(side="left", padx=(6, 0))
        ttk.Button(actions, text="Open homepage", command=self._on_radio_homepage).pack(side="left", padx=(6, 0))
        ttk.Button(actions, text="Copy stream URL", command=self._on_radio_copy_url).pack(side="left", padx=(6, 0))
        ttk.Button(actions, text="Refresh region", command=self._on_radio_find).pack(side="left", padx=(6, 0))
        tk.Checkbutton(
            actions,
            text="Auto-update with map view",
            variable=self.radio_auto_var,
            bg=BG, fg=FG, selectcolor=PANEL, activebackground=BG, activeforeground=FG,
        ).pack(side="left", padx=(16, 0))

    def _free_roam_tab_selected(self) -> bool:
        tab = getattr(self, "free_roam_tab", None)
        try:
            return tab is not None and str(self.notebook.select()) == str(tab)
        except Exception:
            return False

    def _current_map_position(self) -> Optional[tuple[float, float, Optional[tuple]]]:
        """Return (lat, lon, bounds) for the currently visible OSM map area."""
        if self._free_roam_tab_selected():
            params = self._free_roam_map_params()
            if params is not None:
                bounds = params[0]
                return (bounds[0] + bounds[2]) / 2.0, (bounds[1] + bounds[3]) / 2.0, bounds
            pos = self._free_roam_position()
            if pos is not None:
                return pos.lat, pos.lon, None
        try:
            params = self._visible_map_bounds()
            if params is not None:
                vb = params[0]  # (min_lat, min_lon, max_lat, max_lon)
                return (vb[0] + vb[2]) / 2.0, (vb[1] + vb[3]) / 2.0, vb
        except Exception:
            pass
        if self.gpx_route is not None and self.gpx_route.points:
            pts = [(p.lat, p.lon) for p in self.gpx_route.points]
            bounds = bounds_for_points(pts)
            if bounds:
                return (bounds[0] + bounds[2]) / 2.0, (bounds[1] + bounds[3]) / 2.0, bounds
        if self.gpx_map_center:
            return self.gpx_map_center[0], self.gpx_map_center[1], None
        if self.free_roam_center is not None:
            return self.free_roam_center[0], self.free_roam_center[1], None
        return None

    def _radio_region_from_map(self) -> Optional[tuple[float, float, Optional[tuple]]]:
        return self._current_map_position()

    def _on_main_tab_changed(self, _event=None) -> None:
        try:
            selected = str(self.notebook.select())
            if selected == str(self.radio_tab) and bool(self.radio_auto_var.get()):
                self._on_radio_use_map()
            self._webcam_active = selected == str(self.webcam_tab)
            if self._webcam_active:
                self._on_webcam_activate()
            if selected == str(self.free_roam_tab):
                self._on_webcam_activate_position()
                if not self.free_roam_running:
                    center = self._gpx_route_center()
                    if center is not None and self._fr_view_auto_gpx:
                        self.free_roam_center = center
                        self._fr_map_render_key = None
                    # The loaded GPX file defines the Free-Roam map area: load
                    # its OSM ways automatically if nothing is loaded yet.
                    if (self.free_roam_network is None and center is not None
                            and not self._fr_load_inflight):
                        self._autoload_free_roam_area_for_gpx()
                self._refresh_free_roam_info()
                self._refresh_free_roam_live_values()
                self._draw_free_roam_profile()
                self._draw_free_roam_map(force_full=True)
                self._on_free_roam_stats_configure()
                self._maybe_update_crossing_visibility_later()
                if self.free_roam_network is not None:
                    self._maybe_update_mapillary(pane="free_roam")
                    self._maybe_schedule_free_roam_prefetch(700)
        except Exception:
            pass

    def _on_radio_use_map(self) -> None:
        coords = self._radio_region_from_map()
        if coords is None:
            self.radio_status_var.set("Load a GPX track or enter latitude/longitude to find regional stations.")
            return
        lat, lon, _bounds = coords
        self.radio_lat_var.set(f"{lat:.5f}")
        self.radio_lon_var.set(f"{lon:.5f}")
        self._start_radio_search(lat, lon, auto=True)

    def _on_radio_find(self) -> None:
        try:
            lat = float(self.radio_lat_var.get())
            lon = float(self.radio_lon_var.get())
        except ValueError:
            self.radio_status_var.set("Enter valid latitude and longitude, or load a GPX track first.")
            return
        if not (-90 <= lat <= 90 and -180 <= lon <= 180):
            self.radio_status_var.set("Latitude must be -90..90 and longitude -180..180.")
            return
        self._start_radio_search(lat, lon, auto=False)

    def _start_radio_search(self, lat: float, lon: float, auto: bool = False) -> None:
        if self._radio_inflight:
            return
        region_key = f"{lat:.2f},{lon:.2f}"
        if auto and region_key == self._radio_region_key and self._radio_stations:
            return
        bounds = None
        coords = self._radio_region_from_map()
        if coords is not None:
            bounds = coords[2]
        radius = search_radius_m(bounds, lat, lon)
        self._radio_inflight = True
        self._radio_gen += 1
        gen = self._radio_gen
        self.radio_status_var.set("Detecting map region and loading IP-radio stations...")

        def worker():
            try:
                region = region_for_coords(lat, lon)
                stations = search_stations(region, radius_m=radius, limit=100)
                self._radio_queue.put(("done", gen, region, radius, stations, None))
            except Exception as exc:
                self._radio_queue.put(("done", gen, RegionInfo(lat, lon), radius, [], str(exc)))

        threading.Thread(target=worker, name="RadioStations", daemon=True).start()

    def _poll_radio_queue(self) -> None:
        try:
            while True:
                kind, gen, region, radius, stations, error = self._radio_queue.get_nowait()
                if kind != "done" or gen != self._radio_gen:
                    continue
                self._radio_inflight = False
                self._radio_region = region
                self.radio_region_var.set(
                    f"{region.label}  ({region.lat:.3f}, {region.lon:.3f}, ~{radius / 1000:.0f} km)"
                )
                self.radio_lat_var.set(f"{region.lat:.5f}")
                self.radio_lon_var.set(f"{region.lon:.5f}")
                self._radio_stations = stations
                self._radio_region_key = f"{region.lat:.2f},{region.lon:.2f}"
                self._populate_radio_stations()
                if error:
                    self.radio_status_var.set(f"Could not load stations: {error}")
                    self._log(f"IP-Radio: {error}", "error")
                else:
                    self.radio_status_var.set(
                        f"{len(stations)} stations for {region.label} "
                        f"(Radio Browser / {region.source or 'geo'})"
                    )
        except queue.Empty:
            pass
        finally:
            try:
                self.after(100, self._poll_radio_queue)
            except Exception:
                pass

    def _populate_radio_stations(self) -> None:
        tree = getattr(self, "radio_tree", None)
        if tree is None:
            return
        for item in tree.get_children():
            tree.delete(item)
        self._radio_item_to_station.clear()
        needle = self.radio_filter_var.get().strip().casefold()
        for st in self._radio_stations:
            haystack = " ".join((st.name, st.location, st.state, st.countrycode, st.tags, st.codec)).casefold()
            if needle and needle not in haystack:
                continue
            item = tree.insert(
                "", "end",
                values=(st.name, st.location, st.format_info, st.votes),
            )
            self._radio_item_to_station[item] = st

    def _selected_radio_station(self) -> Optional[Station]:
        tree = getattr(self, "radio_tree", None)
        if tree is None:
            return None
        selection = tree.selection()
        return self._radio_item_to_station.get(selection[0]) if selection else None

    def _on_radio_play(self) -> None:
        st = self._selected_radio_station()
        if st is None:
            self.radio_status_var.set("Select a station first.")
            return
        ok, msg = self._radio_player.play(st.stream_url)
        self.radio_status_var.set(f"{st.name}: {msg}")
        self._log(f"IP-Radio: {st.name} - {msg}", "ok" if ok else "error")

    def _on_radio_stop(self) -> None:
        if self._radio_player.stop():
            self.radio_status_var.set("Radio stopped.")
        else:
            self.radio_status_var.set("Radio is not playing.")

    def _on_radio_homepage(self) -> None:
        st = self._selected_radio_station()
        if st is None or not st.homepage:
            self.radio_status_var.set("Selected station has no homepage.")
            return
        try:
            webbrowser.open(st.homepage)
        except Exception as exc:
            self.radio_status_var.set(f"Could not open homepage: {exc}")

    def _on_radio_copy_url(self) -> None:
        st = self._selected_radio_station()
        if st is None:
            self.radio_status_var.set("Select a station first.")
            return
        try:
            self.clipboard_clear()
            self.clipboard_append(st.stream_url)
            self.radio_status_var.set(f"Stream URL copied: {st.stream_url}")
        except Exception as exc:
            self.radio_status_var.set(f"Could not copy stream URL: {exc}")

    # ----------------------------------------------------------------- Webcam
    def _build_webcam_tab(self) -> None:
        tab = ttk.Frame(self.notebook)
        self.webcam_tab = tab
        self.notebook.add(tab, text="Webcam")
        tab.columnconfigure(0, weight=1)
        tab.rowconfigure(2, weight=1)

        self.webcam_pos_var = tk.StringVar(value="Map position: none (load a GPX route or open the OSM map)")
        self.webcam_cam_var = tk.StringVar(value="No webcam selected yet")
        self.webcam_auto_var = tk.BooleanVar(value=True)
        self.webcam_check_s_var = tk.IntVar(value=WEBCAM_NEAREST_CHECK_S)
        self.webcam_refresh_s_var = tk.IntVar(value=20)

        top = tk.Frame(tab, bg=PANEL, highlightbackground=BORDER, highlightthickness=1)
        top.grid(row=0, column=0, sticky="ew", padx=12, pady=(12, 6))
        top.columnconfigure(0, weight=1)
        tk.Label(top, textvariable=self.webcam_pos_var, bg=PANEL, fg=MUTED,
                 anchor="w").grid(row=0, column=0, columnspan=3, sticky="ew", padx=(10, 8), pady=(7, 2))
        tk.Label(top, textvariable=self.webcam_cam_var, bg=PANEL, fg=FG,
                 font=("DejaVu Sans", 11, "bold"), anchor="w").grid(
            row=1, column=0, columnspan=3, sticky="ew", padx=(10, 8), pady=(2, 6)
        )
        opts = tk.Frame(top, bg=PANEL)
        opts.grid(row=2, column=0, columnspan=3, sticky="ew", padx=(10, 8), pady=(0, 8))
        tk.Checkbutton(
            opts, text="Auto-switch to nearest", variable=self.webcam_auto_var,
            bg=PANEL, fg=FG, selectcolor=PANEL_2, activebackground=PANEL, activeforeground=FG,
        ).pack(side="left")
        tk.Label(opts, text="Check nearest (s)", bg=PANEL, fg=MUTED).pack(side="left", padx=(16, 4))
        ttk.Spinbox(opts, from_=30, to=600, width=6,
                    textvariable=self.webcam_check_s_var).pack(side="left")
        tk.Label(opts, text="Image refresh (s)", bg=PANEL, fg=MUTED).pack(side="left", padx=(16, 4))
        ttk.Spinbox(opts, from_=5, to=300, width=6,
                    textvariable=self.webcam_refresh_s_var).pack(side="left")
        ttk.Button(opts, text="Search now", command=self._on_webcam_search_now).pack(side="left", padx=(16, 0))
        ttk.Button(opts, text="Refresh image", command=self._on_webcam_refresh_image).pack(side="left", padx=(6, 0))
        ttk.Button(opts, text="Open webcam page", command=self._on_webcam_open_page).pack(side="left", padx=(6, 0))

        tk.Label(tab, textvariable=self.webcam_status_var, bg=BG, fg=MUTED,
                 anchor="w").grid(row=1, column=0, sticky="ew", padx=12, pady=(0, 6))

        image_frame = tk.Frame(tab, bg=BG, highlightbackground=BORDER, highlightthickness=1)
        image_frame.grid(row=2, column=0, sticky="nsew", padx=12, pady=(0, 10))
        self.webcam_image_label = tk.Label(
            image_frame, bg=BG, fg=MUTED,
            text="Waiting for the nearest public webcam ...",
            justify="center",
        )
        self.webcam_image_label.pack(fill="both", expand=True, padx=8, pady=8)
        self.webcam_image_label.bind(
            "<Configure>", lambda _e: self._schedule_webcam_redisplay()
        )

    def _webcam_interval(self, var: tk.IntVar, default: float, minimum: float = 5.0) -> float:
        try:
            return max(minimum, float(var.get()))
        except Exception:
            return default

    def _on_webcam_activate(self) -> None:
        self._on_webcam_activate_position(force=True)

    def _on_webcam_search_now(self) -> None:
        self._webcam_last_search_ts = 0.0
        self._webcam_pos_dirty = True
        self._on_webcam_activate_position(force=True)

    def _on_webcam_activate_position(self, force: bool = False) -> None:
        coords = self._current_map_position()
        if coords is None:
            self.webcam_pos_var.set("Map position: none (load a GPX route or open the OSM map)")
            return
        lat, lon, _bounds = coords
        self.webcam_pos_var.set(f"Map position: {lat:.4f}, {lon:.4f}")
        key = f"{lat:.2f},{lon:.2f}"
        if key != self._webcam_last_pos_key:
            self._webcam_last_pos_key = key
            self._webcam_pos_dirty = True
            self._webcam_last_search_ts = 0.0
            force = True
        if force and not self._webcam_search_inflight:
            self._webcam_pos_dirty = False
            self._start_webcam_search(lat, lon)

    def _tick_webcam(self) -> None:
        """Periodically check for a nearer webcam and refresh the live image."""
        try:
            self._on_webcam_activate_position(force=False)
            interval = self._webcam_interval(self.webcam_check_s_var, WEBCAM_NEAREST_CHECK_S, 30.0)
            now = time.monotonic()
            if not self._webcam_search_inflight:
                pos = self._current_map_position()
                if pos is None:
                    self._webcam_pos_dirty = False
                elif self._webcam_pos_dirty or now - self._webcam_last_search_ts >= interval:
                    self._webcam_pos_dirty = False
                    self._start_webcam_search(pos[0], pos[1])
            gpx_visible = (
                hasattr(self, "gpx_tab")
                and str(self.notebook.select()) == str(self.gpx_tab)
            )
            fr_visible = self._free_roam_tab_selected()
            if (self._webcam_active or gpx_visible or fr_visible) and self._webcam_current is not None:
                refresh = self._webcam_interval(self.webcam_refresh_s_var, 20.0)
                if not self._webcam_image_inflight and now - self._webcam_last_image_ts >= refresh:
                    self._start_webcam_image_fetch()
        except Exception:
            pass
        finally:
            try:
                self.after(1000, self._tick_webcam)
            except Exception:
                pass

    def _start_webcam_search(self, lat: float, lon: float) -> None:
        if self._webcam_search_inflight:
            return
        self._webcam_search_inflight = True
        self._webcam_last_search_ts = time.monotonic()
        self._webcam_search_gen += 1
        gen = self._webcam_search_gen
        self.webcam_status_var.set("Searching for the nearest public webcam ...")

        def worker():
            try:
                nearest, candidates = nearest_webcam(lat, lon)
                self._webcam_queue.put(("nearest", gen, lat, lon, nearest, candidates, None))
            except Exception as exc:
                self._webcam_queue.put(("nearest", gen, lat, lon, None, [], str(exc)))

        try:
            threading.Thread(target=worker, name="WebcamSearch", daemon=True).start()
        except Exception as exc:
            self._webcam_search_inflight = False
            self.webcam_status_var.set(f"Webcam search failed: {exc}")

    def _start_webcam_image_fetch(self) -> None:
        cam = self._webcam_current
        if cam is None or not cam.image_url or self._webcam_image_inflight:
            return
        self._webcam_image_inflight = True
        self._webcam_image_gen += 1
        gen = self._webcam_image_gen
        cam_id, url = cam.id, cam.image_url

        def worker():
            try:
                self._webcam_queue.put(("image", gen, cam_id, fetch_image(url), None))
            except Exception as exc:
                self._webcam_queue.put(("image", gen, cam_id, None, str(exc)))

        try:
            threading.Thread(target=worker, name="WebcamImage", daemon=True).start()
        except Exception as exc:
            self._webcam_image_inflight = False
            self._webcam_last_error = str(exc)
            self.webcam_status_var.set(f"Webcam image failed: {exc}")

    def _poll_webcam_queue(self) -> None:
        try:
            while True:
                item = self._webcam_queue.get_nowait()
                kind = item[0]
                if kind == "nearest":
                    _kind, gen, lat, lon, nearest, candidates, error = item
                    if gen != self._webcam_search_gen:
                        continue
                    self._webcam_search_inflight = False
                    self._on_webcam_nearest_result(lat, lon, nearest, candidates, error)
                elif kind == "image":
                    _kind, gen, cam_id, data, error = item
                    if gen != self._webcam_image_gen:
                        continue
                    self._webcam_image_inflight = False
                    self._on_webcam_image_result(cam_id, data, error)
        except queue.Empty:
            pass
        finally:
            try:
                self.after(100, self._poll_webcam_queue)
            except Exception:
                pass

    def _on_webcam_nearest_result(self, lat: float, lon: float, nearest: Optional[Webcam],
                                  candidates: list[Webcam], error: Optional[str]) -> None:
        self._webcam_candidates = candidates
        if error:
            self.webcam_status_var.set(f"Webcam search failed: {error}")
            self._log(f"Webcam: {error}", "error")
            return
        if nearest is None:
            self.webcam_status_var.set("No public webcam found near this map position.")
            return
        for cam in candidates:
            cam.distance_m = haversine_m(lat, lon, cam.lat, cam.lon)
        current = self._webcam_current
        current_dist = (
            haversine_m(lat, lon, current.lat, current.lon) if current is not None else float("inf")
        )
        auto = bool(self.webcam_auto_var.get())
        # Switch only when another camera is clearly nearer (>100 m) or the
        # current one cannot be displayed; avoids flapping between equals.
        should_switch = (
            current is None
            or (auto and nearest.distance_m + 100.0 < current_dist)
            or (auto and bool(self._webcam_last_error))
        )
        if should_switch:
            switched = current is not None and current.id != nearest.id
            self._webcam_current = nearest
            self._webcam_last_error = ""
            self._webcam_last_image_ts = 0.0
            self._webcam_image_gen += 1
            self.webcam_cam_var.set(f"Nearest webcam: {nearest.label}  -  {nearest.title or nearest.name}")
            if switched:
                self._log(f"Webcam: switched to nearer {nearest.label}", "ok")
            self._start_webcam_image_fetch()
        else:
            current.distance_m = current_dist
            self.webcam_cam_var.set(f"Webcam: {current.label}  -  {current.title or current.name}")
            self.webcam_status_var.set(
                f"Nearest is {nearest.label}; keeping current camera "
                f"(nearest check every {self._webcam_interval(self.webcam_check_s_var, WEBCAM_NEAREST_CHECK_S, 30.0):.0f} s)."
            )
            return
        self.webcam_status_var.set(
            f"Nearest of {len(candidates)} public webcams "
            f"(nearest check every {self._webcam_interval(self.webcam_check_s_var, WEBCAM_NEAREST_CHECK_S, 30.0):.0f} s) ..."
        )

    def _on_webcam_image_result(self, cam_id: str, data: Optional[bytes],
                                error: Optional[str]) -> None:
        cam = self._webcam_current
        if cam is None or cam.id != cam_id:
            return
        self._webcam_last_image_ts = time.monotonic()
        if error or not data:
            self._webcam_last_error = error or "empty image"
            self.webcam_status_var.set(f"{cam.label}: image fetch failed ({self._webcam_last_error})")
            return
        self._webcam_last_error = ""
        self._webcam_last_bytes = data
        self._display_webcam_image()

    def _schedule_webcam_redisplay(self) -> None:
        """Rescale the cached webcam image when either label is resized."""
        after_id = getattr(self, "_webcam_redisplay_after", None)
        if after_id:
            try:
                self.after_cancel(after_id)
            except Exception:
                pass
        try:
            self._webcam_redisplay_after = self.after(150, self._display_webcam_image)
        except Exception:
            self._webcam_redisplay_after = None

    @staticmethod
    def _webcam_target_size(label: tk.Label, fallback: tuple[int, int]) -> tuple[int, int]:
        """Return ~95% of the label's pixel size (or its requested size)."""
        try:
            w = label.winfo_width()
            h = label.winfo_height()
            if w <= 1 or h <= 1:
                w, h = label.winfo_reqwidth(), label.winfo_reqheight()
            return max(120, int(w * 0.95)), max(90, int(h * 0.95))
        except Exception:
            return int(fallback[0] * 0.95), int(fallback[1] * 0.95)

    @staticmethod
    def _tk_scaled_photo(photo, target_w: int, target_h: int):
        """Scale a Tk PhotoImage to fill target_w x target_h using integer factors."""
        nx, dx = scale_ratio(target_w / max(1, photo.width()))
        ny, dy = scale_ratio(target_h / max(1, photo.height()))
        try:
            if dx > 1 or dy > 1:
                photo = photo.subsample(dx, dy)
            if nx > 1 or ny > 1:
                photo = photo.zoom(nx, ny)
        except Exception:
            pass
        return photo

    def _display_webcam_image(self) -> None:
        """Show the latest webcam frame in the Webcam, GPX and Free-Roam panels."""
        self._webcam_redisplay_after = None
        data = getattr(self, "_webcam_last_bytes", None)
        cam = self._webcam_current
        if not data or cam is None:
            return
        views = []
        for label_attr, photo_attr, fallback in (
            ("webcam_image_label", "_webcam_tab_photo", (900, 600)),
            ("gpx_webcam_image_label", "_webcam_gpx_photo", (340, 220)),
            ("fr_webcam_image_label", "_fr_webcam_photo", (320, 210)),
        ):
            label = getattr(self, label_attr, None)
            if label is not None:
                views.append((label, photo_attr, *self._webcam_target_size(label, fallback)))

        # Pillow gives smooth "cover + center crop" scaling so both dimensions
        # fill the pane without stretching (Pillow is optional).
        try:
            from PIL import Image
            with Image.open(io.BytesIO(data)) as opened:
                pil_im = opened.convert("RGB")
            resampling = getattr(getattr(Image, "Resampling", Image), "LANCZOS", Image.BILINEAR)
            how = "Pillow"
            for label, photo_attr, tw, th in views:
                scale = max(tw / pil_im.width, th / pil_im.height)
                nw = max(tw, round(pil_im.width * scale))
                nh = max(th, round(pil_im.height * scale))
                resized = pil_im.resize((nw, nh), resampling)
                left, top = (nw - tw) // 2, (nh - th) // 2
                cropped = resized.crop((left, top, left + tw, top + th))
                out = io.BytesIO()
                cropped.save(out, format="PNG")
                shown = tk.PhotoImage(data=out.getvalue())
                setattr(self, photo_attr, shown)  # keep a Tk reference
                label.config(image=shown, text="")
        except Exception:
            # Fallback: one Tk-compatible decode, then rational zoom/subsample.
            base, how = self._photo_from_image_bytes(data)
            if base is None:
                self._webcam_last_error = how
                msg = (f"{cam.label} image could not be decoded ({how}).\n"
                       "Open the webcam page for the live view.")
                for label, _photo_attr, _tw, _th in views:
                    label.config(image="", text=msg)
                self.webcam_status_var.set(f"{cam.label}: no JPEG decoder available ({how})")
                return
            for label, photo_attr, tw, th in views:
                shown = self._tk_scaled_photo(base, tw, th)
                setattr(self, photo_attr, shown)
                label.config(image=shown, text="")
        self._webcam_last_error = ""
        stamp = datetime.now().strftime("%H:%M:%S")
        self.webcam_status_var.set(
            f"{cam.label}  |  {cam.source}  |  updated {stamp}  ({how})"
        )

    def _on_webcam_refresh_image(self) -> None:
        if self._webcam_current is None:
            self.webcam_status_var.set("No webcam selected yet.")
            return
        self._webcam_last_image_ts = 0.0
        self._start_webcam_image_fetch()

    def _on_webcam_open_page(self) -> None:
        cam = self._webcam_current
        if cam is None or not cam.page_url:
            self.webcam_status_var.set("Selected webcam has no homepage.")
            return
        try:
            webbrowser.open(cam.page_url)
        except Exception as exc:
            self.webcam_status_var.set(f"Could not open webcam page: {exc}")

    # ------------------------------------------------------------------ close
    def _on_close(self) -> None:
        try:
            self._radio_player.close()
        except Exception:
            pass
        try:
            if self.recorder is not None:
                self._stop_recording()
        except Exception:
            pass
        if self.worker is not None:
            self.worker.stop()
            try:
                # Leave enough time for the worker's safety release
                # (Stop_Prog + Set_Prog 0) before the process exits.
                self.worker.join(timeout=3.5)
            except Exception:
                pass
        self.destroy()


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    app = DaumApp()
    app.mainloop()
