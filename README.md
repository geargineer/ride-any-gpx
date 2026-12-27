# DAUM 8008 TRS – Linux control and training recorder

A dependency-light Python/Tkinter application for controlling a **DAUM 8008
TRS ergometer** through its documented RS232 interface and recording the
complete training stream (power, cadence, speed, heart rate, distance, energy,
gear, program and person).

The application is designed for a Linux laptop with a USB-to-RS232 adapter.
It also contains a built-in **simulation mode**, so the GUI and recording can be
tested without a bike.

> **Safety first.** This is an unofficial hobby project, not a medical device
> and not a DAUM product. Read the safety section before connecting it to a
> real ergometer. Always start at low wattage and keep the cockpit's own
> controls within reach.

---

## Features

- **GPX route mode**
  - Import a `.gpx` track/route and use altitude/grade as the training base.
  - Resistance is adjusted automatically from a configurable **formula** using
    rider weight `m`, speed `v` (m/s) and slope `p` (%), clamped to 25–800 W and
    rounded to 5 W; the default is `m * 9.81 * v * p + 50 + m * v * v * 0.001`.
  - Live route/profile tab shows the altitude curve and the current position.
  - OSM map tab (OpenTopoMap style) visualizes the GPX route and live position.
  - Download/cache map tiles for the loaded GPX section for offline use.
  - Route progress follows cockpit distance (real bike or simulation).
  - **Virtual rider:** a software cyclist rides the GPX track at a fixed cadence
    and selectable gear, applying the resistance formula live; live views
    (profile, OSM, Mapillary, split view) update just like with a real bike.
- **IP-Radio**
  - New main tab listing internet radio stations for the currently selected map
    region (reverse-geocoded country/state plus nearby geo-tagged stations).
  - Filter, play/stop via an installed system player, open homepage or copy the
    stream URL; updates when switching to the tab or pressing **Find stations**.
- **Webcam**
  - New main tab displaying the live image of the nearest public webcam to the
    currently selected map position.
  - Searches every 2 minutes for a nearer webcam and switches automatically
    (configurable interval, with a small hysteresis to avoid flapping).
- **Manual ERG control**
  - Set target power from 25 W to 800 W in 5 W steps.
  - Take control (program 0 / free training), release control, and emergency
    release.
  - The application never sends `Set_Watt 0`; it uses the documented
    `Stop_Prog` + `Set_Prog 0` release sequence instead.
- **Cockpit programs**
  - Start and stop programs 0–79 from the official program list.
  - Read the current program and person.
- **User data**
  - Person slot 0 (guest) or 1–4.
  - Age, gender, height, weight, body fat, coaching level and training
    frequency.
  - Limits for power, pulse, time, distance and energy.
  - Gear unfoldings, starting gear, fixed virtual-rider cadence and the
    resistance formula (see **Resistance Calculation** below).
  - **Save locally** stores the profile in the app config; it is restored at
    startup and can be sent to the cockpit later.
  - Read raw person-data blocks from the cockpit.
- **Pulse and speed limits**
  - `Set_Puls` in the documented 80–199 bpm range.
  - `Set_Speed` in the documented 5–99 km/h range.
- **Gears**
  - `Set_Gang` 1–28.
  - Note: on many cockpits gears only affect distance programs; in program 0
    (ERG mode) the cockpit may display but ignore the gear.
- **Cockpit maintenance**
  - Read firmware/version and cockpit type.
  - Read/set language (German, English, French, Italian).
  - Read/set clock and date; one-click sync to the PC clock.
  - Read cockpit temperature (if supported by the firmware).
  - Experimental sleep/wakeup commands.
  - Documented `Reset_Device` command.
- **Workouts**
  - Built-in constant, interval, pyramid, ramp and sweet-spot workouts.
  - Editable step list (duration, target watts, label).
  - Start, pause, resume and stop; automatic 5 W target updates.
  - Save/load workouts as JSON.
