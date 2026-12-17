"""Allow invoking via `python -m listing_sniper`."""

import sys

from .main import main

if __name__ == "__main__":
    sys.exit(main())
