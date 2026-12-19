"""Fill a local dev database with fake invoices (no network, no secrets).

    DATABASE_URL=sqlite:///data/dev.db .venv/bin/python scripts/dev_seed.py
"""

from __future__ import annotations

import asyncio
import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from ledger.config import get_settings
from ledger.migrate import upgrade
from ledger.sync import run_sync
from tests.fakes import FakeSource, factory_for, make_invoice, twin

STORES = [("全家便利商店", "restaurant", "11111111"), ("7-ELEVEN", "restaurant", "22222222"),
          ("台北捷運", "transport", "33333333"), ("全聯福利中心", "grocery", "44444444"),
          ("IKEA", "home", "55555555"), ("威秀影城", "entertainment", "66666666"),
          ("巷口麵店", "unknown", "77777777"), ("寶雅", "unknown", "88888888")]
PERIODS = {"11512": (11, 12), "11510": (9, 10), "11508": (7, 8)}


def main() -> None:
    url = get_settings().database_url
    if "dev" not in url:
        sys.exit("拒絕執行：DATABASE_URL 必須是開發用資料庫（路徑含 dev）")
    upgrade(url)
    rng = random.Random(7)
    data = {}
    n = 0
    for period, months in PERIODS.items():
        rows = []
        for month in months:
            last_day = 19 if month == 12 else 28
            for _ in range(rng.randint(25, 40)):
                name, cat, tax = rng.choice(STORES)
                n += 1
                price = str(rng.choice([35, 45, 59, 85, 120, 180, 260, 420, 980, 1490]))
                day = rng.randint(1, last_day)
                inv = make_invoice(f"ZZ{n:08d}", dt=f"2026-{month:02d}-{day:02d} {rng.randint(8, 22):02d}:15:00 +0800",
                                   price=price, tax_id=tax, name=name, category=cat)
                inv["term"] = period
                rows.append(inv)
                if rng.random() < 0.2:
                    rows.append(twin(inv))
        data[period] = rows
    src = FakeSource(data, current="11512", page_size=150)
    result = asyncio.run(run_sync(list(PERIODS), source_factory=factory_for(src), db_url=url))
    for p in result.periods:
        print(p.period, p.status, "inserted", p.inserted, "dups", p.duplicates)


if __name__ == "__main__":
    main()