- **Recording**
  - CSV with one row per received `Run_Data` frame.
  - JSON summary with session metadata and statistics.
  - Auto-record when pedalling or when a workout starts.
  - Event log with optional raw-frame display.
- **Simulation**
  - `SIMULATION` port generates realistic `Run_Data` frames, so the complete
    GUI and recorder can be exercised without hardware.
  - `VIRTUAL RIDER` connection simulates a cyclist riding the GPX track at the
    locally saved user power.

---

## Hardware and cable

You need:

- A DAUM 8008 TRS ergometer with a working cockpit and RS232 port.
- The original DAUM **update cable** (or a cable wired exactly like it).
- A USB-to-RS232 adapter supported by Linux (FTDI, CH340, PL2303, etc.).
- A Linux laptop with a graphical desktop.

The DAUM interface document describes the cockpit's serial port. A generic
RS232 cable is **not guaranteed** to be wired correctly: the DAUM cable may
use different lines than a standard null-modem or straight-through cable. If
the cockpit does not answer, suspect the cable before the software.

Do not connect the ergometer to telephone, network or other non-RS232
equipment. Do not use the application while the bike is being used for anything
other than stationary training.

---

## Software requirements

- Python **3.8 or newer** (the code is tested with Python 3.14 in a
  hardware-free environment).
- **Tkinter** (`python3-tk` on Debian/Ubuntu).
- **pyserial** 3.5 or newer.

The GUI deliberately uses only Tkinter and pyserial; there is no matplotlib,
PyQt or other heavy dependency. Optional extras (never required): `srtm.py`
for offline SRTM elevation lookups, `gpxpy`/Pillow/ffmpeg/ImageMagick/`djpeg`
for GPX/Mapillary image handling.

### Debian / Ubuntu

```bash
sudo apt update
sudo apt install python3 python3-tk python3-serial
```

### Fedora

```bash
sudo dnf install python3 python3-tkinter python3-pyserial
```

### Arch Linux

```bash
sudo pacman -S python tk python-pyserial
```

### Virtual environment (optional)

```bash
python3 -m venv .venv
. .venv/bin/activate
python3 -m pip install -r requirements.txt
```

On Debian/Ubuntu, installing `python3-tk` and `python3-serial` with `apt` is
usually simpler than a virtual environment because Tkinter is a system
package, not a pip package.

---

## Running

From the project directory:

```bash
python3 run.py
```

or:

```bash
python3 -m daum_ergometer
```

If Tkinter is missing, the entry point prints the matching install command
instead of a traceback. If pyserial is missing, the GUI still starts in
SIMULATION mode and the log tells you how to install pyserial for real serial
ports. If no graphical display is available, the entry point tells you to run
from a desktop session or use SSH X11 forwarding.

---

## First test without a bike: simulation mode

1. Start the application.
2. Leave the port selector on **SIMULATION**.
3. Press **Connect**.
4. Press **Take control**, set a target such as 150 W, and press **Apply**.
5. The dashboard should show generated power, cadence, speed, heart rate,
   distance, energy and gear values.
6. Start a workout or a recording to verify the workflow.

Simulation mode does not touch any serial port. It is the recommended first
test after installation.

---

## Connecting to the real ergometer

1. Switch the ergometer on and leave the cockpit on its normal training/main
   screen (not in a configuration menu).
2. Connect the DAUM cable to the cockpit and the USB adapter to the laptop.
3. Find the serial device:

   ```bash
   python3 -m serial.tools.list_ports -v
   ```

   Typical names are `/dev/ttyUSB0` or `/dev/ttyACM0`.
4. Make sure your user can access the device:

   ```bash
   sudo usermod -aG dialout "$USER"
   ```

   Log out and back in (or reboot) after changing group membership.
5. In the application, press **Refresh**, select the device, and press
   **Connect**.
6. The status bar should show the cockpit address and the connection source.
7. Start at a low target, for example 25–50 W, and verify that the resistance
   changes smoothly before increasing it.

