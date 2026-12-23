#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Launcher for OpenWebRX+ Desktop Client."""

import sys

from owrxremote.__main__ import main

if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
