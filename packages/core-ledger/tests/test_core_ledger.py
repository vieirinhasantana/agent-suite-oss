"""Unit tests for agent-suite-core-ledger."""

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from core_ledger import (
    IdempotencyConflictError,
    InsufficientBudgetError,
    InvalidReservationStateError,
    ReservationStatus,
    SQLiteLedger,
    format_micros,
    from_micros,
    to_micros,
)


def test_money_micros_precision_and_float_rejection() -> None:
    assert to_micros("0.05") == 50_000
    assert to_micros(Decimal("12.345678")) == 12_345_678
    assert to_micros(50) == 50_000_000
    assert from_micros(50_000) == Decimal("0.050000")
    assert format_micros(50_000_000, "BRL") == "BRL 50.00"

    with pytest.raises(TypeError):
        to_micros(0.05)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        to_micros(True)
    with pytest.raises(ValueError):
        to_micros("1.1234567")
    with pytest.raises(ValueError):
        to_micros("-1.00")


def test_idempotency_replay_and_conflict() -> None:
    with SQLiteLedger(":memory:") as ledger:
        r1 = ledger.reserve(
            agent_id="agent-1",
            amount_micros=to_micros("10.00"),
            currency="USD",
            idempotency_key="idem-1",
            daily_hard_cap_micros=to_micros("50.00"),
            merchant="api.vendor.example",
        )
        r2 = ledger.reserve(
            agent_id="agent-1",
            amount_micros=to_micros("10.00"),
            currency="USD",
            idempotency_key="idem-1",
            daily_hard_cap_micros=to_micros("50.00"),
            merchant="api.vendor.example",
        )
        assert r1.id == r2.id

        with pytest.raises(IdempotencyConflictError):
            ledger.reserve(
                agent_id="agent-1",
                amount_micros=to_micros("20.00"),
                currency="USD",
                idempotency_key="idem-1",
                daily_hard_cap_micros=to_micros("50.00"),
                merchant="api.vendor.example",
            )


def test_payload_hash_and_agent_scoped_idempotency() -> None:
    with SQLiteLedger(":memory:") as ledger:
        r1 = ledger.reserve(
            agent_id="agent-a",
            amount_micros=to_micros("10.00"),
            currency="USD",
            idempotency_key="shared-key",
            merchant="payee-a",
        )
        r2 = ledger.reserve(
            agent_id="agent-b",
            amount_micros=to_micros("20.00"),
            currency="USD",
            idempotency_key="shared-key",
            merchant="payee-b",
        )
        assert r1.id != r2.id
        assert r1.payload_hash
        assert r2.payload_hash
        assert r1.payload_hash != r2.payload_hash

        with pytest.raises(IdempotencyConflictError):
            ledger.reserve(
                agent_id="agent-a",
                amount_micros=to_micros("11.00"),
                currency="USD",
                idempotency_key="shared-key",
                merchant="payee-a",
            )

        _, tx1, _ = ledger.settle(
            r1.id, protocol="x402", actual_amount_micros=r1.amount_micros
        )
        assert tx1.payload_hash
        assert tx1.payload_hash != r1.payload_hash

        tx2, _ = ledger.record_transaction(
            agent_id="agent-c",
            protocol="acp",
            merchant="payee-c",
            amount_micros=to_micros("5.00"),
            currency="USD",
            idempotency_key="shared-key",
        )
        assert tx2.payload_hash


def test_ten_parallel_same_key_replay_and_changed_payload_conflict(
    tmp_path: Path,
) -> None:
    db_file = tmp_path / "idempotent.sqlite"
    with SQLiteLedger(db_file) as ledger:
        def reserve_same(_: int) -> str:
            return ledger.reserve(
                agent_id="idem-agent",
                amount_micros=to_micros("10.00"),
                currency="USD",
                idempotency_key="same-key",
                merchant="payee-a",
            ).id

        with ThreadPoolExecutor(max_workers=10) as pool:
            ids = list(pool.map(reserve_same, range(10)))

        assert len(set(ids)) == 1
        summary = ledger.get_daily_spend("idem-agent", "USD")
        assert summary.pending_micros == to_micros("10.00")

        with pytest.raises(IdempotencyConflictError):
            ledger.reserve(
                agent_id="idem-agent",
                amount_micros=to_micros("11.00"),
                currency="USD",
                idempotency_key="same-key",
                merchant="payee-a",
            )
        with pytest.raises(IdempotencyConflictError):
            ledger.reserve(
                agent_id="idem-agent",
                amount_micros=to_micros("10.00"),
                currency="USD",
                idempotency_key="same-key",
                merchant="payee-b",
            )


