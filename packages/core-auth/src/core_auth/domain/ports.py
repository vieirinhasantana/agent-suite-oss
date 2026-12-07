"""Domain ports for persistent revocation and JWT replay (jti) storage."""

from __future__ import annotations

from datetime import datetime
from typing import Protocol, runtime_checkable


@runtime_checkable
class RevocationStore(Protocol):
    """Port storing revoked attestation, mandate, or token identifiers."""

    def revoke(
        self,
        item_id: str,
        *,
        reason: str | None = None,
        expires_at: datetime | None = None,
    ) -> None: ...

    def is_revoked(self, item_id: str) -> bool: ...

    def list_revoked(self) -> list[str]: ...

    def close(self) -> None: ...


@runtime_checkable
class JtiReplayStore(Protocol):
    """Port enforcing single-use consumption of JWT IDs (jti)."""

    def consume_jti(
        self,
        jti: str,
        *,
        expires_at: datetime | None = None,
    ) -> bool: ...

    def close(self) -> None: ...