The application opens the port at **9600 baud, 8 data bits, no parity, 1 stop
bit** and enforces at least **55 ms** between packets (the protocol requires at
least 50 ms). Commands wait for the cockpit acknowledgement.

---

## GUI overview

### Dashboard

- Live tiles: power, heart rate, cadence, speed, distance, training time,
  energy, gear, program, person, target power and pedalling state.
- Live chart for power, heart rate and cadence (last 10 minutes).
- Manual ERG controls: target power spinbox, slider, −5/+5 W, Apply, Take
  control, Release and **EMERGENCY STOP / RELEASE**.
- Gear control.
- Cockpit program selection and start/stop.
- Pulse and speed limit controls.

### Workout

- Edit a step list: duration (`mm:ss` or `h:mm:ss`), target watts and label.
- Add, update, delete and reorder steps.
- Load a built-in template or a JSON workout file.
- Save the current workout as JSON.
- Start, pause/resume and stop.
- Progress bar and per-step status.

Pausing a workout sets the target to 25 W rather than 0 W. Resuming restores the
current step's target.

### GPX route

- Load a `.gpx` file containing track points (`<trkpt>`) or route points (`<rtept>`).
  - The GPX file picker remembers its last folder across restarts and keeps its window size after you resize it.
  - A "Hide dotfiles" checkbox (default on) hides files/folders starting with `.`.
  - "Auto-load last GPX on startup" (checkbox) reloads the last GPX track automatically when the app starts.
  - If a loaded GPX file has no elevation (`<ele>`) data, terrain elevations are
    added automatically in the background and a popup says **"Elevation data added"**.
    Optional `srtm.py` is used if installed (local SRTM `.hgt` cache); otherwise the
    free Open-Meteo / Copernicus DEM elevation API is used (stdlib only, internet
    needed). Partial elevation gaps are interpolated from the available values.
    Elevation data (Copernicus DEM 2021 © ESA, via Open-Meteo) is not written back
    to the original GPX file.
- The app computes distance, altitude, ascent/descent and a smoothed grade.
- Set the **Start offset (km)** on the GPX tab. The **Resistance Calculation**
  panel in the **User data** tab uses a **formula** to compute the resistance
  power; all values apply to every person slot and are saved locally with
  **Save locally** (the **User data** tab scrolls, so the buttons stay visible;
  the **Resistance Calculation** panel spans the full tab width so long
  formulas fit).
  - Formula variables: `m` = rider **Weight (kg)**, `v` = current speed in
    **m/s** (converted internally from the displayed km/h speed derived from
    the selected gear's unfolding and current cadence:
    `speed_kmh = rollout_m * cadence_rpm * 0.06`, `v = speed_kmh / 3.6`),
    `p` = current slope/grade in percent (use `p/100` in the formula if a grade
    fraction is needed). Default: `m * 9.81 * v * p + 50 + m * v * v * 0.001`.
    Arithmetic expressions with `m`, `v`, `p`, `pi`, `e` and common math
    functions (`abs`, `min`, `max`, `sqrt`, `sin`, `cos`, `tan`, `exp`, `log`,
    `log10`, `pow`, `round`) are supported; arbitrary Python code is rejected.
    The result is clamped to 25..800 W and rounded to 5 W (never 0 W).
  - **Refresh** re-reads the formula and applies the new power immediately,
    also while cycling (and in a virtual ride).
  - **10 gear unfolding fields** (metres per crank revolution) with a radio
    button beside each to choose the **starting gear**. **Gear - / Gear +**
    (in the Resistance Calculation panel and on the GPX tab under *Run route*
    and *Virtual rider*) shift gears during a ride (also in virtual mode) and
    immediately update speed `v` and resistance power; the *Run route* panel
    shows the current gear prominently between extra-tall **Gear - / Gear +**
    buttons (the loaded-route status line is omitted there since the route
    details are shown in the bottom panel).
  - **Fixed cadence for virtual rider (rpm)** sets the constant cadence used by
    the virtual rider to derive speed from the selected gear.
