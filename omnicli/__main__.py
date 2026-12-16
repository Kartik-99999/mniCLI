"""Module execution entrypoint for `python3 -m omnicli`."""

from __future__ import annotations

import sys

from omnicli.cli import main

if __name__ == "__main__":
    sys.exit(main())
