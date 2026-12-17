"""Report sales changes, review proposals and verify approved store updates."""

import argparse
import json
from datetime import UTC, datetime
from pathlib import Path
from time import perf_counter
from uuid import uuid4

import httpx

from diagnosis import Finding, diagnose
from execution import Executor
from gemini_planner import REQUEST, prioritize
from policy import Proposal
from revenue_analysis import DAYS, SPLIT, analyze
from review import describe, propose, recheck
from store_api.models import DailyMetric, Product
from store_client import BASE_URL, StoreClient


class Trace:
    def __init__(self, mode: str):
        self.run_id = uuid4().hex
        self.mode = mode
        self.started = perf_counter()
        self.events = []
        self.payloads = {}

    def log(self, event: str, **data) -> None:
        now = datetime.now(UTC).isoformat()
        self.events.append({"time": now, "event": event, **data})

    def output(self, data):
        if isinstance(data, list) and len(data) > 5:
            key = f"response_{len(self.payloads) + 1}"
            self.payloads[key] = data
            return {"rows": len(data), "payload": key}
        return data

    def save(self) -> Path:
        folder = Path("traces")
        folder.mkdir(exist_ok=True)
        path = folder / f"{self.run_id}.json"

        data = {
            "run_id": self.run_id,
            "mode": self.mode,
            "latency_ms": round((perf_counter() - self.started) * 1000, 2),
            "events": self.events,
            "payloads": self.payloads,
        }

        path.write_text(json.dumps(data, indent=2, default=str, allow_nan=False), encoding="utf-8")
        return path


class TracedClient:
    def __init__(self, client: httpx.Client, trace: Trace):
        self.client = client
        self.trace = trace

    def get(self, url, **kwargs):
        return self.request("GET", url, **kwargs)

    def request(self, method, url, **kwargs):
        start = perf_counter()

        info = {
            "method": method,
            "path": str(url),
            "params": kwargs.get("params") or {},
            "body": kwargs.get("json"),
        }

        try:
            response = self.client.request(method, url, **kwargs)
            info["status"] = response.status_code

            try:
                info["output"] = self.trace.output(response.json())
            except ValueError:
                info["output"] = response.text[:250]

            return response

        except httpx.RequestError as exc:
            info["error"] = type(exc).__name__
            raise

        finally:
            elapsed = round((perf_counter() - start) * 1000, 2)
            self.trace.log("tool", latency_ms=elapsed, **info)


class Investigation(StoreClient):
    """Reuse the initial reads for analysis only. The executor always reads live data."""

    def __init__(self, client: TracedClient):
        super().__init__(client)
        self.catalog = super().products()
        self.rows = super().metrics()

    def products(self) -> list[Product]:
        return self.catalog

    def metrics(self) -> list[DailyMetric]:
        return self.rows

    def report(self, findings: list[Finding], trace: Trace) -> None:
        before, after, changes = analyze(self.catalog, self.rows)

        split = DAYS.index(SPLIT)
        baseline = f"{DAYS[0]} to {DAYS[split - 1]}"
        recent = f"{DAYS[split + 1]} to {DAYS[-1]}"

        print(f"\nSTORE REPORT | {len(self.catalog)} products")
        print(f"{baseline} vs {recent}")

        averages = {
            "Revenue/day": (before.revenue, after.revenue),
            "Views/day": (before.views, after.views),
            "Orders/day": (before.orders, after.orders),
        }

        for label, (old, new) in averages.items():
            unit = "$" if label == "Revenue/day" else ""
            change = f"{new / old - 1:+.2%}" if old else "n/a"

            print(f"{label:<13} {unit}{old:,.2f} -> {unit}{new:,.2f} ({change})")

        if before.views and after.views:
            print(
                f"Conversion    {before.orders / before.views:.2%} -> {after.orders / after.views:.2%}"
            )

        print("\nDAILY REVENUE CHANGE (USD)")

        labels = {f.product.id: f.issue for f in findings if f.event}

        for product in self.catalog:
            if product.stock == 0:
                labels.setdefault(product.id, "Out of stock now")

        for sku, delta in sorted(changes.items(), key=lambda item: item[1]):
            if delta < 0:
                print(f"{sku:<13} {delta:+10,.2f}  {labels.get(sku, 'Review needed')}")

        gains = sum(delta for delta in changes.values() if delta > 0)
        net = after.revenue - before.revenue

        print(f"Other gains   {gains:+10,.2f}")
        print(f"Net change    {net:+10,.2f}")

        trace.log(
            "analysis",
            baseline=baseline,
            recent=recent,
            averages=averages,
            daily_change_by_sku=changes,
            gains=gains,
            net=net,
        )


