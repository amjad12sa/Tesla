"""Compatibility entry point for `python3 check_models.py [substring]`."""

import argparse
import sys

from tesla import run_action, scan

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("filter", nargs="?", default="")
    args = parser.parse_args()
    sys.exit(run_action(lambda: scan(query=args.filter, legacy=True)))