- Start route: the app takes ERG control (program 0) and updates target watts as the route progresses.
- **Altitude profile tab:** shows elevation over distance and the live position marker.
- **OSM map tab:** shows the GPX route on OpenTopoMap-style OSM tiles and a live position marker.
  - Use **Download map section** to cache tiles for the current visible map area (pan/zoom aware).
  - Choose zoom (`auto` or fixed 10–17). Cached tiles are stored in `~/.cache/daum_ergometer/tiles` by default.
  - Drag with left mouse button to pan, mouse wheel to zoom; **Reload map** recenters/redraws.
  - **Center map** checkbox (top of the GPX tab): while a route/virtual ride is
    running, the map recenters on the rider as soon as the position drifts more
    than 10% of the visible width/height away from the center.
  - All three rate controls sit in the same top options row as the **Auto-load**,
    **Split view** and **Center map** checkboxes:
  - **OSM (Hz)** dropdown (right of Center map, 1-10): selects how often
    the OSM map and live position marker are redrawn per second.
  - **Mapillary (Hz)** dropdown (0.05-10 Hz, default 0.2 Hz = every 5 s):
    independently controls how often Mapillary auto-fetches a new image as the
    rider moves; explicit **Fetch now** / position / direction changes still
    trigger an immediate fetch.
  - **Auto tiles (s)** spinbox (default 10 s, 0 = off): automatically downloads
    missing tiles for the currently visible OSM view every N seconds as the
    rider advances, so no manual **Download map section** is needed.
  - If tiles are not downloaded or Tk cannot decode a tile PNG, the route is still drawn on a placeholder grid.
- **Mapillary tab:** fetches live street-level imagery near the current GPX position/direction.
  - Set a Mapillary access token in the tab (or `MAPILLARY_ACCESS_TOKEN` env var). The token is stored in the app config. Use the **Client Token** from the Mapillary developer dashboard (not the Client Secret); the status line shows API errors such as authentication failures or missing coverage.
  - After saving the token, Mapillary automatically fetches an image for the current position of the already loaded GPX track (and keeps updating as position changes when Auto is enabled). **Fetch now** retries manually; **Open image** opens the last fetched JPEG in your image viewer.
  - Tk cannot display JPEG directly, so fetched images are decoded to PNG/PPM using Pillow (if installed) or a system tool (`ffmpeg`, ImageMagick `magick`/`convert`, or `djpeg`). Install one of these if the status reports that no JPEG decoder is available. Images are also cached in `~/.cache/daum_ergometer/mapillary`.
- **Split view checkbox (GPX route tab):** shows OSM map and Mapillary side-by-side (same size) for live cycling view. Switching to the **OSM map** or **Mapillary** tab moves the shared panes back into full-size individual views (and back to Split view when selected), so every tab stays live and shows the current map/image.
- Live progress follows cockpit distance (or synthetic distance in virtual mode);
  the OSM position marker refreshes at the selected **OSM (Hz)** rate.
- The bottom **Route / progress** section shows live **HEARTRATE** (bpm) and
  **CADENCE** (rpm) just above the large ~10 mm bold Arial **POWER / DIST / SPEED**
  readout (falls back to DejaVu Sans if Arial is unavailable), with a compact
  live altitude profile and red position marker directly to the right of
  **SPEED** (visible in Split view and the individual GPX tabs).
  On window resize, the lower-panel fonts are scaled dynamically so that
  **POWER / DIST / SPEED** always stays on one line, **Route / progress**
  stays on two lines, and the OSM / Mapillary display remains at least one
  third of the application window height.
- The right-hand column of the GPX tab shows a live **Nearest webcam** panel
  (the same image as in the Webcam tab) instead of duplicate resistance
  controls. The resistance formula, fixed virtual-rider cadence and 10 gear
  unfoldings are in the **User data** tab under **Resistance Calculation**;
  **Start offset (km)**, **Run route** and **Virtual rider** remain on the GPX tab.
