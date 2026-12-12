"""Encrypt a real PayPing database with the backup tool, then decrypt and restore it."""

from __future__ import annotations

import importlib.util
import os
import shutil
import sqlite3
import stat
import subprocess
from datetime import date
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

pytestmark = pytest.mark.skipif(
    not (shutil.which("age") and shutil.which("age-keygen")), reason="age is not installed"
)


def _load(name: str):
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), ROOT / "deploy" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _keypair(tmp_path: Path) -> tuple[Path, str]:
    identity = tmp_path / "key.txt"
    # The server's age (Debian) only understands classic X25519 keys.
    command = ["age-keygen", "-o", str(identity)]
    if "-pq" in subprocess.run(["age-keygen", "--help"], capture_output=True, text=True, check=False).stderr:
        command.insert(1, "-pq=false")
    subprocess.run(command, check=True, capture_output=True)
    recipient = subprocess.run(
        ["age-keygen", "-y", str(identity)], check=True, capture_output=True, text=True
    ).stdout.strip()
    return identity, recipient


def _decrypt(backup: Path, identity: Path, restored: Path) -> Path:
    subprocess.run(["age", "-d", "-i", str(identity), "-o", str(restored), str(backup)], check=True)
    return restored


async def _seed(db) -> None:
    await db.ensure_space(42, "private")
    await db.create_subscription(
        chat_id=42,
        created_by_user_id=42,
        created_by_name="А",
        name="Аренда",
        amount_minor=5000000,
        currency="RUB",
        billing_period="monthly",
        next_billing_date=date(2027, 1, 10),
        anchor_day=10,
        remind_days=[0],
    )


async def test_backup_encrypts_and_restores(db, tmp_path):
    await _seed(db)
    with sqlite3.connect(db._path) as raw:
        raw.execute("INSERT INTO dialogs VALUES ('draft', 'state', '{\"name\": \"secret draft\"}', 0)")
    identity, recipient = _keypair(tmp_path)
    out = tmp_path / "backups" / "payping.sqlite.age"
    out.parent.mkdir()

    _load("backup-sqlite").backup(Path(db._path), out, recipient)

    assert stat.S_IMODE(os.stat(out).st_mode) == 0o600
    assert not out.with_name(out.name + ".pending").exists()
    encrypted = out.read_bytes()
    assert encrypted.startswith(b"age-encryption.org/")
    assert "Аренда".encode() not in encrypted

    counts = _load("verify-backup").verify(out, identity)
    assert counts == {"spaces": 1, "subscriptions": 1, "payment_history": 0}
    assert list(tmp_path.glob("**/restored.sqlite")) == []

    # Drafts are left out of backups.
    with sqlite3.connect(_decrypt(out, identity, tmp_path / "restored.sqlite")) as conn:
        assert conn.execute("SELECT COUNT(*) FROM dialogs").fetchone() == (0,)
        assert conn.execute("SELECT name FROM subscriptions").fetchall() == [("Аренда",)]


async def test_backup_never_overwrites_an_existing_file(db, tmp_path):
    await _seed(db)
    _, recipient = _keypair(tmp_path)
    out = tmp_path / "payping.sqlite.age"
    out.write_bytes(b"older backup")
    with pytest.raises(FileExistsError):
        _load("backup-sqlite").backup(Path(db._path), out, recipient)
    assert out.read_bytes() == b"older backup"


async def test_verify_rejects_a_backup_for_another_key(db, tmp_path):
    await _seed(db)
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    _, recipient = _keypair(tmp_path / "a")
    other_identity, _ = _keypair(tmp_path / "b")
    out = tmp_path / "payping.sqlite.age"
    _load("backup-sqlite").backup(Path(db._path), out, recipient)
    with pytest.raises(subprocess.CalledProcessError):
        _load("verify-backup").verify(out, other_identity)
