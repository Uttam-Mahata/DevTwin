"""Small durable ledgers: inbound event de-duplication, idempotent egress, thread index,
polling cursors, daily spend tracking, and durable intake queue.

Postgres-backed in production (tables created by ``setup()``), in-memory otherwise.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any


class Ledger:
    async def setup(self) -> None: ...

    async def first_seen(self, devtwin_id: str, event_id: str) -> bool:
        raise NotImplementedError

    async def egress_done(self, devtwin_id: str, key: str) -> dict[str, Any] | None:
        raise NotImplementedError

    async def record_egress(self, devtwin_id: str, key: str, receipt: dict[str, Any]) -> None:
        raise NotImplementedError

    # ------------------------------------------------------------------ thread index
    async def upsert_thread(self, devtwin_id: str, thread_id: str, status: str) -> None:
        raise NotImplementedError

    async def list_threads(
        self,
        statuses: tuple[str, ...] | list[str] | None = None,
        *,
        devtwin_id: str | None = None,
        updated_before: datetime | None = None,
    ) -> list[dict[str, Any]]:
        raise NotImplementedError

    async def delete_thread_record(self, thread_id: str) -> None:
        raise NotImplementedError

    # ------------------------------------------------------------------ polling cursors
    async def get_cursor(self, key: str) -> str | None:
        raise NotImplementedError

    async def set_cursor(self, key: str, value: str) -> None:
        raise NotImplementedError

    # ------------------------------------------------------------------ daily spend
    async def record_spend(self, devtwin_id: str, sender_id: str, usd: float) -> None:
        raise NotImplementedError

    async def daily_spend(self, devtwin_id: str, sender_id: str | None = None) -> float:
        raise NotImplementedError

    # ------------------------------------------------------------------ durable intake queue
    async def enqueue_event(self, devtwin_id: str, event_id: str, payload: dict[str, Any]) -> bool:
        raise NotImplementedError

    async def claim_event(self, devtwin_id: str | None = None) -> dict[str, Any] | None:
        raise NotImplementedError

    async def ack_event(self, intake_id: int) -> None:
        raise NotImplementedError

    async def ack_event_by_key(self, devtwin_id: str, event_id: str) -> None:
        return None


class MemoryLedger(Ledger):
    def __init__(self) -> None:
        self.seen: set[tuple[str, str]] = set()
        self.egress: dict[tuple[str, str], dict[str, Any]] = {}
        self.threads: dict[str, dict[str, Any]] = {}
        self.cursors: dict[str, str] = {}
        self.spend: list[dict[str, Any]] = []
        self._intake: dict[int, dict[str, Any]] = {}
        self._intake_seq: int = 0

    async def first_seen(self, devtwin_id: str, event_id: str) -> bool:
        k = (devtwin_id, event_id)
        if k in self.seen:
            return False
        self.seen.add(k)
        return True

    async def egress_done(self, devtwin_id: str, key: str) -> dict[str, Any] | None:
        return self.egress.get((devtwin_id, key))

    async def record_egress(self, devtwin_id: str, key: str, receipt: dict[str, Any]) -> None:
        self.egress[(devtwin_id, key)] = receipt

    async def upsert_thread(self, devtwin_id: str, thread_id: str, status: str) -> None:
        self.threads[thread_id] = {
            "devtwin_id": devtwin_id,
            "thread_id": thread_id,
            "status": status,
            "updated_at": datetime.now(UTC),
        }

    async def list_threads(
        self,
        statuses: tuple[str, ...] | list[str] | None = None,
        *,
        devtwin_id: str | None = None,
        updated_before: datetime | None = None,
    ) -> list[dict[str, Any]]:
        allowed = set(statuses) if statuses is not None else None
        out: list[dict[str, Any]] = []
        for rec in self.threads.values():
            if allowed is not None and rec["status"] not in allowed:
                continue
            if devtwin_id is not None and rec["devtwin_id"] != devtwin_id:
                continue
            if updated_before is not None and rec["updated_at"] >= updated_before:
                continue
            out.append(dict(rec))
        return out

    async def delete_thread_record(self, thread_id: str) -> None:
        self.threads.pop(thread_id, None)

    async def get_cursor(self, key: str) -> str | None:
        return self.cursors.get(key)

    async def set_cursor(self, key: str, value: str) -> None:
        self.cursors[key] = value

    async def record_spend(self, devtwin_id: str, sender_id: str, usd: float) -> None:
        if usd <= 0:
            return
        self.spend.append({
            "devtwin_id": devtwin_id,
            "sender_id": sender_id,
            "usd": float(usd),
            "at": datetime.now(UTC),
        })

    async def daily_spend(self, devtwin_id: str, sender_id: str | None = None) -> float:
        day_start = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
        total = 0.0
        for row in self.spend:
            if row["devtwin_id"] != devtwin_id:
                continue
            if sender_id is not None and row["sender_id"] != sender_id:
                continue
            if row["at"] >= day_start:
                total += row["usd"]
        return total

    async def enqueue_event(self, devtwin_id: str, event_id: str, payload: dict[str, Any]) -> bool:
        k = (devtwin_id, event_id)
        if k in self.seen:
            return False
        self.seen.add(k)
        self._intake_seq += 1
        self._intake[self._intake_seq] = {
            "id": self._intake_seq,
            "devtwin_id": devtwin_id,
            "event_id": event_id,
            "payload": payload,
            "status": "pending",
            "created_at": datetime.now(UTC),
        }
        return True

    async def claim_event(self, devtwin_id: str | None = None) -> dict[str, Any] | None:
        for intake_id in sorted(self._intake):
            row = self._intake[intake_id]
            if row["status"] != "pending":
                continue
            if devtwin_id is not None and row["devtwin_id"] != devtwin_id:
                continue
            row["status"] = "claimed"
            return {
                "id": row["id"],
                "devtwin_id": row["devtwin_id"],
                "event_id": row["event_id"],
                "payload": row["payload"],
            }
        return None

    async def ack_event(self, intake_id: int) -> None:
        self._intake.pop(intake_id, None)

    async def ack_event_by_key(self, devtwin_id: str, event_id: str) -> None:
        to_remove = [
            iid for iid, row in self._intake.items()
            if row["devtwin_id"] == devtwin_id and row["event_id"] == event_id
        ]
        for iid in to_remove:
            self._intake.pop(iid, None)


class PostgresLedger(Ledger):
    def __init__(self, pool) -> None:
        self.pool = pool

    async def setup(self) -> None:
        async with self.pool.connection() as conn:
            await conn.execute(
                "CREATE TABLE IF NOT EXISTS devtwin_seen_events ("
                "devtwin_id text NOT NULL, event_id text NOT NULL, "
                "seen_at timestamptz NOT NULL DEFAULT now(), PRIMARY KEY (devtwin_id, event_id))"
            )
            await conn.execute(
                "CREATE TABLE IF NOT EXISTS devtwin_egress_ledger ("
                "devtwin_id text NOT NULL, key text NOT NULL, "
                "receipt jsonb NOT NULL, at timestamptz NOT NULL DEFAULT now(), PRIMARY KEY (devtwin_id, key))"
            )
            await conn.execute(
                "CREATE TABLE IF NOT EXISTS devtwin_threads ("
                "thread_id text PRIMARY KEY, devtwin_id text NOT NULL, status text NOT NULL, "
                "updated_at timestamptz NOT NULL DEFAULT now())"
            )
            await conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_devtwin_threads_status_updated "
                "ON devtwin_threads (status, updated_at)"
            )
            await conn.execute(
                "CREATE TABLE IF NOT EXISTS devtwin_cursors ("
                "key text PRIMARY KEY, value text NOT NULL, updated_at timestamptz NOT NULL DEFAULT now())"
            )
            await conn.execute(
                "CREATE TABLE IF NOT EXISTS devtwin_spend ("
                "id bigserial PRIMARY KEY, devtwin_id text NOT NULL, sender_id text NOT NULL, "
                "usd double precision NOT NULL, at timestamptz NOT NULL DEFAULT now())"
            )
            await conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_devtwin_spend_devtwin_at ON devtwin_spend (devtwin_id, at)"
            )
            await conn.execute(
                "CREATE TABLE IF NOT EXISTS devtwin_intake_queue ("
                "id bigserial PRIMARY KEY, devtwin_id text NOT NULL, event_id text NOT NULL, "
                "payload jsonb NOT NULL, status text NOT NULL DEFAULT 'pending', "
                "created_at timestamptz NOT NULL DEFAULT now(), claimed_at timestamptz)"
            )
            await conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_devtwin_intake_pending "
                "ON devtwin_intake_queue (status, id)"
            )

    async def first_seen(self, devtwin_id: str, event_id: str) -> bool:
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "INSERT INTO devtwin_seen_events (devtwin_id, event_id) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                (devtwin_id, event_id),
            )
            return cur.rowcount == 1

    async def egress_done(self, devtwin_id: str, key: str) -> dict[str, Any] | None:
        async with self.pool.connection() as conn:
            cur = await conn.execute(
                "SELECT receipt FROM devtwin_egress_ledger WHERE devtwin_id=%s AND key=%s",
                (devtwin_id, key),
            )
            row = await cur.fetchone()
            return (row["receipt"] if isinstance(row, dict) else row[0]) if row else None

    async def record_egress(self, devtwin_id: str, key: str, receipt: dict[str, Any]) -> None:
        from psycopg.types.json import Jsonb

        async with self.pool.connection() as conn:
            await conn.execute(
                "INSERT INTO devtwin_egress_ledger (devtwin_id, key, receipt) VALUES (%s, %s, %s) "
                "ON CONFLICT (devtwin_id, key) DO NOTHING",
                (devtwin_id, key, Jsonb(receipt)),
            )

    async def upsert_thread(self, devtwin_id: str, thread_id: str, status: str) -> None:
        async with self.pool.connection() as conn:
            await conn.execute(
                "INSERT INTO devtwin_threads (thread_id, devtwin_id, status, updated_at) "
                "VALUES (%s, %s, %s, now()) "
                "ON CONFLICT (thread_id) DO UPDATE SET status = EXCLUDED.status, updated_at = now()",
                (thread_id, devtwin_id, status),
            )

    async def list_threads(
        self,
        statuses: tuple[str, ...] | list[str] | None = None,
        *,
        devtwin_id: str | None = None,
        updated_before: datetime | None = None,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if statuses is not None:
            clauses.append("status = ANY(%s)")
            params.append(list(statuses))
        if devtwin_id is not None:
            clauses.append("devtwin_id = %s")
            params.append(devtwin_id)
        if updated_before is not None:
            clauses.append("updated_at < %s")
            params.append(updated_before)
        where = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT devtwin_id, thread_id, status, updated_at FROM devtwin_threads{where} ORDER BY updated_at ASC"
        async with self.pool.connection() as conn:
            cur = await conn.execute(sql, tuple(params))
            rows = await cur.fetchall()
        out: list[dict[str, Any]] = []
        for row in rows:
            if isinstance(row, dict):
                out.append(dict(row))
            else:
                out.append({
                    "devtwin_id": row[0],
                    "thread_id": row[1],
                    "status": row[2],
                    "updated_at": row[3],
                })
        return out

    async def delete_thread_record(self, thread_id: str) -> None:
        async with self.pool.connection() as conn:
            await conn.execute("DELETE FROM devtwin_threads WHERE thread_id = %s", (thread_id,))

    async def get_cursor(self, key: str) -> str | None:
        async with self.pool.connection() as conn:
            cur = await conn.execute("SELECT value FROM devtwin_cursors WHERE key = %s", (key,))
            row = await cur.fetchone()
            return (row["value"] if isinstance(row, dict) else row[0]) if row else None

    async def set_cursor(self, key: str, value: str) -> None:
        async with self.pool.connection() as conn:
            await conn.execute(
                "INSERT INTO devtwin_cursors (key, value, updated_at) VALUES (%s, %s, now()) "
                "ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now()",
                (key, value),
            )

    async def record_spend(self, devtwin_id: str, sender_id: str, usd: float) -> None:
        if usd <= 0:
            return
        async with self.pool.connection() as conn:
            await conn.execute(
                "INSERT INTO devtwin_spend (devtwin_id, sender_id, usd) VALUES (%s, %s, %s)",
                (devtwin_id, sender_id, float(usd)),
            )

    async def daily_spend(self, devtwin_id: str, sender_id: str | None = None) -> float:
        day_start = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
        async with self.pool.connection() as conn:
            if sender_id is not None:
                cur = await conn.execute(
                    "SELECT COALESCE(SUM(usd), 0.0) AS total FROM devtwin_spend "
                    "WHERE devtwin_id = %s AND sender_id = %s AND at >= %s",
                    (devtwin_id, sender_id, day_start),
                )
            else:
                cur = await conn.execute(
                    "SELECT COALESCE(SUM(usd), 0.0) AS total FROM devtwin_spend "
                    "WHERE devtwin_id = %s AND at >= %s",
                    (devtwin_id, day_start),
                )
            row = await cur.fetchone()
            val = (row["total"] if isinstance(row, dict) else row[0]) if row else 0.0
            return float(val or 0.0)

    async def enqueue_event(self, devtwin_id: str, event_id: str, payload: dict[str, Any]) -> bool:
        from psycopg.types.json import Jsonb

        async with self.pool.connection() as conn, conn.transaction():
            cur = await conn.execute(
                "INSERT INTO devtwin_seen_events (devtwin_id, event_id) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                (devtwin_id, event_id),
            )
            if cur.rowcount != 1:
                return False
            await conn.execute(
                "INSERT INTO devtwin_intake_queue (devtwin_id, event_id, payload) VALUES (%s, %s, %s)",
                (devtwin_id, event_id, Jsonb(payload)),
            )
            return True

    async def claim_event(self, devtwin_id: str | None = None) -> dict[str, Any] | None:
        async with self.pool.connection() as conn, conn.transaction():
            if devtwin_id is not None:
                cur = await conn.execute(
                    "SELECT id, devtwin_id, event_id, payload FROM devtwin_intake_queue "
                    "WHERE status = 'pending' AND devtwin_id = %s "
                    "ORDER BY id ASC FOR UPDATE SKIP LOCKED LIMIT 1",
                    (devtwin_id,),
                )
            else:
                cur = await conn.execute(
                    "SELECT id, devtwin_id, event_id, payload FROM devtwin_intake_queue "
                    "WHERE status = 'pending' "
                    "ORDER BY id ASC FOR UPDATE SKIP LOCKED LIMIT 1"
                )
            row = await cur.fetchone()
            if not row:
                return None
            rec = (
                dict(row)
                if isinstance(row, dict)
                else {"id": row[0], "devtwin_id": row[1], "event_id": row[2], "payload": row[3]}
            )
            await conn.execute(
                "UPDATE devtwin_intake_queue SET status = 'claimed', claimed_at = now() WHERE id = %s",
                (rec["id"],),
            )
            return rec

    async def ack_event(self, intake_id: int) -> None:
        async with self.pool.connection() as conn:
            await conn.execute("DELETE FROM devtwin_intake_queue WHERE id = %s", (intake_id,))

    async def ack_event_by_key(self, devtwin_id: str, event_id: str) -> None:
        async with self.pool.connection() as conn:
            await conn.execute(
                "DELETE FROM devtwin_intake_queue WHERE devtwin_id = %s AND event_id = %s",
                (devtwin_id, event_id),
            )

    async def prune(self, days: int = 30) -> None:
        async with self.pool.connection() as conn:
            await conn.execute(
                "DELETE FROM devtwin_seen_events WHERE seen_at < now() - make_interval(days => %s)",
                (days,),
            )
            await conn.execute(
                "DELETE FROM devtwin_spend WHERE at < now() - make_interval(days => %s)",
                (days,),
            )
