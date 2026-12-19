from datetime import date

import pytest

from ledger.money import AmountError, format_cents, parse_user_amount, str_to_cents
from ledger.timeutil import local_date_of, month_range, parse_mcp_datetime, shift_month, ts_from_local


def test_str_to_cents_uses_decimal():
    assert str_to_cents("120") == 12000
    assert str_to_cents("35.0000") == 3500
    assert str_to_cents("0.1") + str_to_cents("0.2") == 30
    assert str_to_cents("-5.505") == -551  # half-up away from zero


@pytest.mark.parametrize("bad", ["", "abc", "0", "-3", "1.234", "nan", "inf"])
def test_parse_user_amount_rejects(bad):
    with pytest.raises(AmountError):
        parse_user_amount(bad)


def test_parse_user_amount_accepts():
    assert parse_user_amount("1,200") == 120000
    assert parse_user_amount("$99.5") == 9950


def test_format_cents():
    assert format_cents(123456) == "$1,234.56"
    assert format_cents(100000) == "$1,000"
    assert format_cents(-500) == "-$5"


def test_month_boundary_is_taipei_not_host():
    # 2026-12-01 00:30 Taipei == 2026-11-30 16:30 UTC: must land in December.
    ts = parse_mcp_datetime("2026-12-01 00:30:00 +0800")
    assert local_date_of(ts) == "2026-12-01"
    assert ts_from_local(date(2026, 12, 1), 0, 30) == ts
    start, end = month_range(2026, 12)
    assert start <= local_date_of(ts) < end


def test_shift_month():
    assert shift_month(2026, 1, -1) == (2025, 12)
    assert shift_month(2026, 12, 1) == (2027, 1)
    assert month_range(2026, 12) == ("2026-12-01", "2027-01-01")
