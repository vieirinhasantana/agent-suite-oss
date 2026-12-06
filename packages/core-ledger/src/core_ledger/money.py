"""Decimal-safe micro-unit (1e-6) money conversion utilities."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation

MICROS_PER_UNIT = 1_000_000
_QUANT = Decimal("0.000001")


def to_micros(amount: Decimal | int | str, *, allow_negative: bool = False) -> int:
    """Convert a Decimal, int, or decimal string to integer micro-units (1e-6).

    Rejects floats and booleans explicitly to prevent binary floating-point drift.
    """
    if isinstance(amount, bool):
        raise TypeError("Boolean cannot be converted to micro-units")
    if isinstance(amount, float):
        raise TypeError("Float amounts are forbidden; pass Decimal, int, or str")

    try:
        dec = amount if isinstance(amount, Decimal) else Decimal(str(amount))
    except InvalidOperation as exc:
        raise ValueError(f"Invalid monetary amount: {amount!r}") from exc

    if not dec.is_finite():
        raise ValueError(f"Non-finite monetary amount: {amount!r}")
    if not allow_negative and dec < 0:
        raise ValueError(f"Negative monetary amount is not allowed: {amount!r}")

    scaled = dec * MICROS_PER_UNIT
    if scaled != scaled.to_integral_value():
        raise ValueError(f"Amount exceeds 6 decimal places of precision: {amount!r}")
    return int(scaled)


def from_micros(micros: int) -> Decimal:
    """Convert integer micro-units (1e-6) back into an exact Decimal."""
    if isinstance(micros, bool) or not isinstance(micros, int):
        raise TypeError("micros must be an int")
    return (Decimal(micros) / Decimal(MICROS_PER_UNIT)).quantize(_QUANT)


def format_micros(micros: int, currency: str = "USD", decimals: int = 2) -> str:
    """Format micro-units for human-readable display."""
    value = from_micros(micros)
    return f"{currency.upper()} {value:.{decimals}f}"
