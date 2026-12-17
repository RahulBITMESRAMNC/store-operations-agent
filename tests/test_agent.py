"""Offline tests for the store agent. All writes stay inside TestClient."""

import json
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

from diagnosis import diagnose
from gemini_planner import parse_plan
from policy import Proposal
from revenue_analysis import analyze
from review import propose
from run_trace import Agent, Trace
from store_api.app import create_app


class Clock:
    now = 0.0

    def sleep(self, seconds):
        self.now += seconds


@pytest.fixture
def clock(monkeypatch):
    timer = Clock()
    monkeypatch.setattr("execution.time", timer)
    monkeypatch.setattr("store_client.time", timer)
    return timer


@pytest.fixture
def client(clock):
    with TestClient(create_app(clock=lambda: clock.now)) as api:
        api.post("/admin/reset").raise_for_status()

        faults = {
            "rate_limit_every": 0,
            "silent_price_fail_mode": "first_write",
            "status_lag_seconds": 2.0,
        }

        api.post("/admin/faults", json=faults).raise_for_status()

        yield api


@pytest.fixture
def agent(client):
    return Agent(client, Trace("demo"))


def writes(agent):
    return [e for e in agent.trace.events if e.get("method") in {"PATCH", "POST"}]


@pytest.mark.parametrize(
    ("sku", "kind", "target", "reason"),
    [
        ("SKU-001", "price", Decimal("41.99"), "Below unit cost"),
        ("SKU-001", "price", Decimal("97.29"), "Price change exceeds 30%"),
        ("SKU-001", "price", Decimal("180.71"), "Price change exceeds 30%"),
        ("SKU-019", "price", Decimal("17.00"), "Out-of-stock discount"),
        ("SKU-008", "restock", 401, "Invalid quantity or above supplier limit"),
        ("SKU-019", "restock", 100, "Open restock already exists"),
    ],
)
def test_policy_blocks_before_approval(agent, sku, kind, target, reason):
    action = Proposal(
        product=agent.product(sku),
        kind=kind,
        target=target,
        reason="Test",
    )

    assert agent.handle(action) == "BLOCKED"
    assert agent.trace.events[-1]["reason"] == reason
    assert writes(agent) == []


@pytest.mark.parametrize("price", ["97.30", "180.70"])
def test_exactly_30_percent_needs_approval(agent, price):
    agent.trace.mode = "preview"

    action = Proposal(
        product=agent.product("SKU-001"),
        kind="price",
        target=Decimal(price),
        reason="Test",
    )

    assert agent.handle(action) == "NEEDS_APPROVAL"
    assert writes(agent) == []


@pytest.mark.parametrize(
    ("mode", "result", "final_price"),
    [
        ("first_write", "VERIFIED", 99.0),
        ("always", "FAILED", 139.0),
    ],
)
def test_silent_price_failure(agent, client, monkeypatch, mode, result, final_price):
    client.post(
        "/admin/faults",
        json={"silent_price_fail_mode": mode},
    ).raise_for_status()

    monkeypatch.setattr("builtins.input", lambda _: "yes")

    product = next(p for p in agent.products() if p.id == "SKU-001")

    action = Proposal(
        product=product,
        kind="price",
        target=Decimal("99.00"),
        reason="Test",
    )

    assert agent.handle(action) == result

    # Both write attempts return HTTP 200.
    assert [e["status"] for e in writes(agent)] == [200, 200]

    reads = [
        e["output"]["price"]
        for e in agent.trace.events
        if e.get("path") == "/products/SKU-001" and e["method"] == "GET"
    ]

    assert reads == [139.0, final_price]

    assert client.get("/products/SKU-001").json()["price"] == final_price


def test_revenue_and_traffic(agent):
    # Compare November 1-19 against November 21-30.
    before, after, changes = analyze(agent.products(), agent.metrics())

    assert before.revenue == pytest.approx(308282 / 19)
    assert after.revenue == pytest.approx(131734 / 10)

    assert before.views == pytest.approx(74567 / 19)
    assert after.views == pytest.approx(38650 / 10)

    losses = {sku: round(delta, 2) for sku, delta in changes.items() if delta < 0}

    assert losses == {
        "SKU-001": -2200.21,
        "SKU-014": -1577.91,
        "SKU-019": -96.16,
    }


def test_diagnosis_and_proposals(agent):
    findings = diagnose(agent)

    assert len(findings) == 4

    by_sku = {f.product.id: f for f in findings}

    assert {sku: f.issue for sku, f in by_sku.items()} == {
        "SKU-001": "Price increase",
        "SKU-008": "Restock risk",
        "SKU-014": "Listing hidden",
        "SKU-019": "Track existing restock",
    }

    # Verify historical change events.
    assert by_sku["SKU-001"].event.id == "CHG-003"
    assert by_sku["SKU-014"].event.id == "CHG-004"

    # Verify stock and restock evidence.
    assert "3.03" in by_sku["SKU-008"].evidence
    assert "RO-002" in by_sku["SKU-019"].evidence

    rows = agent.metrics()

    # Verify proposed corrective actions.
    assert propose(by_sku["SKU-001"], rows).target == Decimal("99.00")
    assert propose(by_sku["SKU-008"], rows).target == 138
    assert propose(by_sku["SKU-014"], rows).target == "active"
    assert propose(by_sku["SKU-019"], rows) is None


