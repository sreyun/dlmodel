"""SQLite persistence for deployments (same database file as tasks)."""

from __future__ import annotations

import json
from uuid import uuid4

import aiosqlite

from app import db

_MUTABLE = frozenset({"name", "port", "config", "api_key", "container_id", "status", "message"})


def _decode(row: aiosqlite.Row) -> dict:
    data = dict(row)
    try:
        data["config"] = json.loads(data.get("config") or "{}")
    except ValueError:
        data["config"] = {}
    return data


async def insert(deployment: dict) -> str:
    dep_id = deployment.get("id") or uuid4().hex
    now = db._now_iso()
    async with aiosqlite.connect(db._DB_PATH) as conn:
        await conn.execute(
            """
            INSERT INTO deployments (
                id, name, engine, model, served_name, port, config, api_key,
                container_id, status, message, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                dep_id,
                deployment["name"],
                deployment["engine"],
                deployment["model"],
                deployment["served_name"],
                deployment.get("port"),
                json.dumps(deployment.get("config") or {}),
                deployment.get("api_key", ""),
                deployment.get("container_id", ""),
                deployment.get("status", "pending"),
                deployment.get("message", ""),
                now,
                now,
            ),
        )
        await conn.commit()
    return dep_id


async def update(dep_id: str, **fields) -> None:
    unknown = set(fields) - _MUTABLE
    if unknown:
        raise ValueError(f"非法部署字段：{', '.join(sorted(unknown))}")
    if "config" in fields:
        fields["config"] = json.dumps(fields["config"])
    fields["updated_at"] = db._now_iso()
    cols = ", ".join(f"{key} = ?" for key in fields)
    async with aiosqlite.connect(db._DB_PATH) as conn:
        await conn.execute(
            f"UPDATE deployments SET {cols} WHERE id = ?", (*fields.values(), dep_id)
        )
        await conn.commit()


async def get(dep_id: str) -> dict | None:
    async with aiosqlite.connect(db._DB_PATH) as conn:
        conn.row_factory = aiosqlite.Row
        cur = await conn.execute("SELECT * FROM deployments WHERE id = ?", (dep_id,))
        row = await cur.fetchone()
    return _decode(row) if row else None


async def list_all() -> list[dict]:
    async with aiosqlite.connect(db._DB_PATH) as conn:
        conn.row_factory = aiosqlite.Row
        cur = await conn.execute("SELECT * FROM deployments ORDER BY created_at DESC")
        rows = await cur.fetchall()
    return [_decode(r) for r in rows]


async def delete(dep_id: str) -> None:
    async with aiosqlite.connect(db._DB_PATH) as conn:
        await conn.execute("DELETE FROM deployments WHERE id = ?", (dep_id,))
        await conn.commit()
