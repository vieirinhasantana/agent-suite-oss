"""Deterministic x402 pre-payment domain policy rules."""

from __future__ import annotations

from collections.abc import Collection, Sequence
from urllib.parse import urlparse

from core_x402.domain.exceptions import X402PolicyDeniedError
from core_x402.domain.models import PaymentRequirement
from core_x402.domain.ports import PaymentPolicyHook


def _domain_matches(host: str, allowed_domains: set[str]) -> bool:
    norm_host = host.strip().lower()
    if not norm_host:
        return False
    for pattern in allowed_domains:
        if pattern.startswith("*."):
            suffix = pattern[2:]
            if norm_host == suffix or norm_host.endswith(f".{suffix}"):
                return True
        elif norm_host == pattern:
            return True
    return False


class AllowedDomainsPolicyHook:
    """Deterministic pre-signing guard enforcing target URL host against allowed_domains."""

    def __init__(self, allowed_domains: Collection[str]) -> None:
        self.allowed_domains = {d.strip().lower() for d in allowed_domains if d.strip()}

    async def authorize(self, requirement: PaymentRequirement, url: str) -> None:
        """Raise X402PolicyDeniedError before signing if target host is outside allowed_domains."""
        host = (urlparse(url).hostname or "").strip().lower()
        if not _domain_matches(host, self.allowed_domains):
            raise X402PolicyDeniedError(
                f"Domain {host!r} is not in allowed_domains "
                f"[amount_micros={requirement.amount_micros}, asset={requirement.asset}, "
                f"pay_to={requirement.pay_to}]"
            )


class MaxAmountPolicyHook:
    """Deterministic pre-payment guard capping micro-units, asset, network, and optional domains."""

    def __init__(
        self,
        *,
        max_amount_micros: int,
        allowed_assets: Collection[str] | None = None,
        allowed_networks: Collection[str] | None = None,
        allowed_domains: Collection[str] | None = None,
    ) -> None:
        self.max_amount_micros = max_amount_micros
        self.allowed_assets = {a.upper() for a in allowed_assets} if allowed_assets else None
        self.allowed_networks = set(allowed_networks) if allowed_networks else None
        self.allowed_domains = (
            {d.strip().lower() for d in allowed_domains if d.strip()}
            if allowed_domains is not None
            else None
        )

    async def authorize(self, requirement: PaymentRequirement, url: str) -> None:
        """Raise X402PolicyDeniedError before signing if challenge violates configured limits."""
        ctx = (
            f"[amount_micros={requirement.amount_micros}, asset={requirement.asset}, "
            f"pay_to={requirement.pay_to}]"
        )
        if self.allowed_domains is not None:
            host = (urlparse(url).hostname or "").strip().lower()
            if not _domain_matches(host, self.allowed_domains):
                raise X402PolicyDeniedError(
                    f"Domain {host!r} is not in allowed_domains {ctx} for {url}"
                )
        if requirement.amount_micros > self.max_amount_micros:
            raise X402PolicyDeniedError(
                f"Price {requirement.amount_micros} micros exceeds limit "
                f"{self.max_amount_micros} micros {ctx} for {url}"
            )
        if (
            self.allowed_assets is not None
            and requirement.asset.upper() not in self.allowed_assets
        ):
            raise X402PolicyDeniedError(f"Asset {requirement.asset!r} is not allowed {ctx}")
        if (
            self.allowed_networks is not None
            and requirement.network not in self.allowed_networks
        ):
            raise X402PolicyDeniedError(f"Network {requirement.network!r} is not allowed {ctx}")


class CompositePolicyHook:
    """Evaluates multiple PaymentPolicyHook instances sequentially before signing."""

    def __init__(self, hooks: Sequence[PaymentPolicyHook]) -> None:
        self._hooks = tuple(hooks)

    async def authorize(self, requirement: PaymentRequirement, url: str) -> None:
        """Authorize requirement across all configured hooks."""
        for hook in self._hooks:
            await hook.authorize(requirement, url)
