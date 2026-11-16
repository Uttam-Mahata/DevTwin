"""Small durable ledgers: inbound event de-duplication and idempotent egress.

Postgres-backed in production (tables created by ``setup()``), in-memory otherwise.
"""

from __future__ import annotations

from typing import Any


class Ledger:
    async def setup(self) -> None: ...
    async def first_seen(self, twin_id: str, event_id: str) -> bool:
        raise NotImplementedError

    async def egress_done(self, twin_id: str, key: str) -> dict[str, Any] | None:
        raise NotImplementedError

    async def record_egress(self, twin_id: str, key: str, receipt: dict[str, Any]) -> None:
        raise NotImplementedError


class MemoryLedger(Ledger):
    def __init__(self) -> None:
        self.seen: set[tuple[str, str]] = set()
        self.egress: dict[tuple[str, str], dict[str, Any]] = {}

    async def first_seen(self, twin_id, event_id):
        k = (twin_id, event_id)
        if k in self.seen:
            return False
        self.seen.add(k)
        return True

    async def egress_done(self, twin_id, key):
        return self.egress.get((twin_id, key))

    async def record_egress(self, twin_id, key, receipt):
        self.egress[(twin_id, key)] = receipt


class PostgresLedger(Ledger):
    def __init__(self, pool) -> None:
        self.pool = pool

    async def setup(self) -> None:
        async with self.pool.connection() as conn:
            await conn.execute(
                "CREATE TABLE IF NOT EXISTS twin_seen_events (twin_id text NOT NULL, event_id text NOT NULL, "
                "seen_at timestamptz NOT NULL DEFAULT now(), PRIMARY KEY (twin_id, event_id))")
            await conn.execute(
                "CREATE TABLE IF NOT EXISTS twin_egress_ledger (twin_id text NOT NULL, key text NOT NULL, "
                "receipt jsonb NOT NULL, at timestamptz NOT NULL DEFAULT now(), PRIMARY KEY (twin_id, key))")

    async def first_seen(self, twin_id, event_id):
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "INSERT INTO twin_seen_events (twin_id, event_id) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                (twin_id, event_id))
            return cur.rowcount == 1

    async def egress_done(self, twin_id, key):
        async with self.pool.connection() as conn:
            cur = await conn.execute("SELECT receipt FROM twin_egress_ledger WHERE twin_id=%s AND key=%s",
                                     (twin_id, key))
            row = await cur.fetchone()
            return (row["receipt"] if isinstance(row, dict) else row[0]) if row else None

    async def record_egress(self, twin_id, key, receipt):
        from psycopg.types.json import Jsonb

        async with self.pool.connection() as conn:
            await conn.execute(
                "INSERT INTO twin_egress_ledger (twin_id, key, receipt) VALUES (%s, %s, %s) "
                "ON CONFLICT (twin_id, key) DO NOTHING", (twin_id, key, Jsonb(receipt)))

    async def prune(self, days: int = 30) -> None:
        async with self.pool.connection() as conn:
            await conn.execute("DELETE FROM twin_seen_events WHERE seen_at < now() - make_interval(days => %s)",
                               (days,))
