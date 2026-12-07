"""RFC 4180 CSV exporter for ledger audit transactions."""

from __future__ import annotations

import csv
import io
from collections.abc import Sequence

from core_ledger.domain.models import Transaction

_CSV_COLUMNS = [
    "id",
    "agent_id",
    "reservation_id",
    "mandate_id",
    "mandate_hash",
    "task_id",
    "protocol",
    "merchant",
    "amount_micros",
    "currency",
    "idempotency_key",
    "receipt_url",
    "receipt_hash",
    "created_at",
]


def export_transactions_to_csv(transactions: Sequence[Transaction]) -> str:
    """Render transactions as RFC 4180 CSV text."""
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(_CSV_COLUMNS)
    for tx in transactions:
        writer.writerow(
            [
                tx.id,
                tx.agent_id,
                tx.reservation_id or "",
                tx.mandate_id or "",
                tx.mandate_hash or "",
                tx.task_id or "",
                tx.protocol,
                tx.merchant,
                tx.amount_micros,
                tx.currency,
                tx.idempotency_key,
                tx.receipt_url or "",
                tx.receipt_hash,
                tx.created_at.isoformat(),
            ]
        )
    return buf.getvalue()
