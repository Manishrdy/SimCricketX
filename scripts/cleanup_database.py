"""Optional manual preview or cleanup using the application's retention rules."""
import argparse
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from services.data_retention import cleanup


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', required=True)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument('--dry-run', action='store_true')
    modes.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    try:
        stats = cleanup(args.db, args.apply)
        print('Committed' if args.apply else 'DRY RUN', stats)
    except (OSError, RuntimeError, sqlite3.Error) as exc:
        parser.exit(1, f'Cleanup failed: {exc}\n')
