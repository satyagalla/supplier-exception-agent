"""Ground evidence, accept supplier updates, and apply the recovery policy."""

import hashlib
import json
from dataclasses import asdict
from time import perf_counter
from typing import Any

from .domain import Policy, POLookupInput, RecoveryInput, TransferPayload, simulate
from .erp import ERP
from .evidence import EvidenceError, read_evidence
from .models import Adapter, ModelError
from .serialization import canonical


EVIDENCE_FIELDS = {"po_id", "revised_eta", "quote", "summary"}


def plan(erp: ERP, email: str, adapter: Adapter, policy: Policy = Policy()) -> dict[str, Any]:
    normalized = email.replace("\r\n", "\n").strip()
    message_sha256 = hashlib.sha256(normalized.encode("utf-8")).hexdigest()
    erp.record("planning_started", adapter=type(adapter).__name__, message_sha256=message_sha256)
    model_result: dict[str, Any] = {}

    def stop(status: str, reason: str) -> dict[str, Any]:
        erp.record(status, reason=reason)
        return {"status": status, "reason": reason, **model_result}

    started = perf_counter()
    try:
        extraction = adapter.extract(email)
    except ModelError as error:
        if adapter.model_id:
            model_result["model_call"] = {
                "model_id": adapter.model_id, "latency_ms": round((perf_counter() - started) * 1000),
            }
            erp.record("model_call_failed", **model_result["model_call"])
        return stop("model_error", str(error))
    if extraction.model_id:
        model_result["model_call"] = {
            "model_id": extraction.model_id, "latency_ms": round((perf_counter() - started) * 1000),
        }
        erp.record("model_call_completed", **model_result["model_call"])

    try:
        evidence = read_evidence(email)
    except EvidenceError as error:
        return stop("clarification_required", str(error))

    proposal = extraction.proposal
    if proposal.keys() != EVIDENCE_FIELDS or any(not isinstance(v, str) for v in proposal.values()):
        return stop("rejected", "Model output must contain only the supplier evidence fields.")
    if (proposal["po_id"].upper() != evidence.po_id
            or proposal["revised_eta"] != evidence.revised_eta.isoformat()
            or proposal["quote"] not in evidence.quotes):
        return stop("clarification_required", "Proposed extraction does not match the email.")
    erp.record("eta_extracted", po_id=evidence.po_id, revised_eta=evidence.revised_eta,
               quote=proposal["quote"], adapter_summary=proposal["summary"])

    order = erp.lookup_po(POLookupInput(evidence.po_id)).order
    if order is None:
        return stop("clarification_required", "No open PO matches the email.")
    erp.record("po_matched", **asdict(order))

    intake = erp.accept_update(order, evidence.revised_eta, proposal["quote"], message_sha256)
    update = intake.update
    snapshot = erp.inventory(policy.source, order.destination)
    inputs = RecoveryInput(order, update.revised_eta, snapshot, policy)
    comparison = simulate(inputs)
    erp.record("scenarios_compared", inputs=asdict(inputs), supplier_revision=update.revision,
               **asdict(comparison))
    details = {
        "evidence": {
            "po_id": order.po_id, "revised_eta": update.revised_eta.isoformat(), "quote": update.quote,
        },
        "previous_eta": intake.previous_eta.isoformat(),
        "supplier_revision": update.revision,
        "message_disposition": intake.disposition,
        "comparison": asdict(comparison),
        **model_result,
    }

    if comparison.wait.unfilled_units == 0:
        erp.record("scenario_selected", scenario_id="wait", reason="Waiting covers all demand.")
        return {**details, "status": "wait", "recommendation": "wait",
                "approval_status": "not_required", "unfilled_units": 0}

    transfer = comparison.transfer
    if transfer.blockers or transfer.unfilled_units or transfer.arrival_on is None:
        reason = "Waiting leaves a shortfall and the transfer is ineligible."
        erp.record("escalated", reason=reason, blockers=transfer.blockers)
        return {**details, "status": "escalated", "recommendation": "escalate",
                "approval_status": "unavailable", "reason": reason, "blockers": transfer.blockers}

    erp.record("scenario_selected", scenario_id="transfer",
               reason="Transfer covers the shortfall on time and preserves the source stock floor.")
    payload = TransferPayload(
        po_id=order.po_id,
        sku=order.sku,
        supplier_update=update,
        source=snapshot.source,
        destination=snapshot.destination,
        units=transfer.transfer_units,
        ship_on=policy.ship_on,
        arrival_on=transfer.arrival_on,
        cost_cents=transfer.cost_cents,
    )
    drafted = erp.save_draft(json.loads(canonical(asdict(payload))))
    return {**details, "recommendation": "transfer", **drafted}