- A small line right above the connection status shows the date and time of the
  most recent update to the application's Python source files.
- Pause sets target to 25 W; stop releases control.
- Only one automatic mode runs at a time (workout, GPX route or virtual ride).

#### Virtual rider

- Select **VIRTUAL RIDER** in the connection drop-down and press **Connect**.
- In the **User data** tab -> **Resistance Calculation**, set the **Fixed cadence
  for virtual rider (rpm)**, gear unfoldings and resistance formula, then press
  **Save locally** (rider **Weight** is used as `m` in the formula).
- On the GPX tab choose the current start position (offset or right-click the OSM
  map -> *set starting point*), optionally toggle *reverse direction*, then press
  **START** in the Virtual rider section. **STOP** ends the ride. Pause/Resume
  work here too.
- Speed is computed from the selected gear's unfolding and the fixed cadence
  (`v = rollout_m * cadence_rpm * 0.06`); resistance power follows the formula
  with the current GPX slope. **Gear - / Gear +**, cadence or formula changes
  (including **Refresh**) take effect immediately while riding. All live views
  (altitude profile, OSM map, Mapillary, split view) update during the ride.

### IP-Radio

- The **IP-Radio** main tab shows internet radio stations for the currently
  selected OSM map region (or GPX route area if the map is not open):
  - Reverse geocoding (BigDataCloud, Nominatim fallback) identifies the
    country/state/city of the map center.
  - Stations come from the free **Radio Browser** API: geo-tagged stations near
    the visible map area first, followed by state and country stations, sorted by
    popularity (broken streams hidden).
  - **Auto-update with map view** refreshes stations when you switch to the tab
    after moving to a new map region; **Find stations** / **Refresh region**
    reloads immediately. Latitude/longitude can also be entered manually.
  - **Filter** narrows the station list by name, region or tags.
  - **Play selected** / **Stop** use an installed system audio player
    (`mpv`, `ffplay`, `vlc`/`cvlc`, `mplayer`, `mpg123`, `gst-launch-1.0`, or
    `xdg-open`); install one of these to hear streams. **Open homepage** and
    **Copy stream URL** are always available.
  - Uses only the Python standard library; internet access is required.

### Webcam

- The **Webcam** main tab shows the live image of the nearest public webcam to
  the current OSM map view center (or GPX route area):
  - Camera catalog from **foto-webcam.eu** (public metadata with live JPEG
    URLs, mostly Alps / central Europe); falls back to nearby OpenStreetMap
    `contact:webcam` POIs resolved to a direct image URL via Overpass API.
  - **Auto-switch to nearest** checks every **Check nearest (s)** seconds
    (default **120 s = 2 minutes**) and switches when a webcam is clearly nearer
    (>100 m) or the current camera fails; moving the map to a new region also
    triggers an immediate search.
  - **Image refresh (s)** controls how often the live JPEG is reloaded
    (default 20 s). Use **Search now**, **Refresh image** and **Open webcam page**
    for manual control.
  - Uses only the Python standard library; internet access is required.

### User data

- Person slot, age, gender, height, weight and body fat.
- Coaching level and training frequency.
- Power, pulse, time, distance and energy limits, plus virtual rider power.
- **Save locally** keeps the values in `~/.config/daum_ergometer/settings.json`;
  they are restored on the next start.
- Send the profile to the cockpit (real connection) or read the current person/program.

### Cockpit

- Read version, program/person, language, clock and date.
- Sync clock and date to the PC.
- Set language.
- Read temperature.
- Read a raw 16-byte person-data block.
- Experimental wakeup/sleep.
- Documented `Reset_Device`.

### Recording & log

- Choose a recording folder and file base name.
- Add notes.
- Start/stop recording.
- Auto-record when pedalling or when a workout starts.
- Live session statistics.
- Event log with optional raw serial frames.

