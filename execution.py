"""Apply only fresh CLI approvals and verify each change in the mock store."""

import time
from decimal import Decimal
from typing import NamedTuple

import httpx

from policy import Proposal
from review import recheck, review
from store_api.models import Product, RestockOrder
from store_client import BASE_URL, MAX_RETRIES, StoreClient


class Outcome(NamedTuple):
    state: str
    detail: str


class BlockedError(Exception):
    """Policy rejected the change after review."""


class Executor(StoreClient):
    def product(self, sku: str) -> Product:
        item = Product.model_validate_json(self._get(f"/products/{sku}"))

        if item.id != sku:
            raise ValueError("Unexpected product ID")

        return item

    def _write_once(self, action: Proposal) -> httpx.Response:
        # A product or open order may have changed during approval or backoff.
        error = recheck(self, action)

        if error:
            raise BlockedError(error)

        sku = action.product.id

        body: dict[str, object] = {"reason": action.reason}

        if action.kind == "restock":
            method, path = "POST", "/restock-orders"
            body.update(product_id=sku, quantity=action.target)

        else:
            method, path = "PATCH", f"/products/{sku}/{action.kind}"
            body[action.kind] = float(action.target) if action.kind == "price" else action.target

        return self.client.request(method, path, json=body)

    def _write(self, action: Proposal) -> dict:
        # Only an explicit 429 triggers a transport retry.
        for attempt in range(MAX_RETRIES + 1):
            response = self._write_once(action)

            if response.status_code != 429 or attempt == MAX_RETRIES:
                break

            wait = float(response.headers.get("Retry-After", "0"))

            time.sleep(max(wait, 2**attempt))

        response.raise_for_status()

        return response.json()

    def _price(self, action: Proposal) -> Outcome:
        for attempt in (1, 2):
            self._write(action)

            actual = Decimal(str(self.product(action.product.id).price))

            if actual == action.target:
                return Outcome("VERIFIED", f"Price ${actual:.2f} on attempt {attempt}")

            if attempt == 1:
                print(f"Price still ${actual:.2f}. Rechecking policy before one retry.")

        return Outcome("FAILED", f"Requested ${action.target}, read ${actual:.2f} after retry")

    def _status(self, action: Proposal) -> Outcome:
        self._write(action)

        for delay in (0.5, 0.5, 1, 1, 2):
            time.sleep(delay)

            actual = self.product(action.product.id).status

            if actual == action.target:
                return Outcome("VERIFIED", f"Status {actual}")

        return Outcome("UNVERIFIED", f"Requested {action.target}, last read {actual}")

    def _restock(self, action: Proposal) -> Outcome:
        order = RestockOrder.model_validate(self._write(action))

        item = self.product(action.product.id)

        observed = next((o for o in self.restock_orders() if o.id == order.id), None)

        cost = Decimal(str(action.product.unit_cost)) * int(action.target)

        if (
            observed != order
            or order.product_id != item.id
            or order.status != "open"
            or order.quantity != action.target
            or order.unit_cost != action.product.unit_cost
            or Decimal(str(order.total_cost)) != cost
        ):
            return Outcome("UNVERIFIED", f"Inspect {order.id} before reordering")

        return Outcome(
            "VERIFIED",
            f"{order.id} open for {order.quantity} units, ${cost:,.2f}. On hand: {item.stock}",
        )

    def _apply(self, action: Proposal) -> Outcome:
        handlers = {
            "price": self._price,
            "status": self._status,
            "restock": self._restock,
        }

        try:
            return handlers[action.kind](action)

        except BlockedError as exc:
            return Outcome("BLOCKED", str(exc))

        except httpx.HTTPStatusError as exc:
            code = exc.response.status_code

            if exc.request.method != "GET" and code in (404, 422, 429):
                return Outcome("FAILED", f"HTTP {code} {exc.response.text[:160]}")

            return Outcome("UNVERIFIED", f"HTTP {code}. Check store before retrying.")

        except (httpx.RequestError, ValueError) as exc:
            return Outcome("UNVERIFIED", f"{type(exc).__name__}. Check store before retrying.")

    def run(self) -> int:
        print("MOCK STORE: approved changes will be applied after review.")

        approved = review(self)

        verified = 0

        for action in approved:
            print(f"\n{action.product.id} | {action.kind}")

            result = self._apply(action)

            print(f"{result.state} - {result.detail}")

            if result.state == "VERIFIED":
                verified += 1

        print(f"Approved: {len(approved)} | Verified: {verified}")

        return int(verified != len(approved))


if __name__ == "__main__":
    with httpx.Client(base_url=BASE_URL, timeout=5, trust_env=False) as client:
        raise SystemExit(Executor(client).run())
