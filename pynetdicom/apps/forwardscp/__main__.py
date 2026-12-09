"""Allow ``python -m pynetdicom.apps.forwardscp``."""

from pynetdicom.apps.forwardscp.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
