"""Decrypt a PayPing backup into a private temporary directory and check that it restores.

Run it where the private age key lives, for example on your own computer:

    python3 deploy/verify-backup.py --backup payping-20261212-033000.sqlite.age \
        --identity ~/.config/payping/backup-key.txt

The decrypted copy is deleted afterwards. Nothing is written next to the backup.
"""

import argparse
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

REQUIRED_TABLES = ("spaces", "subscriptions", "payment_history")


def verify(backup: Path, identity: Path) -> dict[str, int]:
    """Return row counts of the main tables, or raise if the backup cannot be restored."""
    with TemporaryDirectory(prefix="payping-restore-") as directory:
        restored = Path(directory) / "restored.sqlite"
        subprocess.run(
            ["age", "--decrypt", "--identity", str(identity), "--output", str(restored), str(backup)],
            check=True,
        )
        with closing(sqlite3.connect(restored.as_uri() + "?mode=ro", uri=True)) as conn:
            if conn.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                raise RuntimeError("Restored database failed integrity_check")
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_schema WHERE type='table'")}
            missing = [name for name in REQUIRED_TABLES if name not in tables]
            if missing:
                raise RuntimeError(f"Restored database has no tables: {', '.join(missing)}")
            return {
                name: conn.execute(f'SELECT COUNT(*) FROM "{name}"').fetchone()[0]
                for name in REQUIRED_TABLES
            }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--backup", type=Path, required=True)
    parser.add_argument("--identity", type=Path, required=True, help="private age key file")
    args = parser.parse_args()
    try:
        counts = verify(args.backup, args.identity)
    except (OSError, subprocess.CalledProcessError, sqlite3.Error, RuntimeError) as exc:
        print(f"Backup check FAILED: {exc}", file=sys.stderr)
        sys.exit(1)
    print("Backup restores fine: " + ", ".join(f"{name} {count}" for name, count in counts.items()))