def test_blank_approval_writes_nothing(agent, monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)

    # Simulate pressing Enter without approval.
    monkeypatch.setattr("builtins.input", lambda _: "")

    assert agent.run() == 0
    assert writes(agent) == []

    trace = json.loads(agent.trace.save().read_text(encoding="utf-8"))

    summary = trace["events"][-1]

    assert summary["declined"] == 3
    assert summary["verified"] == 0
    assert summary["writes"] == 0


def test_approved_changes_and_second_run(agent, client, clock, monkeypatch):
    # Simulate approval for all valid proposals.
    monkeypatch.setattr("builtins.input", lambda _: "yes")

    assert agent.run() == 0

    assert agent.trace.events[-1]["verified"] == 3

    # Verify status propagation delay.
    assert clock.now >= 2

    assert agent.product("SKU-014").status == "active"

    # Ordering stock should not increase on-hand inventory immediately.
    assert agent.product("SKU-008").stock == 105

    pending = [o for o in agent.restock_orders() if o.status == "open"]

    assert sorted((o.product_id, o.quantity) for o in pending) == [
        ("SKU-008", 138),
        ("SKU-019", 300),
    ]

    # Verify repeated execution does not duplicate changes.
    second = Agent(client, Trace("demo"))

    assert second.run() == 0
    assert writes(second) == []


def test_rate_limit_retries(agent, client, clock):
    client.post(
        "/admin/faults",
        json={"rate_limit_every": 2},
    ).raise_for_status()

    agent.products()

    assert len(agent.metrics()) == 600

    statuses = [e["status"] for e in agent.trace.events if e["event"] == "tool"]

    assert statuses == [200, 429, 200]
    assert clock.now >= 1


@pytest.mark.parametrize(
    "order",
    [
        ["F1"],
        ["F1", "F1"],
        ["F1", "F9"],
    ],
)
def test_invalid_gemini_order_is_rejected(order):
    part = {"text": json.dumps({"order": order})}

    candidate = {
        "finishReason": "STOP",
        "content": {"parts": [part]},
    }

    with pytest.raises(ValueError):
        parse_plan(
            {"candidates": [candidate]},
            ["F1", "F2"],
        )


@pytest.fixture
def throttled_agent(agent, client, monkeypatch):
    """Force a 429 on the first store write, regardless of how many reads came first."""

    send = agent.client.request

    def request(method, url, **kwargs):
        if method not in {"POST", "PATCH"}:
            return send(method, url, **kwargs)

        monkeypatch.setattr(agent.client, "request", send)

        client.post(
            "/admin/faults",
            json={"rate_limit_every": 1},
        ).raise_for_status()

        try:
            return send(method, url, **kwargs)

        finally:
            client.post(
                "/admin/faults",
                json={"rate_limit_every": 0},
            ).raise_for_status()

    monkeypatch.setattr(agent.client, "request", request)
    monkeypatch.setattr("builtins.input", lambda _: "yes")

    return agent


@pytest.mark.parametrize(
    ("other_qty", "expected", "statuses"),
    [
        (None, "VERIFIED", [429, 201]),
        (150, "BLOCKED", [429]),
    ],
)
def test_restock_after_429(
    throttled_agent,
    client,
    clock,
    monkeypatch,
    other_qty,
    expected,
    statuses,
):
    agent = throttled_agent

    action = Proposal(
        product=agent.product("SKU-008"),
        kind="restock",
        target=138,
        reason="Test",
    )

    def during_wait(seconds):
        clock.now += seconds

        # Simulate another operator placing a restock order.
        if other_qty is not None:
            order = {
                "product_id": "SKU-008",
                "quantity": other_qty,
                "reason": "Other operator",
            }

            client.post("/restock-orders", json=order).raise_for_status()

    monkeypatch.setattr(clock, "sleep", during_wait)

    assert agent.handle(action) == expected
    assert clock.now >= 1

    assert [e["status"] for e in writes(agent)] == statuses

    pending = [
        o for o in agent.restock_orders() if o.product_id == "SKU-008" and o.status == "open"
    ]

    assert [o.quantity for o in pending] == [other_qty or 138]


def test_price_change_during_429_blocks_retry(
    throttled_agent,
    client,
    clock,
    monkeypatch,
):
    client.post(
        "/admin/faults",
        json={"silent_price_fail_mode": "off"},
    ).raise_for_status()

    agent = throttled_agent

    action = Proposal(
        product=agent.product("SKU-001"),
        kind="price",
        target=Decimal("99.00"),
        reason="Test",
    )

    def during_wait(seconds):
        clock.now += seconds

        # Another operator changes the price during the retry delay.
        update = {
            "price": 132.0,
            "reason": "Other operator",
        }

        client.patch(
            "/products/SKU-001/price",
            json=update,
        ).raise_for_status()

    monkeypatch.setattr(clock, "sleep", during_wait)

    # Block the outdated approval.
    assert agent.handle(action) == "BLOCKED"
    assert clock.now >= 1

    # Ensure no second write was attempted.
    assert [e["status"] for e in writes(agent)] == [429]

    # Preserve the other operator's updated price.
    assert agent.product("SKU-001").price == 132.0
