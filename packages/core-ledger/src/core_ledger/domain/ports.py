"""Repository ports (sync and native async interfaces) for local or cloud sub-ledgers."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Protocol, runtime_checkable

from core_ledger.domain.models import DailySpendSummary, Receipt, Reservation, Transaction


@runtime_checkable
class LedgerRepository(Protocol):
    """Port defining atomic budget reservation, settlement, and audit operations."""

    def reserve(
        self,
        *,
        agent_id: str,
        amount_micros: int,
        currency: str,
        idempotency_key: str,
        daily_hard_cap_micros: int | None = None,
        task_id: str | None = None,
        merchant: str | None = None,
        mandate_hash: str | None = None,
        expires_at: datetime | None = None,
        now: datetime | None = None,
        protocol: str = "reservation",
        payload_hash: str | None = None,
    ) -> Reservation: ...

    def settle(
        self,
        reservation_id: str,
        *,
        protocol: str,
        merchant: str | None = None,
        mandate_id: str | None = None,
        mandate_hash: str | None = None,
        receipt_url: str | None = None,
        actual_amount_micros: int | None = None,
        metadata: dict[str, Any] | None = None,
        now: datetime | None = None,
        idempotency_key: str | None = None,
        payload_hash: str | None = None,
    ) -> tuple[Reservation, Transaction, Receipt]: ...

    def release(self, reservation_id: str, *, now: datetime | None = None) -> Reservation: ...

    def expire_stale_reservations(self, *, now: datetime | None = None) -> int: ...

    def record_transaction(
        self,
        *,
        agent_id: str,
        protocol: str,
        merchant: str,
        amount_micros: int,
        currency: str,
        idempotency_key: str,
        daily_hard_cap_micros: int | None = None,
        mandate_id: str | None = None,
        mandate_hash: str | None = None,
        task_id: str | None = None,
        receipt_url: str | None = None,
        metadata: dict[str, Any] | None = None,
        now: datetime | None = None,
        payload_hash: str | None = None,
    ) -> tuple[Transaction, Receipt]: ...

    def get_daily_spend(
        self,
        agent_id: str,
        currency: str,
        *,
        day_utc: str | None = None,
        now: datetime | None = None,
    ) -> DailySpendSummary: ...

    def list_transactions(
        self, agent_id: str | None = None, *, limit: int = 100
    ) -> list[Transaction]: ...

    def export_transactions_csv(self, agent_id: str | None = None) -> str: ...

    def close(self) -> None: ...


@runtime_checkable
class AsyncLedgerRepository(Protocol):
    """Native async port defining atomic budget reservation, settlement, and audit ops."""

    async def reserve(
        self,
        *,
        agent_id: str,
        amount_micros: int,
        currency: str,
        idempotency_key: str,
        daily_hard_cap_micros: int | None = None,
        task_id: str | None = None,
        merchant: str | None = None,
        mandate_hash: str | None = None,
        expires_at: datetime | None = None,
        now: datetime | None = None,
        protocol: str = "reservation",
        payload_hash: str | None = None,
    ) -> Reservation: ...

    async def settle(
        self,
        reservation_id: str,
        *,
        protocol: str,
        merchant: str | None = None,
        mandate_id: str | None = None,
        mandate_hash: str | None = None,
        receipt_url: str | None = None,
        actual_amount_micros: int | None = None,
        metadata: dict[str, Any] | None = None,
        now: datetime | None = None,
        idempotency_key: str | None = None,
        payload_hash: str | None = None,
    ) -> tuple[Reservation, Transaction, Receipt]: ...

    async def release(
        self, reservation_id: str, *, now: datetime | None = None
    ) -> Reservation: ...

    async def expire_stale_reservations(self, *, now: datetime | None = None) -> int: ...

    async def record_transaction(
        self,
        *,
        agent_id: str,
        protocol: str,
        merchant: str,
        amount_micros: int,
        currency: str,
        idempotency_key: str,
        daily_hard_cap_micros: int | None = None,
        mandate_id: str | None = None,
        mandate_hash: str | None = None,
        task_id: str | None = None,
        receipt_url: str | None = None,
        metadata: dict[str, Any] | None = None,
        now: datetime | None = None,
        payload_hash: str | None = None,
    ) -> tuple[Transaction, Receipt]: ...

    async def get_daily_spend(
        self,
        agent_id: str,
        currency: str,
        *,
        day_utc: str | None = None,
        now: datetime | None = None,
    ) -> DailySpendSummary: ...

    async def list_transactions(
        self, agent_id: str | None = None, *, limit: int = 100
    ) -> list[Transaction]: ...

    async def export_transactions_csv(self, agent_id: str | None = None) -> str: ...

    async def aclose(self) -> None: ...
