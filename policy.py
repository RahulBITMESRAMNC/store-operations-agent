"""Evaluate proposed changes without writing to the store."""

from decimal import Decimal
from typing import Literal

import httpx
from pydantic import BaseModel, ConfigDict

from store_api.models import Product, RestockOrder
from store_client import BASE_URL, StoreClient

MAX_STEP = Decimal("0.30")


class Proposal(BaseModel):
    model_config = ConfigDict(frozen=True, strict=True)

    product: Product
    kind: Literal["price", "status", "restock"]
    target: Decimal | str | int
    reason: str


def price_error(
    product: Product,
    target: Decimal,
) -> str | None:

    current = Decimal(str(product.price))
    cost = Decimal(str(product.unit_cost))

    if not target.is_finite() or target <= 0 or target.as_tuple().exponent < -2:
        return "Invalid price"

    # Rule 1: Block prices below unit cost.
    if target < cost:
        return "Below unit cost"

    # Rule 2: Block price changes greater than 30%.
    if abs(target - current) > MAX_STEP * current:
        return f"Price change exceeds {MAX_STEP:.0%}"

    # Rule 3: Block discounts on out-of-stock products.
    if product.stock == 0 and target < current:
        return "Out-of-stock discount"

    if target == current:
        return "Price is unchanged"

    return None


def restock_error(
    product: Product,
    quantity: object,
    orders: list[RestockOrder],
) -> str | None:

    if type(quantity) is not int or not 1 <= quantity <= product.supplier_max_restock:
        return "Invalid quantity or above supplier limit"

    if any(o.product_id == product.id and o.status == "open" for o in orders):
        return "Open restock already exists"

    return None


def policy_error(
    proposal: Proposal,
    current: Product,
    orders: list[RestockOrder],
) -> str | None:
    """Return a blocking reason, or None for human review."""

    if current != proposal.product:
        return "Product changed since diagnosis"

    target = proposal.target

    if proposal.kind == "price":
        if not isinstance(target, Decimal):
            return "Price must be a Decimal"

        return price_error(current, target)

    if proposal.kind == "restock":
        return restock_error(current, target, orders)

    if proposal.kind != "status" or target not in ("active", "hidden"):
        return "Invalid action or status"

    return "Status is unchanged" if target == current.status else None


def demo() -> None:

    with httpx.Client(
        base_url=BASE_URL,
        timeout=5,
        trust_env=False,
    ) as client:
        store = StoreClient(client)

        products = {p.id: p for p in store.products()}

        orders = store.restock_orders()

    # Sample inputs for testing the policy engine.
    # No changes are sent to the store.

    cases = [
        ("SKU-001", "price", Decimal("41.99")),
        ("SKU-001", "price", Decimal("97.29")),
        ("SKU-001", "price", Decimal("97.30")),
        ("SKU-001", "price", Decimal("99.00")),
        ("SKU-001", "price", Decimal("180.70")),
        ("SKU-001", "price", Decimal("180.71")),
        ("SKU-019", "price", Decimal("17.00")),
        ("SKU-014", "status", "active"),
        ("SKU-008", "restock", 401),
        ("SKU-019", "restock", 100),
    ]

    for sku, kind, target in cases:
        product = products[sku]

        proposal = Proposal(
            product=product,
            kind=kind,
            target=target,
            reason="Demo",
        )

        error = policy_error(
            proposal,
            product,
            orders,
        )

        result = f"BLOCKED - {error}" if error else "NEEDS APPROVAL"

        print(f"{sku} {kind} {target} | {result}")


if __name__ == "__main__":
    demo()
