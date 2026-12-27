#!/usr/bin/env python3
"""Start the DAUM 8008 TRS control application."""

from __future__ import annotations

import sys


def _fail(message: str) -> None:
    print(message, file=sys.stderr)
    raise SystemExit(1)


try:
    from daum_ergometer.gui import main
except ModuleNotFoundError as exc:
    missing = exc.name or ""
    if missing in {"tkinter", "_tkinter"}:
        _fail(
            "Tkinter is not installed.\n\n"
            "On Debian/Ubuntu:  sudo apt install python3-tk\n"
            "On Fedora:         sudo dnf install python3-tkinter\n"
            "On Arch:           sudo pacman -S tk"
        )
    if missing == "serial":
        _fail(
            "pyserial is not installed.\n\n"
            "Install it with:  python3 -m pip install pyserial\n"
            "or:               sudo apt install python3-serial"
        )
    raise


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:  # pragma: no cover - depends on desktop session
        if "no display" in str(exc).lower() or "couldn't connect to display" in str(exc).lower():
            _fail(
                "No graphical display was found.\n"
                "Run this program from a desktop session (X11/Wayland), or "
                "use SSH X11 forwarding."
            )
        raise
