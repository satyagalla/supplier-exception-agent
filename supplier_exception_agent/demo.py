"""Run review scenarios against fresh databases."""

from pathlib import Path
from tempfile import mkdtemp
from typing import Any

from .erp import ERP
from .models import Adapter, Replay
from .workflow import plan


FIXTURES = Path(__file__).parent / "fixtures"
FIXTURE = FIXTURES / "supplier_delay.txt"


def run_cases(output_dir: Path | None, adapter: Adapter, *, hosted_smoke: bool) -> dict[str, Any]:
    if output_dir:
        output_dir.mkdir(parents=True, exist_ok=True)
    root = Path(mkdtemp(prefix="supplier-exception-", dir=output_dir)).resolve()
    delay = FIXTURE.read_text(encoding="utf-8")
    correction = (FIXTURES / "supplier_correction.txt").read_text(encoding="utf-8")
    outcomes = []

    def review(name: str, path: Path, erp: ERP, steps: list[dict[str, Any]],
               statuses: list[str], expected_orders: int, final_reason: str | None = None) -> None:
        count = len(erp.orders())
        passed = ([step["status"] for step in steps] == statuses and count == expected_orders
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
        if draft["status"] == "ready":
            payload = draft["payload"]
            approval = erp.approve(payload)
            steps.append(approval)
            if approval["status"] == "approved":
                steps.append(erp.execute(payload))
        review("Successful transfer", path, erp, steps, ["ready", "approved", "executed"], 1)

    if hosted_smoke:
        path = root / "ambiguous.sqlite"
        with ERP(path, create=True) as erp:
            erp.initialize()
            email = (FIXTURES / "supplier_ambiguous.txt").read_text(encoding="utf-8")
            review("Ambiguous email", path, erp, [plan(erp, email, adapter)],
                   ["clarification_required"], 0)

    path = root / "superseded.sqlite"
    with ERP(path, create=True) as erp:
        erp.initialize()
        # Set up the hosted correction check without a redundant hosted delay call.
        draft = plan(erp, delay, Replay() if hosted_smoke else adapter)
        steps = [draft]
        if draft["status"] == "ready":
            payload = draft["payload"]
            approval = erp.approve(payload)
            steps.append(approval)
            if approval["status"] == "approved":
                latest = plan(erp, correction, adapter)
                steps.append(latest)
                if latest["status"] == "wait":
                    steps.append(erp.execute(payload))
        review("Superseded approval", path, erp, steps,
               ["ready", "approved", "wait", "replan_required"], 0, "supplier_eta_changed")

    return {
        "status": "cases_passed" if all(outcome["passed"] for outcome in outcomes) else "cases_failed",
        "cases": outcomes,
    }
