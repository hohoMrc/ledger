"""Money is integer cents everywhere; Decimal only at the edges, never float."""

from __future__ import annotations

from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

MAX_CENTS = 100_000_000_00  # NT$100,000,000: anything larger is a typo


class AmountError(ValueError):
    pass


def decimal_to_cents(value: Decimal) -> int:
    return int((value * 100).quantize(Decimal(1), rounding=ROUND_HALF_UP))


def str_to_cents(value: str) -> int:
    """Parse an amount string from MCP ('120', '35.0000', '-5.5') into cents."""
    try:
        return decimal_to_cents(Decimal(value.strip()))
    except (InvalidOperation, AttributeError) as exc:
        raise AmountError(f"not an amount: {value!r}") from exc


def parse_user_amount(text: str) -> int:
    """Parse what a person typed in a form: positive, at most 2 decimals, commas allowed."""
    cleaned = (text or "").replace(",", "").replace("$", "").strip()
    try:
        value = Decimal(cleaned)
    except InvalidOperation as exc:
        raise AmountError("金額要是數字") from exc
    if not value.is_finite():
        raise AmountError("金額要是數字")
    if value <= 0:
        raise AmountError("金額要大於 0")
    if value != value.quantize(Decimal("0.01")):
        raise AmountError("金額最多兩位小數")
    cents = decimal_to_cents(value)
    if cents > MAX_CENTS:
        raise AmountError("金額太大，請確認")
    return cents


def format_cents(cents: int, sign: bool = False) -> str:
    negative = cents < 0
    whole, frac = divmod(abs(cents), 100)
    text = f"${whole:,}" + (f".{frac:02d}" if frac else "")
    if negative:
        return "-" + text
    return ("+" + text) if sign and cents > 0 else text


def cents_to_input(cents: int) -> str:
    whole, frac = divmod(abs(cents), 100)
    return ("-" if cents < 0 else "") + f"{whole}" + (f".{frac:02d}" if frac else "")