class Agent(Executor):
    def __init__(self, client: httpx.Client, trace: Trace):
        super().__init__(TracedClient(client, trace))
        self.trace = trace

    def handle(self, action: Proposal) -> str:
        sku = action.product.id

        # Check policies against fresh store data.
        error = recheck(self, action)

        decision = "BLOCKED" if error else "NEEDS_APPROVAL"

        self.trace.log("policy", sku=sku, result=decision, reason=error, action=action.model_dump())

        if error:
            print(error)
            return decision

        print(describe(action))

        # Preview mode never executes changes.
        if self.trace.mode not in {"apply", "demo"}:
            return decision

        # Require explicit human approval.
        answer = input("Approve this change? [yes/N] ").strip().lower()

        approved = answer == "yes"

        self.trace.log(
            "approval", sku=sku, kind=action.kind, target=action.target, approved=approved
        )

        if not approved:
            return "DECLINED"

        # Execute and verify the approved change.
        outcome = self._apply(action)

        self.trace.log("verification", sku=sku, result=outcome.state, detail=outcome.detail)

        print(outcome.detail)

        return outcome.state

    def run(self, *, priority: str | None = None) -> int:
        # Fetch and analyze the store data.
        data = Investigation(self.client)

        findings = diagnose(data)

        # Display the business performance report.
        data.report(findings, self.trace)

        source = "store"

        # Gemini can only prioritize verified findings.
        if priority is not None and len(findings) > 1:
            try:
                findings = prioritize(findings, priority, self.trace)

            except (KeyError, TypeError, AttributeError) as exc:
                raise ValueError("Malformed Gemini response") from exc

            source = "gemini"

        order = [f.product.id for f in findings]

        self.trace.log("plan", source=source, order=order)

        print(f"\nReview order ({source}): {' -> '.join(order) or 'none'}")
        print("Event comparisons exclude the day of each recorded change.")

        results = []

        for f in findings:
            p = f.product

            self.trace.log("finding", sku=p.id, issue=f.issue, evidence=f.evidence)

            action = propose(f, data.rows)

            print(f"\n{p.id} | {f.issue}")
            print(action.reason if action else f.evidence)

            if action is None:
                result = "NO_CHANGE"

                print(f"Current price ${p.price:.2f} | Status {p.status} | Stock {p.stock}")

                if f.issue == "Track existing restock":
                    print("Follow up on delivery of the open order.")

                self.trace.log("decision", sku=p.id, result=result, current=p.model_dump())

            else:
                result = self.handle(action)

            results.append(result)

            print(f"{p.id} | {result}")

        return self.finish(results)

    def finish(self, results: list[str]) -> int:
        verified = results.count("VERIFIED")
        declined = results.count("DECLINED")

        errors = sum(s in {"BLOCKED", "FAILED", "UNVERIFIED"} for s in results)

        writes = sum(e.get("method") in {"PATCH", "POST"} for e in self.trace.events)

        pending = results.count("NEEDS_APPROVAL")
        unchanged = results.count("NO_CHANGE")

        self.trace.log(
            "finished",
            writes=writes,
            verified=verified,
            declined=declined,
            errors=errors,
            pending=pending,
            unchanged=unchanged,
        )

        print(f"\nNeeds approval: {pending} | No change proposed: {unchanged}")
        print(f"Verified: {verified} | Declined: {declined} | Errors: {errors}")

        return int(errors > 0)


def open_client(mode: str):
    if mode == "demo":
        from fastapi.testclient import TestClient

        from store_api.app import create_app

        return TestClient(create_app())

    return httpx.Client(base_url=BASE_URL, timeout=5, trust_env=False)


def main() -> int:
    parser = argparse.ArgumentParser()

    parser.add_argument("--mode", choices=["preview", "demo", "apply"], default="preview")

    parser.add_argument(
        "--llm",
        nargs="?",
        const=REQUEST,
        metavar="PRIORITY",
        help="Use Gemini to rank findings, optionally with a custom priority.",
    )

    args = parser.parse_args()

    trace = Trace(args.mode)

    print(f"Mode: {args.mode}")

    try:
        with open_client(args.mode) as client:
            return Agent(client, trace).run(priority=args.llm)

    except (httpx.HTTPError, ValueError, EOFError, KeyboardInterrupt) as exc:
        error = type(exc).__name__

        if isinstance(exc, httpx.HTTPStatusError):
            error = f"HTTP {exc.response.status_code}"

        trace.log("stopped", error=error)

        print(f"Stopped: {error}")

        return 2

    finally:
        print(f"Trace saved: {trace.save()}")


if __name__ == "__main__":
    raise SystemExit(main())
