"""Allow ``python -m nova``."""

import sys

from nova.app import main

if __name__ == "__main__":
    sys.exit(main())
