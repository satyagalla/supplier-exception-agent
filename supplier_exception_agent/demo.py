"""Run review scenarios against fresh databases."""

from pathlib import Path
from tempfile import mkdtemp
from typing import Any

from .erp import ERP
from .models import Adapter
from .workflow import plan


FIXTURES = Path(__file__).parent / "fixtures"
FIXTURE = FIXTURES / "supplier_delay.txt"


def run_cases(output_dir: Path | None, adapter: Adapter, *, include_ambiguity: bool = False
              ) -> dict[str, Any]:
    if output_dir:
        output_dir.mkdir(parents=True, exist_ok=True)
    root = Path(mkdtemp(prefix="supplier-exception-", dir=output_dir)).resolve()
    delay = FIXTURE.read_text(encoding="utf-8")
    correction = (FIXTURES / "supplier_correction.txt").read_text(encoding="utf-8")
    outcomes = []

    def review(name: str, path: Path, erp: ERP, steps: list[dict[str, Any]],
               statuses: list[str], expected_orders: int, *, final_reason: str | None = None,
               same_receipt: bool = True) -> None:
        count = len(erp.orders())
        passed = ([step["status"] for step in steps] == statuses and count == expected_orders
                  and same_receipt
                  and (final_reason is None or steps[-1].get("reason") == final_reason))
        outcomes.append({
            "case": name, "database": str(path), "steps": steps, "order_count": count,
            "passed": passed,
        })

    path = root / "success.sqlite"
    with ERP(path, create=True) as erp:
        erp.initialize()
        draft = plan(erp, delay, adapter)
        steps = [draft]
        same_receipt = False
        if draft["status"] == "ready":
            payload = draft["payload"]
            approval = erp.approve(payload)
            steps.append({**approval, "simulated": True})
            if approval["status"] == "approved":
                execution = erp.execute(payload)
                steps.append(execution)
                if execution["status"] == "executed":
                    retry = erp.execute(payload)
                    steps.append({**retry, "retry": True})
                    same_receipt = retry.get("receipt") == execution["receipt"]
        review("Successful transfer", path, erp, steps,
               ["ready", "approved", "executed", "executed"], 1, same_receipt=same_receipt)

    path = root / "superseded.sqlite"
    with ERP(path, create=True) as erp:
        erp.initialize()
        draft = plan(erp, delay, adapter)
        steps = [draft]
        if draft["status"] == "ready":
            payload = draft["payload"]
            approval = erp.approve(payload)
            steps.append({**approval, "simulated": True})
            if approval["status"] == "approved":
                latest = plan(erp, correction, adapter)
                steps.append(latest)
                if latest["status"] == "wait":
                    steps.append(erp.execute(payload))
        review("Superseded approval", path, erp, steps,
               ["ready", "approved", "wait", "replan_required"], 0,
               final_reason="supplier_eta_changed")

    if include_ambiguity:
        path = root / "ambiguous.sqlite"
        with ERP(path, create=True) as erp:
            erp.initialize()
            email = (FIXTURES / "supplier_ambiguous.txt").read_text(encoding="utf-8")
            review("Ambiguous email", path, erp, [plan(erp, email, adapter)],
                   ["clarification_required"], 0)

    return {
        "status": "cases_passed" if all(outcome["passed"] for outcome in outcomes) else "cases_failed",
        "simulated_approvals": True,
        "cases": outcomes,
    }
