# SPDX-License-Identifier: GPL-3.0-or-later
"""Package entry point: GUI by default, --headless, or `ctl` subcommand."""

from __future__ import annotations

import sys


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if args and args[0] == "ctl":
        from . import ctl
        return ctl.main(args[1:])
    if "--headless" in args:
        from . import headless
        rest = [a for a in args if a != "--headless"]
        return headless.main(rest)
    from . import gui
    return gui.main(args)


if __name__ == "__main__":
    raise SystemExit(main())
