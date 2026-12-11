"""Typed inputs and outputs for PO lookup and deterministic recovery simulation."""

import re
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Literal


@dataclass(frozen=True)
class POLookupInput:
    po_id: str


@dataclass(frozen=True)
class PurchaseOrder:
    po_id: str
    sku: str
    destination: str
    units: int
    original_eta: date


@dataclass(frozen=True)
class POLookupOutput:
    order: PurchaseOrder | None


@dataclass(frozen=True)
class Stock:
    warehouse: str
    units: int
    revision: int


@dataclass(frozen=True)
class InventorySnapshot:
    source: Stock
    destination: Stock


@dataclass(frozen=True)
class Policy:
    source: str = "WEST"
    source_floor: int = 800
    demand_units: int = 1500
    demand_on: date = date(2027, 1, 16)
    ship_on: date = date(2027, 1, 14)
    transit_days: int = 1
    cost_per_unit_cents: int = 30


@dataclass(frozen=True)
class RecoveryInput:
    order: PurchaseOrder
    revised_eta: date
    inventory: InventorySnapshot
    policy: Policy


@dataclass(frozen=True)
class Scenario:
    scenario_id: Literal["wait", "transfer"]
    unfilled_units: int
    transfer_units: int
    cost_cents: int
    source_after: int
    blockers: tuple[str, ...]
    arrival_on: date | None = None


@dataclass(frozen=True)
class RecoveryOutput:
    wait: Scenario
    transfer: Scenario


def simulate(inputs: RecoveryInput) -> RecoveryOutput:
    policy = inputs.policy
    inbound = inputs.order.units if inputs.revised_eta <= policy.demand_on else 0
    available = inputs.inventory.destination.units + inbound
    shortfall = max(0, policy.demand_units - available)
    source = inputs.inventory.source.units
    arrival = policy.ship_on + timedelta(days=policy.transit_days)
    source_after = source - shortfall
    blockers = []
    if not shortfall:
        blockers.append("no_shortfall")
    if arrival > policy.demand_on:
        blockers.append("arrives_after_demand")
    if source_after < policy.source_floor:
        blockers.append("breaches_source_floor")

    return RecoveryOutput(
        wait=Scenario("wait", shortfall, 0, 0, source, ()),
        transfer=Scenario(
            scenario_id="transfer",
            unfilled_units=shortfall if arrival > policy.demand_on else 0,
            transfer_units=shortfall,
            cost_cents=shortfall * policy.cost_per_unit_cents,
            source_after=source_after,
            blockers=tuple(blockers),
            arrival_on=arrival,
        ),
    )


class EvidenceError(ValueError):
    """The email or the proposed extraction needs clarification."""


@dataclass(frozen=True)
class Evidence:
    po_id: str
    revised_eta: date
    quotes: tuple[str, ...]


def read_evidence(email: str) -> Evidence:
    """Recognize the PO reference and labeled ISO date in the synthetic format."""
    po_ids = set(re.findall(r"\bPO-[0-9]+\b", email))
    if len(po_ids) != 1:
        raise EvidenceError("Expected exactly one distinct PO reference.")

    lines = tuple(line.strip() for line in email.splitlines())
    quotes = tuple(line for line in lines if re.match(r"Revised ETA\b", line, re.I))
    dates = set()
    for quote in quotes:
        match = re.fullmatch(r"Revised ETA:[ \t]+([0-9]{4}-[0-9]{2}-[0-9]{2})\.?", quote, re.I)
        if not match:
            raise EvidenceError("A revised ETA line does not contain a single ISO date.")
        try:
            dates.add(date.fromisoformat(match[1]))
        except ValueError as error:
            raise EvidenceError("The revised ETA is not a calendar date.") from error
    if len(dates) != 1:
        raise EvidenceError("Expected one unambiguous revised ETA date.")
    return Evidence(po_ids.pop(), dates.pop(), quotes)


@dataclass(frozen=True)
class TransferPayload:
    po_id: str
    sku: str
    source: Stock
    destination: Stock
    units: int
    ship_on: date
    arrival_on: date
    cost_cents: int
