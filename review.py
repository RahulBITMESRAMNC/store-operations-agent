"""Preview policy-checked proposals without modifying the store."""

from decimal import Decimal
from math import ceil

import httpx

from diagnosis import Finding, diagnose
from policy import Proposal, policy_error
from revenue_analysis import DAYS
from store_api.models import DailyMetric, Product
from store_client import BASE_URL, StoreClient

TARGET_DAYS = 7


def restock_quantity(
    product: Product,
    metrics: list[DailyMetric],
) -> int:

    rows = [r for r in metrics if r.product_id == product.id]

    if sorted(r.date for r in rows) != DAYS:
        raise ValueError(f"Incomplete demand history for {product.id}")

    total = sum(r.orders for r in rows)

    needed = ceil(TARGET_DAYS * total / len(rows)) - product.stock

    return max(
        0,
        min(needed, product.supplier_max_restock),
    )


def propose(
    finding: Finding,
    metrics: list[DailyMetric],
) -> Proposal | None:

    p = finding.product
    event = finding.event
    reason = finding.evidence

    # Restore the previous price.
    if event and event.field == "price":
        if Decimal(str(p.price)) != Decimal(event.new_value):
            return None

        return Proposal(
            product=p,
            kind="price",
            target=Decimal(event.old_value),
            reason=reason,
        )

    # Restore the previous visibility status.
    if event and event.field == "status":
        if p.status != event.new_value or p.stock == 0:
            return None

        return Proposal(
            product=p,
            kind="status",
            target=event.old_value,
            reason=reason,
        )

    # Calculate the required restock quantity.
    if finding.issue == "Restock risk":
        quantity = restock_quantity(p, metrics)

        if quantity > 0:
            reason += f"\nTarget: {TARGET_DAYS} days, assuming one unit per order."

            return Proposal(
                product=p,
                kind="restock",
                target=quantity,
                reason=reason,
            )

    return None


def recheck(
    store: StoreClient,
    action: Proposal,
) -> str | None:

    current = next(
        (p for p in store.products() if p.id == action.product.id),
        None,
    )

    if current is None:
        return "Product no longer exists"

    orders = store.restock_orders() if action.kind == "restock" else []

    return policy_error(
        action,
        current,
        orders,
    )


def describe(action: Proposal) -> str:

    p = action.product
    target = action.target

    if action.kind == "price":
        return f"Price: ${p.price:.2f} -> ${target:.2f} | Unit cost: ${p.unit_cost:.2f}"

    if action.kind == "status":
        return f"Status: {p.status} -> {target}"

    cost = Decimal(str(p.unit_cost)) * int(target)

    return f"Restock: {target} units | Estimated cost: ${cost:,.2f}"


def review(store: StoreClient) -> list[Proposal]:

    findings = diagnose(store)

    metrics = store.metrics()

    approved = []

    for finding in findings:
        print(f"\n{finding.product.id} | {finding.issue}")

        action = propose(finding, metrics)

        if action is None:
            print(finding.evidence)
            print("No change proposed.")

            continue

        error = recheck(store, action)

        if error:
            print(f"BLOCKED - {error}")

            continue

        print(action.reason)

        print(describe(action))

        answer = input("Approve this change? [yes/N] ").strip().lower()

        if answer == "yes":
            approved.append(action)

            print("Approved")

        else:
            print("Skipped")

    return approved


if __name__ == "__main__":
    print("DRY RUN - No store changes will be made.")

    with httpx.Client(
        base_url=BASE_URL,
        timeout=5,
        trust_env=False,
    ) as client:
        choices = review(StoreClient(client))

    print(f"Dry run complete: {len(choices)} approved, 0 changes applied.")