def test_concurrent_reservations_respect_daily_hard_cap(tmp_path: Path) -> None:
    db_file = tmp_path / "ledger.sqlite"
    with SQLiteLedger(db_file) as ledger:
        cap = to_micros("100.00")
        per_req = to_micros("30.00")

        def attempt(idx: int) -> bool:
            try:
                ledger.reserve(
                    agent_id="agent-race",
                    amount_micros=per_req,
                    currency="BRL",
                    idempotency_key=f"race-{idx}",
                    daily_hard_cap_micros=cap,
                )
                return True
            except InsufficientBudgetError:
                return False

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(attempt, range(10)))

        assert sum(results) == 3
        summary = ledger.get_daily_spend("agent-race", "BRL")
        assert summary.pending_micros == to_micros("90.00")


def test_settle_release_expiry_and_csv_export() -> None:
    base_time = datetime(2026, 12, 5, 12, 0, tzinfo=UTC)
    with SQLiteLedger(":memory:") as ledger:
        cap = to_micros("100.00")
        res1 = ledger.reserve(
            agent_id="agent-1",
            amount_micros=to_micros("40.00"),
            currency="USD",
            idempotency_key="k1",
            daily_hard_cap_micros=cap,
            merchant="api.vendor.example",
            now=base_time,
        )
        res2 = ledger.reserve(
            agent_id="agent-1",
            amount_micros=to_micros("30.00"),
            currency="USD",
            idempotency_key="k2",
            daily_hard_cap_micros=cap,
            expires_at=base_time + timedelta(minutes=5),
            now=base_time,
        )
        res3 = ledger.reserve(
            agent_id="agent-1",
            amount_micros=to_micros("20.00"),
            currency="USD",
            idempotency_key="k3",
            daily_hard_cap_micros=cap,
            now=base_time,
        )

        # Release res3 -> frees 20 USD
        released = ledger.release(res3.id, now=base_time + timedelta(minutes=1))
        assert released.status == ReservationStatus.RELEASED

        # Settle res1 at lower actual amount -> 25 USD
        settled_res, tx, receipt = ledger.settle(
            res1.id,
            protocol="x402",
            actual_amount_micros=to_micros("25.00"),
            now=base_time + timedelta(minutes=2),
        )
        assert settled_res.status == ReservationStatus.SETTLED
        assert tx.amount_micros == to_micros("25.00")
        assert receipt.receipt_hash == tx.receipt_hash

        # Re-settling is idempotent
        _, tx_again, _ = ledger.settle(
            res1.id, protocol="x402", now=base_time + timedelta(minutes=2)
        )
        assert tx_again.id == tx.id

        # Advance past res2 expiry -> res2 expires and frees its 30 USD
        later = base_time + timedelta(minutes=10)
        summary = ledger.get_daily_spend("agent-1", "USD", now=later)
        assert summary.settled_micros == to_micros("25.00")
        assert summary.pending_micros == 0

        with pytest.raises(InvalidReservationStateError):
            ledger.settle(res2.id, protocol="x402", now=later)

        csv_out = ledger.export_transactions_csv("agent-1")
        assert tx.id in csv_out
        assert "api.vendor.example" in csv_out


async def test_keyed_locks_and_custom_settle_payload_hash() -> None:
    import asyncio

    from core_ledger import (
        KeyedAsyncLock,
        KeyedThreadLock,
        compute_ledger_payload_hash,
    )

    h1 = compute_ledger_payload_hash(
        agent_id="agent-1",
        amount_micros=500_000,
        currency="usdc",
        payee="0xabc",
        protocol="x402",
    )
    h2 = compute_ledger_payload_hash(
        agent_id="agent-1",
        amount_micros=500_000,
        currency="USDC",
        payee="0xabc",
        protocol="X402",
    )
    assert h1 == h2

    async_lock = KeyedAsyncLock()
    thread_lock = KeyedThreadLock()
    trace: list[str] = []

    async def worker(tag: str) -> None:
        async with async_lock.hold("agent-1:idem-1"):
            trace.append(f"start-{tag}")
            await asyncio.sleep(0.01)
            trace.append(f"end-{tag}")

    await asyncio.gather(worker("a"), worker("b"))
    assert trace in (
        ["start-a", "end-a", "start-b", "end-b"],
        ["start-b", "end-b", "start-a", "end-a"],
    )

    with thread_lock.hold("agent-1:idem-1"), SQLiteLedger(":memory:") as ledger:
        res = ledger.reserve(
            agent_id="agent-1",
            amount_micros=500_000,
            currency="USDC",
            idempotency_key="res-k1",
            merchant="0xabc",
            protocol="x402",
            payload_hash=h1,
        )
        assert res.payload_hash == h1
        _, tx, _ = ledger.settle(
            res.id,
            protocol="x402",
            merchant="0xabc",
            idempotency_key="tx-k1",
            payload_hash=h1,
        )
        assert tx.payload_hash == h1
        with pytest.raises(IdempotencyConflictError):
            ledger.settle(
                res.id,
                protocol="x402",
                merchant="0xdifferent",
                idempotency_key="tx-k1",
            )
