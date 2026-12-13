"""Small durable ledgers: inbound event de-duplication and idempotent egress.

Postgres-backed in production (tables created by ``setup()``), in-memory otherwise.
"""

from __future__ import annotations

from typing import Any


class Ledger:
    async def setup(self) -> None: ...
    async def first_seen(self, devtwin_id: str, event_id: str) -> bool:
        raise NotImplementedError

    async def egress_done(self, devtwin_id: str, key: str) -> dict[str, Any] | None:
        raise NotImplementedError

    async def record_egress(self, devtwin_id: str, key: str, receipt: dict[str, Any]) -> None:
        raise NotImplementedError


class MemoryLedger(Ledger):
    def __init__(self) -> None:
        self.seen: set[tuple[str, str]] = set()
        self.egress: dict[tuple[str, str], dict[str, Any]] = {}

    async def first_seen(self, devtwin_id, event_id):
        k = (devtwin_id, event_id)
        if k in self.seen:
            return False
        self.seen.add(k)
        return True

    async def egress_done(self, devtwin_id, key):
        return self.egress.get((devtwin_id, key))

    async def record_egress(self, devtwin_id, key, receipt):
        self.egress[(devtwin_id, key)] = receipt


class PostgresLedger(Ledger):
    def __init__(self, pool) -> None:
        self.pool = pool

    async def setup(self) -> None:
        async with self.pool.connection() as conn:
            await conn.execute(
                "CREATE TABLE IF NOT EXISTS devtwin_seen_events (devtwin_id text NOT NULL, event_id text NOT NULL, "
                "seen_at timestamptz NOT NULL DEFAULT now(), PRIMARY KEY (devtwin_id, event_id))")
            await conn.execute(
                "CREATE TABLE IF NOT EXISTS devtwin_egress_ledger (devtwin_id text NOT NULL, key text NOT NULL, "
                "receipt jsonb NOT NULL, at timestamptz NOT NULL DEFAULT now(), PRIMARY KEY (devtwin_id, key))")

    async def first_seen(self, devtwin_id, event_id):
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "INSERT INTO devtwin_seen_events (devtwin_id, event_id) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                (devtwin_id, event_id))
            return cur.rowcount == 1

    async def egress_done(self, devtwin_id, key):
        async with self.pool.connection() as conn:
            cur = await conn.execute("SELECT receipt FROM devtwin_egress_ledger WHERE devtwin_id=%s AND key=%s",
                                     (devtwin_id, key))
            row = await cur.fetchone()
            return (row["receipt"] if isinstance(row, dict) else row[0]) if row else None

    async def record_egress(self, devtwin_id, key, receipt):
        from psycopg.types.json import Jsonb

        async with self.pool.connection() as conn:
            await conn.execute(
                "INSERT INTO devtwin_egress_ledger (devtwin_id, key, receipt) VALUES (%s, %s, %s) "
                "ON CONFLICT (devtwin_id, key) DO NOTHING", (devtwin_id, key, Jsonb(receipt)))

    async def prune(self, days: int = 30) -> None:
        async with self.pool.connection() as conn:
            await conn.execute("DELETE FROM devtwin_seen_events WHERE seen_at < now() - make_interval(days => %s)",
                               (days,))
