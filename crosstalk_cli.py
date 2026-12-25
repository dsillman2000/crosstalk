#!/usr/bin/env python3
"""Backwards-compatible wrapper for the Crosstalk CLI (delegates to app.cli.main)."""

from app.cli import main

if __name__ == "__main__":
    main()
