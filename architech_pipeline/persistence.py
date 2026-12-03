"""SQLite checkpoints, effect journal, and disposable human-readable exports."""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import sqlite3
import stat
import tempfile
import time
from pathlib import Path

from .progress import render_card, snapshot
from .storage import FORMAT, ObjectCodec
from .tracker import render_master_plan


@contextlib.contextmanager
def workspace_lease(root):
    """Exclude all cooperating runs targeting the same canonical workspace."""
    workspace = Path(root).resolve(strict=True)
    if not workspace.is_dir():
        raise ValueError("Workspace must be a directory")
    directory = Path(tempfile.gettempdir()) / "devloop-workspace-locks"
    directory.mkdir(mode=0o700, exist_ok=True)
    info = directory.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        raise ValueError("Unsafe workspace lock directory")
    directory.chmod(0o700)
    name = hashlib.sha256(os.fsencode(workspace)).hexdigest() + ".lock"
    descriptor = os.open(
        directory / name, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600
    )
    with os.fdopen(descriptor, "r+") as lock:
        info = os.fstat(lock.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid():
            raise ValueError("Unsafe workspace lock file")
        os.fchmod(lock.fileno(), 0o600)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError("Another Devloop run owns this workspace") from exc
        try:
            yield workspace
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


class RunStore:
    def __init__(self, directory):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self.path = self.directory / "checkpoint.sqlite3"
        self.metrics = {
            "saves": 0,
            "save_seconds": 0.0,
            "new_object_bytes": 0,
            "export_seconds": 0.0,
            "export_bytes": 0,
            "exports": 0,
        }
        with self._connect() as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version not in (0, 1):
                raise ValueError(f"Unsupported checkpoint schema: {version}")
            db.executescript(
                "CREATE TABLE IF NOT EXISTS checkpoint (id INTEGER PRIMARY KEY CHECK(id=1), state TEXT NOT NULL); CREATE TABLE IF NOT EXISTS events (id INTEGER PRIMARY KEY, kind TEXT NOT NULL, payload TEXT NOT NULL); CREATE TABLE IF NOT EXISTS effects (operation_id TEXT PRIMARY KEY, payload TEXT NOT NULL, receipt TEXT);"
            )
            db.execute("PRAGMA user_version=1")
            db.execute(
                "CREATE TABLE IF NOT EXISTS objects (digest TEXT PRIMARY KEY, body BLOB NOT NULL)"
            )

    def _connect(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.execute("PRAGMA synchronous=FULL")
        return db

    @contextlib.contextmanager
    def lease(self):
        with (self.directory / "run.lock").open("a+") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise RuntimeError("Another process owns this Devloop run") from exc
            try:
                yield self
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)

    def _export(self, name, content):
        fd, filename = tempfile.mkstemp(dir=self.directory, prefix=".export-")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as file:
                file.write(content)
                file.flush()
                os.fsync(file.fileno())
            os.replace(filename, self.directory / name)
        finally:
            if os.path.exists(filename):
                os.unlink(filename)

    def save(self, state: dict, *, export=True):
        started = time.perf_counter()
        if export and state.get("assurance_schema") == 1:
            from .reporting import build_report

            state["assurance_report"] = build_report(state)
        with self._connect() as db:
            old = db.execute("SELECT state FROM checkpoint WHERE id=1").fetchone()
            if old:
                keys = ("run_id", "root", "project_root", "workspace_root")
                previous = json.loads(old[0])
                if set(previous) == {"format", "root"} and previous["format"] == FORMAT:
                    previous = ObjectCodec(db).fields(previous["root"], keys)
                for key in keys:
                    if previous.get(key) != state.get(key):
                        raise ValueError(f"Checkpoint identity changed: {key}")
            codec = ObjectCodec(db)
            encoded = json.dumps(
                {"format": FORMAT, "root": codec.encode(state)}, separators=(",", ":")
            )
            db.execute("INSERT OR REPLACE INTO checkpoint VALUES (1, ?)", (encoded,))
            db.execute(
                "INSERT INTO events(kind,payload) VALUES ('checkpoint', ?)", (encoded,)
            )
        self.metrics["saves"] += 1
        self.metrics["new_object_bytes"] += codec.inserted_bytes
        self.metrics["save_seconds"] += time.perf_counter() - started
        if export:
            started = time.perf_counter()
            report = json.dumps(state, sort_keys=True, ensure_ascii=False) + "\n"
            plan = render_master_plan(state)
            self._export("report.json", report)
            self._export("master-plan.md", plan)
            card = render_card(state, max_rows=None)
            view = json.dumps(snapshot(state), ensure_ascii=False, indent=2) + "\n"
            self._export("progress.md", card)
            self._export("progress.json", view)
            self.metrics["export_seconds"] += time.perf_counter() - started
            self.metrics["export_bytes"] += sum(
                len(s.encode()) for s in (report, plan, card, view)
            )
            self.metrics["exports"] += 1

    @staticmethod
    def _decode(db, encoded):
        value = json.loads(encoded)
        if set(value) == {"format", "root"} and value["format"] == FORMAT:
            return ObjectCodec(db).decode(value["root"])
        return value

    def load(self) -> dict:
        with self._connect() as db:
            row = db.execute("SELECT state FROM checkpoint WHERE id=1").fetchone()
        if not row:
            raise FileNotFoundError("No checkpoint exists for this run")
        with self._connect() as db:
            return self._decode(db, row[0])

    @classmethod
    def readonly(cls, directory):
        """Inspect a saved run without creating tables, saving, or inspecting source."""
        path = Path(directory).expanduser().resolve() / "checkpoint.sqlite3"
        with sqlite3.connect(path.as_uri() + "?mode=ro", uri=True) as db:
            row = db.execute("SELECT state FROM checkpoint WHERE id=1").fetchone()
            if row is None:
                raise FileNotFoundError("No checkpoint exists for this run")
            return cls._decode(db, row[0])

    def begin_effect(self, operation_id, payload: dict):
        encoded = json.dumps(payload, sort_keys=True)
        with self._connect() as db:
            row = db.execute(
                "SELECT payload FROM effects WHERE operation_id=?", (operation_id,)
            ).fetchone()
            if row and row[0] != encoded:
                raise ValueError("Operation ID reused with different intent")
            if not row:
                db.execute(
                    "INSERT INTO effects VALUES (?, ?, NULL)", (operation_id, encoded)
                )
                db.execute(
                    "INSERT INTO events(kind,payload) VALUES ('effect_started', ?)",
                    (json.dumps({"operation_id": operation_id, "payload": payload}),),
                )

    def finish_effect(self, operation_id, receipt: dict):
        with self._connect() as db:
            row = db.execute(
                "SELECT receipt FROM effects WHERE operation_id=?", (operation_id,)
            ).fetchone()
            if not row:
                raise ValueError("Cannot finish an unknown operation")
            encoded = json.dumps(receipt, sort_keys=True)
            if row[0] is not None and row[0] != encoded:
                raise ValueError("Operation already has a different receipt")
            db.execute(
                "UPDATE effects SET receipt=? WHERE operation_id=?",
                (encoded, operation_id),
            )
            db.execute(
                "INSERT INTO events(kind,payload) VALUES ('effect_finished', ?)",
                (json.dumps({"operation_id": operation_id, "receipt": receipt}),),
            )

    def has_effects(self) -> bool:
        with self._connect() as db:
            return bool(
                db.execute("SELECT EXISTS(SELECT 1 FROM effects)").fetchone()[0]
            )

    def get_effect(self, operation_id):
        with self._connect() as db:
            row = db.execute(
                "SELECT payload,receipt FROM effects WHERE operation_id=?",
                (operation_id,),
            ).fetchone()
        if not row:
            return None
        return {
            "operation_id": operation_id,
            "payload": json.loads(row[0]),
            "receipt": json.loads(row[1]) if row[1] else None,
            "status": "completed" if row[1] else "pending",
        }
