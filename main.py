"""Entrypoint for Win Agent HUD."""

from __future__ import annotations

import sys

from agent_hud.app import main

if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