---

## Recording files

The default folder is `~/DaumTraining`. Each recording creates a pair of files:

```text
daum_training_2026-11-09_18-30-00.csv
daum_training_2026-11-09_18-30-00.json
```

### CSV columns

| Column | Meaning |
| --- | --- |
| `timestamp` | PC wall-clock time (ISO 8601, milliseconds) |
| `session_s` | Seconds since recording started |
| `device_time_s` | Cockpit training time in seconds |
| `power_w` | Power in watts |
| `cadence_rpm` | Cadence in rpm |
| `speed_kmh` | Speed in km/h |
| `heart_rate_bpm` | Heart rate in bpm |
| `distance_km` | Cockpit distance in km |
| `energy_kj` | Cockpit physical energy in kJ |
| `energy_real_kj` | Cockpit real/effective energy in kJ |
| `gear` | Gear reported by the cockpit |
| `program` | Cockpit program number |
| `person` | Person slot |
| `pedaling` | 1 while pedalling, 0 at standstill |
| `pulse_state` | Cockpit pulse state (0–5) |
| `target_watts` | Target power selected in the GUI |
| `source` | `serial` or `simulation` |

The worker polls `Run_Data` every 500 ms by default, so a recording normally has
about two rows per second. The cockpit itself updates its training values on a
roughly one-second cycle; consecutive rows can therefore contain the same
values.

### JSON summary

The JSON file contains:

- start/end timestamps and duration,
- CSV path and source,
- metadata (notes, workout, port, person, weight),
- statistics: sample count, average/max power, average/max heart rate,
  average/max cadence, max speed, distance and energy.

---

## Workout JSON format

A workout file is a small JSON document:

```json
{
  "name": "My 20 minute session",
  "description": "Warm-up and two blocks",
  "steps": [
    {"duration_s": 300, "watts": 100, "label": "Warm-up"},
    {"duration_s": 600, "watts": 180, "label": "Block 1"},
    {"duration_s": 300, "watts": 120, "label": "Recovery"},
    {"duration_s": 600, "watts": 180, "label": "Block 2"},
    {"duration_s": 300, "watts": 90,  "label": "Cool-down"}
  ]
}
```

Durations are in seconds. Target watts are clamped to 25–800 W. Workout files
can be loaded and saved from the Workout tab.

---

## Safety and limitations

- **Use at your own risk.** Incorrect serial commands can overwrite cockpit
  data or firmware, according to the official document. The application only
  sends documented commands, enforces the packet gap and waits for
  acknowledgements, but that is not a guarantee.
- **ERG control only works in cockpit program 0** (free training). In other
  programs the cockpit controls the load itself.
- **The application never sends 0 W.** To leave ERG mode, use **Release** or
  **EMERGENCY STOP / RELEASE**.
- **Release on disconnect.** Disconnecting or closing the application attempts
  `Stop_Prog` + `Set_Prog 0` so the cockpit does not remain in a fixed
  resistance mode. If the cable is already unplugged this cannot work; use the
  cockpit controls.
- **Start low.** Begin at 25–50 W and increase gradually.
- **Keep the cockpit controls accessible.** The application is not a substitute
  for the bike's own stop/emergency controls.
- **Pulse and speed limits.** `Set_Puls` is sent only in the documented
  80–199 bpm range; `Set_Speed` only in 5–99 km/h. The application refuses to
  send 0 for either command.
- **Gears.** `Set_Gang` is documented for distance programs; in program 0 the
  cockpit may ignore it for resistance.
- **Sleep/wakeup are experimental.** The official document is internally
  inconsistent about the command numbers and says these functions were not
  activated in 2003. They may cause a link loss.
- **Temperature is optional.** Some cockpits do not answer `Get_Temperatur`.
- **Not a medical device.** Do not use it for diagnosis or treatment. Consult a
  doctor before starting a training program if you have health concerns.

---

## Protocol reference

