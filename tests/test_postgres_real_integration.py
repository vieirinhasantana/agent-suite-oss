"""Live PostgreSQL integration tests gated by AGENT_SUITE_TEST_POSTGRES_URL."""

from __future__ import annotations

import importlib.util
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import pytest
from core_a2a import AsyncPostgresTaskStore, PostgresTaskStore, TaskRecord, TaskState, uuid7
from core_auth import PostgresRevocationStore
from core_ledger import (
    AsyncPostgresLedger,
    PostgresConnectionPool,
    PostgresLedger,
    to_micros,
)
from core_x402 import PostgresX402ReplayStore

PG_URL = os.environ.get("AGENT_SUITE_TEST_POSTGRES_URL", "")
pytestmark = pytest.mark.skipif(
    not PG_URL,
    reason="Set AGENT_SUITE_TEST_POSTGRES_URL to run live PostgreSQL integration tests",
)


def test_live_postgres_ledger_advisory_locks_and_concurrency() -> None:
    pool = PostgresConnectionPool(PG_URL, min_size=2, max_size=6)
    ledger = PostgresLedger(pool=pool)
    cap = to_micros("10.00")
    now = datetime.now(UTC)
    agent = f"live-pg-{uuid7()}"

    def attempt(idx: int) -> bool:
        try:
            res = ledger.reserve(
                agent_id=agent,
                amount_micros=to_micros("4.00"),
                currency="USD",
                idempotency_key=f"{agent}-{idx}",
                daily_hard_cap_micros=cap,
                expires_at=now + timedelta(minutes=5),
                now=now,
            )
            return res.amount_micros == to_micros("4.00")
        except Exception:
            return False

    with ThreadPoolExecutor(max_workers=5) as ex:
        results = list(ex.map(attempt, range(5)))

    # At most two 4.00 USD reservations fit inside a 10.00 USD daily cap
    assert results.count(True) == 2
    assert ledger.get_daily_spend(agent, "USD", now=now).pending_micros == to_micros("8.00")
    ledger.close()
    pool.close()


def test_live_postgres_stores_tasks_revocations_and_x402() -> None:
    now = datetime.now(UTC)

    task_store = PostgresTaskStore(PG_URL)
    tid = uuid7()
    rec = TaskRecord(
        task_id=tid,
        context_id=uuid7(),
        caller_agent_id="pg-caller",
        skill_id="demo",
        state=TaskState.SUBMITTED,
        created_at=now,
        updated_at=now,
    )
    task_store.create(rec)
    assert task_store.get(tid).task_id == tid
    task_store.close()

    rev_store = PostgresRevocationStore(PG_URL)
    rev_id = f"rev-{uuid7()}"
    rev_store.revoke(rev_id, reason="live-pg-test")
    assert rev_store.is_revoked(rev_id) is True
    rev_store.close()

    x402_store = PostgresX402ReplayStore(PG_URL)
    nonce = f"nonce-{uuid7()}"
    x402_store.issue_challenge(
        nonce,
        resource="/a2a/tasks",
        amount_micros=1000,
        expires_at=now + timedelta(minutes=5),
    )
    assert x402_store.consume_payment(
        tx_hash=f"0x{uuid7()}", nonce=nonce, require_issued_nonce=True
    )
    assert not x402_store.consume_payment(
        tx_hash=f"0x{uuid7()}", nonce=nonce, require_issued_nonce=True
    )
    x402_store.close()


@pytest.mark.skipif(
    importlib.util.find_spec("psycopg") is None,
    reason="Install agent-suite-oss[async-postgres] to test native async psycopg driver",
)
async def test_live_async_postgres_ledger_and_task_store() -> None:
    now = datetime.now(UTC)
    async with AsyncPostgresLedger(PG_URL) as ledger:
        res = await ledger.reserve(
            agent_id=f"live-apg-{uuid7()}",
            amount_micros=to_micros("2.50"),
            currency="USD",
            idempotency_key=f"apg-{uuid7()}",
            daily_hard_cap_micros=to_micros("5.00"),
            now=now,
        )
        _, tx, _ = await ledger.settle(res.id, protocol="x402", now=now)
        assert tx.amount_micros == to_micros("2.50")

    async with AsyncPostgresTaskStore(PG_URL) as task_store:
        tid = uuid7()
        rec = TaskRecord(
            task_id=tid,
            context_id=uuid7(),
            caller_agent_id="apg-caller",
            skill_id="demo",
            state=TaskState.SUBMITTED,
            created_at=now,
            updated_at=now,
        )
        await task_store.create(rec)
        assert (await task_store.get(tid)).task_id == tid


def test_live_postgres_concurrent_multiworker_ddl_startup() -> None:
    def boot_stores(_idx: int) -> bool:
        rev = PostgresRevocationStore(PG_URL)
        tasks = PostgresTaskStore(PG_URL)
        ledger = PostgresLedger(PG_URL)
        x402 = PostgresX402ReplayStore(PG_URL)
        rev.close()
        tasks.close()
        ledger.close()
        x402.close()
        return True

    with ThreadPoolExecutor(max_workers=6) as ex:
        results = list(ex.map(boot_stores, range(6)))
    assert results == [True] * 6
