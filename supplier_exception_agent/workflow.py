"""Ground supplier evidence, compare recovery scenarios, and draft a safe transfer."""

import json
from dataclasses import asdict
from typing import Any

from .domain import EvidenceError, Policy, POLookupInput, RecoveryInput, TransferPayload
from .domain import read_evidence, simulate
from .erp import ERP
from .models import Adapter, ModelError
from .serialization import canonical


def plan(erp: ERP, email: str, adapter: Adapter, policy: Policy = Policy()) -> dict[str, Any]:
    erp.record("planning_started", adapter=type(adapter).__name__)

    def stop(status: str, reason: str, **detail: Any) -> dict[str, Any]:
        erp.record(status, reason=reason, **detail)
        return {"status": status, "reason": reason, **detail}

    try:
        evidence = read_evidence(email)
    except EvidenceError as error:
        return stop("clarification_required", str(error))

    try:
        proposal = adapter.extract(email)
    except ModelError as error:
        return stop("model_error", str(error))

    if (proposal.keys() != {"po_id", "revised_eta", "quote"}
            or proposal["po_id"] != evidence.po_id
            or proposal["revised_eta"] != evidence.revised_eta.isoformat()
            or proposal["quote"] not in evidence.quotes):
        return stop("clarification_required", "Proposed extraction does not match the email.")
    erp.record("eta_extracted", **proposal)

    order = erp.lookup_po(POLookupInput(evidence.po_id)).order
    if order is None:
        return stop("clarification_required", "No open PO matches the email.", po_id=evidence.po_id)
    erp.record("po_matched", **asdict(order))

    snapshot = erp.inventory(policy.source, order.destination)
    inputs = RecoveryInput(order, evidence.revised_eta, snapshot, policy)
    comparison = simulate(inputs)
    erp.record("scenarios_compared", inputs=asdict(inputs), **asdict(comparison))

    try:
        choice = adapter.choose(comparison)
    except ModelError as error:
        return stop("model_error", str(error))

    if choice.keys() != {"scenario_id"}:
        return stop("rejected", "Model must return only a scenario ID.")
    scenario_id = choice["scenario_id"]
    if scenario_id not in ("wait", "transfer"):
        return stop("rejected", "Model selected an unknown scenario ID.")
    erp.record("scenario_selected", scenario_id=scenario_id)

    if scenario_id == "wait":
        if comparison.wait.unfilled_units:
            return stop("escalated", "Selected wait leaves demand unfilled.",
                        unfilled_units=comparison.wait.unfilled_units,
                        transfer_blockers=comparison.transfer.blockers)
        erp.record("wait_selected", unfilled_units=0)
        return {"status": "wait", "unfilled_units": 0}

    transfer = comparison.transfer
    if transfer.blockers or transfer.unfilled_units or transfer.arrival_on is None:
        return stop("escalated", "Selected transfer is ineligible.", blockers=transfer.blockers)

    payload = TransferPayload(
        po_id=order.po_id,
        sku=order.sku,
        source=snapshot.source,
        destination=snapshot.destination,
        units=transfer.transfer_units,
        ship_on=policy.ship_on,
        arrival_on=transfer.arrival_on,
        cost_cents=transfer.cost_cents,
    )
    drafted = erp.save_draft(json.loads(canonical(asdict(payload))))
    return {**drafted, "evidence": proposal, "comparison": asdict(comparison)}
