"""`python -m elamness`: the `elam` command, for when its folder is not on PATH."""

import sys

from .cli import main

if __name__ == "__main__":
    sys.exit(main())
