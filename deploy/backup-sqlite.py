"""Encrypt a verified online SQLite snapshot without replacing existing backups."""

import argparse
import os
import sqlite3
import subprocess
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory


def backup(source: Path, destination: Path, recipient: str) -> None:
    with TemporaryDirectory(prefix="payping-backup-") as directory:
        snapshot = Path(directory) / "snapshot.sqlite"
        with (
            closing(sqlite3.connect(source.resolve().as_uri() + "?mode=ro", uri=True)) as live,
            closing(sqlite3.connect(snapshot)) as copy,
        ):
            live.backup(copy)
            if copy.execute("SELECT 1 FROM sqlite_schema WHERE name='dialogs'").fetchone():
                copy.execute("DELETE FROM dialogs")
                copy.commit()
                copy.execute("VACUUM")
            if copy.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                raise RuntimeError("SQLite snapshot failed integrity_check")
        # Use a private temporary file and publish only a complete encrypted snapshot.
        pending = destination.with_name(destination.name + ".pending")
        descriptor = os.open(pending, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        try:
            with os.fdopen(descriptor, "wb") as encrypted:
                subprocess.run(
                    ["age", "--encrypt", "--recipient", recipient, str(snapshot)],
                    stdout=encrypted,
                    check=True,
                )
                encrypted.flush()
                os.fsync(encrypted.fileno())
            os.link(pending, destination)
        finally:
            pending.unlink()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--recipient", required=True)
    args = parser.parse_args()
    backup(args.db, args.out, args.recipient)