The implementation follows the official DAUM document:

> DAUM electronic GmbH, *RS232-Schnittstellen-Beschreibung für ergo_bike*,
> Version 1.4.4, 16.12.2003.

Serial settings:

```text
9600 baud, 8 data bits, no parity, 1 stop bit
minimum 50 ms between packets (the app uses 55 ms)
cockpit is passive: it only answers requests
```

Important commands used by the app:

| Command | Code | Purpose |
| --- | --- | --- |
| `Get_Adress` | `0x11` | Discover cockpit address |
| `Check_Cockpit` | `0x10` | Ping |
| `Reset_Device` | `0x12` | Reset cockpit software |
| `Start_Prog` | `0x21` | Start selected program |
| `Stop_Prog` | `0x22` | Stop program |
| `Set_Prog` | `0x23` | Select program 0–79 |
| `Set_Person` | `0x24` | Send user profile |
| `Run_Data` | `0x40` / `0x41` | Live training frame |
| `Set_Watt` | `0x51` | Target power / 5 W |
| `Set_Puls` | `0x52` | Pulse limit 80–199 |
| `Set_Gang` | `0x53` | Gear 1–28 |
| `Set_Speed` | `0x54` | Speed target 5–99 |
| `Set_Language` | `0x60` | 0 German, 1 English, 2 French, 3 Italian |
| `Get_Language` | `0x61` | Read language |
| `Set_Timer` / `Get_Timer` | `0x62` / `0x63` | Clock |
| `Set_Date` / `Get_Date` | `0x64` / `0x65` | Date |
| `Get_Prog` | `0x66` | Program (response header `0x67`) |
| `Get_Person` | `0x67` | Person (response header `0x66`) |
| `Set_Watt_Profile` | `0x68` | Increment/decrement watt profile |
| `Get_Version` | `0x73` | Firmware/version |
| `Get_Person_Data` | `0x74` | 16-byte person block |

`Run_Data` frame layout (19 bytes, offsets are zero-based):

| Offset | Meaning |
| --- | --- |
| 0 | `0x40` or `0x41` |
| 1 | Cockpit address |
| 2 | Program |
| 3 | Person |
| 4 | Pedalling state (0/1; some firmware adds `0x80`) |
| 5 | Power / 5 W |
| 6 | Cadence rpm |
| 7 | Speed km/h |
| 8–9 | Distance, little-endian, 100 m units |
| 10–11 | Training time, little-endian, seconds |
| 12–13 | Physical energy, little-endian, 100 J units |
| 14 | Heart rate bpm |
| 15 | Pulse state |
| 16 | Gear |
| 17–18 | Real energy, little-endian, 100 J units |

`Get_Prog` and `Get_Person` intentionally have swapped response headers in the
official document. The application accepts both headers for both commands.

`Set_Date` is documented with response header `0x62` (apparently a typo); the
application accepts both `0x64` and `0x62`.

`Get_Temperatur` is documented as a 3-byte response but the temperature word
needs four bytes. The application tries the 4-byte form first, then the 3-byte
form, and reports “not supported” if neither answers.

`Set_Person` sends 13 data bytes after command + address and expects a 16-byte
response (the extra byte is the pedalling state).

---

## Troubleshooting

### “Tkinter is not installed”

Install the system Tk package:

```bash
sudo apt install python3-tk        # Debian/Ubuntu
sudo dnf install python3-tkinter   # Fedora
sudo pacman -S tk                 # Arch
```

### “pyserial is not installed”

```bash
python3 -m pip install pyserial
# or
sudo apt install python3-serial
```

### No serial ports are listed

- Check the USB adapter with `dmesg | tail` and
  `python3 -m serial.tools.list_ports -v`.
- Try another USB port/cable.
- Make sure the adapter is not a phone/charging-only cable.
- Press **Refresh** after plugging it in.

### “Permission denied” on `/dev/ttyUSB0`

Add your user to the `dialout` group, then log out and back in:

