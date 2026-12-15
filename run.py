#!/usr/bin/env python3
"""Entry point: `python run.py` launches the Study Assistant desktop app."""
import sys

if getattr(sys, "frozen", False):
    # Windowed (no-console) builds have no stdout/stderr; any library that
    # writes a warning would crash the app. Route them to a log in the user's
    # data folder instead — it doubles as a debugging aid on other machines.
    from studyassistant.config import ROOT
    _log = open(ROOT / "app.log", "a", encoding="utf-8", errors="replace")
    if sys.stdout is None:
        sys.stdout = _log
    if sys.stderr is None:
        sys.stderr = _log

from studyassistant.main import main

if __name__ == "__main__":
    raise SystemExit(main())
