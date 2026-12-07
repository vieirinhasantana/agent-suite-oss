"""Deterministic x402 pre-payment domain policy rules."""

from __future__ import annotations

from core_x402.domain.exceptions import X402PolicyDeniedError
from core_x402.domain.models import PaymentRequirement


class MaxAmountPolicyHook:
    """Deterministic pre-payment guard capping micro-units, asset, and network."""

    def __init__(
        self,
        *,
        max_amount_micros: int,
        allowed_assets: set[str] | None = None,
        allowed_networks: set[str] | None = None,
    ) -> None:
        self.max_amount_micros = max_amount_micros
        self.allowed_assets = {a.upper() for a in allowed_assets} if allowed_assets else None
        self.allowed_networks = allowed_networks

    async def authorize(self, requirement: PaymentRequirement, url: str) -> None:
        """Raise X402PolicyDeniedError if the challenge exceeds configured limits."""
        if requirement.amount_micros > self.max_amount_micros:
            raise X402PolicyDeniedError(
                f"Price {requirement.amount_micros} micros exceeds limit "
                f"{self.max_amount_micros} micros for {url}"
            )
        if (
            self.allowed_assets is not None
            and requirement.asset.upper() not in self.allowed_assets
        ):
            raise X402PolicyDeniedError(f"Asset {requirement.asset!r} is not allowed")
        if (
            self.allowed_networks is not None
            and requirement.network not in self.allowed_networks
        ):
            raise X402PolicyDeniedError(f"Network {requirement.network!r} is not allowed")