```bash
sudo usermod -aG dialout "$USER"
```

### No answer from the cockpit

- Return the cockpit to its normal training/main screen, not a menu.
- Check the cable and the adapter.
- Verify the cockpit is switched on.
- Try **SIMULATION** to confirm the GUI works.
- The app falls back to address `0x00` if `Get_Adress` does not answer; some
  cockpits use another address.
- Close other programs that may own the serial port (ergo_win, daumUSB, etc.).

### Link lost during a session

The worker declares a link loss after four failed `Run_Data` polls (about two
seconds). The recording is closed and finalized, and the GUI disconnects.
Check the cable, the cockpit screen and the adapter, then reconnect.

### The resistance does not change

- Watt control only works in **program 0** (free training). Press **Take
  control** or **Apply** to enter program 0.
- Start pedalling; many cockpits do not regulate below a minimum cadence.
- `Set_Gang` may be ignored in program 0.
- Try 25–50 W first, then increase.
- The cockpit may be in a menu or a cockpit program; stop it and return to
  program 0.

### The cockpit keeps a fixed resistance after closing the app

The app attempts a safety release on disconnect/close. If the cable was already
unplugged or the cockpit is unresponsive, use the cockpit's own controls. To
avoid this situation, press **Release** before unplugging.

### No display

Run the application from a desktop session, or use SSH X11 forwarding. A
headless server cannot create a Tk window.

---

## Tests

The repository contains hardware-free tests for the protocol, simulator,
workouts and recorder:

```bash
python3 -m unittest discover -s tests -v
```

The tests do not open a serial port and do not require a bike. They cover:

- `Run_Data` parsing (including standstill),
- address/version discovery in the simulator,
- take-control/release behavior,
- refusal to send `Set_Watt 0`,
- `Set_Person` payload layout,
- gear/program/language/timer/date/temperature commands,
- workout step lookup and JSON round-trip,
- CSV/JSON recording,
- GPX loading and grade-to-watts mapping,
- OSM/OpenTopoMap tile bounds/zoom/download helper logic.

The GUI itself needs a real Tkinter installation and a display; it is not
covered by the headless tests.

---

## Project layout

```text
daum-ergometer/
├── run.py                       # main entry point
├── requirements.txt             # pyserial
├── README.md
├── LICENSE                      # MIT
├── daum_ergometer/
│   ├── __init__.py
│   ├── __main__.py              # python -m daum_ergometer
│   ├── protocol.py              # serial protocol, transports, simulator
│   ├── worker.py                # background serial worker
│   ├── recorder.py              # CSV + JSON recording
│   ├── workouts.py              # workout model and templates
│   ├── gpx.py                   # GPX import and grade->watts mapping
│   ├── osm_map.py               # OpenTopoMap tile bounds/download/cache helpers
│   ├── settings.py              # persistent UI settings (last GPX dir/dialog size)
│   ├── ip_radio.py              # region-aware Radio Browser lookup + player
│   ├── webcam.py                # nearest public webcam lookup + live JPEG
│   └── gui.py                   # Tkinter GUI
└── tests/
    └── test_core.py             # hardware-free tests
```

---

## References

- Official DAUM RS232 interface description (PDF):
  <https://daum-electronic.de/wp-content/uploads/2022/02/interface_2003_offiz191203.pdf>
- `weinzmi/daumUSB2BLE` – working reference implementation:
  <https://github.com/weinzmi/daumUSB2BLE>
- `nicks-technik/daum-bridge` – protocol notes and bridge:
  <https://github.com/nicks-technik/daum-bridge>
- `weinzmi/ergoFACE` – hardware interface and run-data reference for the DAUM
  Ergobike 8008 TRS:
  <https://github.com/weinzmi/ergoFACE>

The protocol details used here come from the official document and the DAUM
reference projects above.

---

## License

MIT. See `LICENSE` for the full text. The protocol document remains the
property of DAUM electronic GmbH.
