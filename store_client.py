"""Typed, read-only tools for the mock store."""

import time

import httpx
from pydantic import TypeAdapter

from store_api.models import ChangeEvent, DailyMetric, Product, RestockOrder

BASE_URL = "http://127.0.0.1:8100"
MAX_RETRIES = 3


class StoreClient:
    def __init__(self, client: httpx.Client) -> None:
        self.client = client

    def _get(self, path: str) -> bytes:
        response = self.client.get(path)

        for attempt in range(MAX_RETRIES):
            if response.status_code != 429:
                break

            retry_after = float(response.headers.get("Retry-After", "0"))

            time.sleep(max(retry_after, 2**attempt))

            response = self.client.get(path)

        response.raise_for_status()

        return response.content

    def products(self) -> list[Product]:
        return TypeAdapter(list[Product]).validate_json(self._get("/products"))

    def metrics(self) -> list[DailyMetric]:
        return TypeAdapter(list[DailyMetric]).validate_json(self._get("/metrics"))

    def change_history(self) -> list[ChangeEvent]:
        return TypeAdapter(list[ChangeEvent]).validate_json(self._get("/change-history"))

    def restock_orders(self) -> list[RestockOrder]:
        return TypeAdapter(list[RestockOrder]).validate_json(self._get("/restock-orders"))


def main() -> None:

    with httpx.Client(
        base_url=BASE_URL,
        timeout=5,
        trust_env=False,
    ) as client:
        store = StoreClient(client)

        products = store.products()
        metrics = store.metrics()
        history = store.change_history()
        orders = store.restock_orders()

    print(f"Products: {len(products)}")
    print(f"Daily metrics: {len(metrics)}")
    print(f"Change events: {len(history)}")
    print(f"Restock orders: {len(orders)}")

    stock = {product.id: product.stock for product in products}

    for sku in sorted({order.product_id for order in orders}):
        incoming = sum(
            order.quantity for order in orders if order.product_id == sku and order.status == "open"
        )

        print(f"{sku} | In stock: {stock[sku]} | Incoming: {incoming}")


if __name__ == "__main__":
    main()
