"""Link sales declines to recorded changes and check stock for every product."""

from dataclasses import dataclass
from itertools import takewhile

import httpx

from revenue_analysis import analyze, summarize
from store_api.models import ChangeEvent, DailyMetric, Product, RestockOrder
from store_client import BASE_URL, StoreClient

WARN_DAYS = 4


@dataclass
class Finding:
    product: Product
    issue: str
    evidence: str
    event: ChangeEvent | None = None


def check_event(
    p: Product,
    rows: list[DailyMetric],
    event: ChangeEvent,
) -> Finding | None:

    day = event.timestamp[:10]

    left = [r for r in rows if r.date < day]
    right = [r for r in rows if r.date > day]

    if not left or not right:
        return None

    a, b = summarize(left), summarize(right)

    if b.orders >= a.orders:
        return None

    detail = (
        f"{event.id} on {day} by {event.actor}\n"
        f"{event.field}: {event.old_value} -> {event.new_value}\n"
        f"Orders/day: {a.orders:.2f} -> {b.orders:.2f}"
    )

    # Investigate price increases
    if event.field == "price" and a.views and b.views:
        old = float(event.old_value)
        new = float(event.new_value)

        start = a.orders / a.views
        end = b.orders / b.views

        if new > old > 0 and end < start:
            detail += f"\nPrice change: {new / old - 1:+.2%}"
            detail += f"\nConversion: {start:.2%} -> {end:.2%}"

            return Finding(p, "Price increase", detail, event)

    # Investigate hidden products
    if (
        event.field == "status"
        and event.old_value == "active"
        and event.new_value == "hidden"
        and b.views == 0
    ):
        detail += f"\nViews/day: {a.views:.2f} -> 0. Stock now: {p.stock}"

        return Finding(p, "Listing hidden", detail, event)

    return None


def check_stock(
    p: Product,
    rows: list[DailyMetric],
    orders: list[RestockOrder],
) -> Finding | None:

    daily = summarize(rows).orders

    if p.stock > 0 and (daily == 0 or p.stock / daily > WARN_DAYS):
        return None

    pending = [o for o in orders if o.product_id == p.id and o.status == "open"]

    detail = f"Stock: {p.stock} | Orders/day: {daily:.2f}"

    if p.stock:
        detail += f" | Days left: {p.stock / daily:.2f}"

    else:
        latest = sorted(
            rows,
            key=lambda r: r.date,
            reverse=True,
        )

        zeros = list(takewhile(lambda r: r.orders == 0, latest))

        if zeros:
            views = sum(r.page_views for r in zeros)

            detail += f"\nSince {zeros[-1].date}: {views} views, 0 orders"

    if pending:
        detail += "\nOpen: " + ", ".join(f"{o.id} ({o.quantity} units)" for o in pending)

        return Finding(p, "Track existing restock", detail)

    return Finding(
        p,
        "Restock risk",
        detail + "\nNo open restock",
    )


def diagnose(store: StoreClient) -> list[Finding]:

    products = store.products()
    metrics = store.metrics()

    _, _, changes = analyze(products, metrics)

    history = store.change_history()
    orders = store.restock_orders()

    findings = []

    for p in products:
        rows = [r for r in metrics if r.product_id == p.id]

        for event in history:
            if event.product_id != p.id or changes[p.id] >= 0:
                continue

            finding = check_event(p, rows, event)

            if finding:
                findings.append(finding)

        risk = check_stock(p, rows, orders)

        if risk:
            findings.append(risk)

    return findings


if __name__ == "__main__":
    with httpx.Client(
        base_url=BASE_URL,
        timeout=5,
        trust_env=False,
    ) as client:
        for result in diagnose(StoreClient(client)):
            print(f"\n{result.product.id} | {result.issue}")

            print(result.evidence)
