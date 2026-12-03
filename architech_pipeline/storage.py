"""Deduplicated, integrity-checked checkpoint objects shared with LangGraph.

Objects commit before a checkpoint can refer to them. Interrupted saves can leave
unreferenced objects, never references to uncommitted objects. No garbage
collection runs automatically: historical graph checkpoints remain readable.
"""

from __future__ import annotations

import base64
import hashlib
import json
import time
import zlib

from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer

FORMAT = "devloop-cas-v1"
THRESHOLD = 4096


class ObjectCodec:
    def __init__(self, db):
        self.db = db
        self.serde = JsonPlusSerializer()
        self.read_cache = {}
        self.inserted_bytes = 0

    def encode(self, value):
        if type(value) is dict and all(type(k) is str for k in value):
            node = ["d", {k: self.encode(v) for k, v in sorted(value.items())}]
        elif type(value) in (list, tuple):
            node = [
                "l" if type(value) is list else "t",
                [self.encode(v) for v in value],
            ]
        elif value is None or type(value) in (str, int, bool, float):
            node = ["v", value]
        else:
            kind, data = self.serde.dumps_typed(value)
            node = ["s", kind, base64.b64encode(data).decode("ascii")]
        raw = json.dumps(
            node, ensure_ascii=False, allow_nan=False, separators=(",", ":")
        ).encode()
        if len(raw) < THRESHOLD:
            return node
        key = hashlib.sha256(raw).hexdigest()
        if self.db.execute("SELECT 1 FROM objects WHERE digest=?", (key,)).fetchone():
            return ["r", key]
        data = zlib.compress(raw)
        cursor = self.db.execute(
            "INSERT OR IGNORE INTO objects VALUES (?, ?)", (key, data)
        )
        if cursor.rowcount:
            self.inserted_bytes += len(data)
        return ["r", key]

    def resolve(self, node):
        while node[0] == "r":
            value = node[1]
            if value not in self.read_cache:
                row = self.db.execute(
                    "SELECT body FROM objects WHERE digest=?", (value,)
                ).fetchone()
                if row is None:
                    raise ValueError(f"Missing checkpoint object: {value}")
                try:
                    raw = zlib.decompress(row[0])
                except zlib.error as exc:
                    raise ValueError("Checkpoint object integrity failure") from exc
                if hashlib.sha256(raw).hexdigest() != value:
                    raise ValueError("Checkpoint object integrity failure")
                self.read_cache[value] = json.loads(raw)
            node = self.read_cache[value]
        return node

    def decode(self, node):
        node = self.resolve(node)
        tag, value = node[:2]
        if tag == "d":
            return {k: self.decode(v) for k, v in value.items()}
        if tag in {"l", "t"}:
            items = [self.decode(v) for v in value]
            return items if tag == "l" else tuple(items)
        if tag == "v":
            return value
        if tag == "s":
            return self.serde.loads_typed((value, base64.b64decode(node[2])))
        raise ValueError("Unknown checkpoint object encoding")

    def fields(self, node, names):
        """Read checkpoint identity without expanding every worker response."""
        tag, fields = self.resolve(node)
        if tag != "d":
            raise ValueError("Checkpoint root must be an object")
        return {
            name: self.decode(fields[name]) if name in fields else None
            for name in names
        }


class CheckpointSerializer:
    """Read historical LangGraph formats; write compact, shared object references."""

    def __init__(self, store):
        self.store = store
        self.legacy = JsonPlusSerializer()

    def dumps_typed(self, obj):
        started = time.perf_counter()
        with self.store._connect() as db:
            codec = ObjectCodec(db)
            root = codec.encode(obj)
        metrics = self.store.metrics
        metrics["graph_serialize_seconds"] = (
            metrics.get("graph_serialize_seconds", 0.0) + time.perf_counter() - started
        )
        metrics["graph_new_object_bytes"] = (
            metrics.get("graph_new_object_bytes", 0) + codec.inserted_bytes
        )
        return FORMAT, json.dumps(root, separators=(",", ":")).encode()

    def loads_typed(self, value):
        kind, data = value
        if kind != FORMAT:
            return self.legacy.loads_typed(value)
        with self.store._connect() as db:
            return ObjectCodec(db).decode(json.loads(data))
