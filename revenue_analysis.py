"""Compare daily store performance and rank the revenue change for each product."""

from collections import defaultdict
from dataclasses import dataclass

import httpx

from store_api.models import DailyMetric, Product
from store_client import BASE_URL, StoreClient

DAYS = [f"2026-11-{day:02d}" for day in range(1, 31)]

SPLIT = "2026-11-20"


@dataclass
class DailyAverages:
    revenue: float
    views: float
    orders: float
    by_sku: dict[str, float]


def summarize(rows: list[DailyMetric]) -> DailyAverages:

    days = len({row.date for row in rows})

    if not days:
        raise ValueError("No data for this period")

    totals = defaultdict(float)

    for row in rows:
        totals[row.product_id] += row.revenue

    return DailyAverages(
        revenue=sum(totals.values()) / days,
        views=sum(row.page_views for row in rows) / days,
        orders=sum(row.orders for row in rows) / days,
        by_sku={sku: total / days for sku, total in totals.items()},
    )


def analyze(
    products: list[Product],
    rows: list[DailyMetric],
) -> tuple[DailyAverages, DailyAverages, dict[str, float]]:

    expected = {(p.id, day) for p in products for day in DAYS}

    actual = {(row.product_id, row.date) for row in rows}

    if actual != expected or len(rows) != len(expected):
        raise ValueError("Expected one row per product per day in November 2026")

    before = summarize([row for row in rows if row.date < SPLIT])

    after = summarize([row for row in rows if row.date > SPLIT])

    changes = {sku: after.by_sku[sku] - old for sku, old in before.by_sku.items()}

    return before, after, changes


def main() -> None:

    with httpx.Client(
        base_url=BASE_URL,
        timeout=5,
        trust_env=False,
    ) as client:
        store = StoreClient(client)

        before, after, changes = analyze(
            store.products(),
            store.metrics(),
        )

    print(f"Products analyzed: {len(changes)}")

    print(f"Revenue/day: ${before.revenue:,.2f} -> ${after.revenue:,.2f}")

    print(f"Views/day: {before.views:,.2f} -> {after.views:,.2f}")

    print(f"Orders/day: {before.orders:,.2f} -> {after.orders:,.2f}")

    if before.revenue:
        print(f"Revenue change: {after.revenue / before.revenue - 1:+.2%}")

    if before.views:
        print(f"Traffic change: {after.views / before.views - 1:+.2%}")

    print("\nDaily revenue changes (USD)")

    for sku, delta in sorted(
        changes.items(),
        key=lambda item: item[1],
    ):
        if delta < 0:
            print(f"{sku}: {delta:+,.2f}")

    gains = sum(delta for delta in changes.values() if delta > 0)

    print(f"Combined gains: {gains:+,.2f}")

    print(f"Net change: {sum(changes.values()):+,.2f}")


if __name__ == "__main__":
    main()
