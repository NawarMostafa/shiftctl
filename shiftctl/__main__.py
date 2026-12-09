"""Allow ``python3 -m shiftctl``."""

import sys

from shiftctl.cli import main

if __name__ == "__main__":
    sys.exit(main())
