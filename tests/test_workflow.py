import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from supplier_exception_agent.__main__ import FIXTURE
from supplier_exception_agent.domain import Policy, RecoveryOutput
from supplier_exception_agent.erp import ERP, LostResponse
from supplier_exception_agent.models import OpenAI, Replay
from supplier_exception_agent.workflow import plan


EMAIL = FIXTURE.read_text(encoding="utf-8")
EXTRACTION = {
    "po_id": "PO-1042",
    "revised_eta": "2027-01-20",
    "quote": "Revised ETA: 2027-01-20.",
}


class FixedChoice(Replay):
    def __init__(self, **choice: object) -> None:
        self.choice = choice

    def choose(self, comparison: RecoveryOutput) -> dict:
        return self.choice


class WrongQuote(Replay):
    def extract(self, email: str) -> dict:
        return {**EXTRACTION, "quote": "Revised ETA: 2027-01-20"}


def hosted_response(proposal: dict) -> io.BytesIO:
    return io.BytesIO(json.dumps({
        "status": "completed",
        "output": [{"type": "message", "role": "assistant", "content": [
            {"type": "output_text", "text": json.dumps(proposal)},
        ]}],
    }).encode())


class SupplierExceptionTests(unittest.TestCase):
    def setUp(self) -> None:
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        self.directory = Path(temp_dir.name)

    def database(self, name: str = "erp") -> ERP:
        erp = ERP(self.directory / f"{name}.sqlite", create=True)
        erp.initialize()
        return erp

    def test_01_ref_case_creates_one_approved_transfer(self) -> None:
        adapters = {"replay": Replay(), "hosted_api_stub": OpenAI("test-key")}
        for name, adapter in adapters.items():
            with self.subTest(adapter=name), self.database(name) as erp, patch(
                "supplier_exception_agent.models.urlopen",
                side_effect=[hosted_response(EXTRACTION), hosted_response({"scenario_id": "transfer"})],
            ) as request:
                draft = plan(erp, EMAIL, adapter)
                self.assertEqual(draft["status"], "ready")
                self.assertEqual(draft["evidence"], EXTRACTION)
                self.assertEqual(draft["comparison"]["wait"]["unfilled_units"], 1200)
                self.assertEqual(draft["comparison"]["transfer"]["unfilled_units"], 0)
                self.assertEqual(draft["comparison"]["transfer"]["source_after"], 800)
                payload = draft["payload"]
                self.assertEqual(payload["po_id"], "PO-1042")
                self.assertEqual(payload["sku"], "SKU-RED")
                self.assertEqual(payload["units"], 1200)
                self.assertEqual(payload["cost_cents"], 36000)
                self.assertEqual(payload["source"]["warehouse"], "WEST")
                self.assertEqual(payload["destination"]["warehouse"], "EAST")
                self.assertEqual(payload["arrival_on"], "2027-01-15")
                self.assertEqual(erp.approve(payload)["payload_sha256"], draft["payload_sha256"])
                receipt = erp.execute(payload)["receipt"]
                self.assertEqual(erp.orders(), [receipt])
                self.assertEqual(receipt["payload"], payload)
                self.assertEqual(erp.inventory("WEST", "EAST").source.units, 800)
                self.assertEqual(erp.inventory("WEST", "EAST").destination.units, 300)
                self.assertEqual([e["event"] for e in erp.events()], [
                    "planning_started", "eta_extracted", "po_matched", "scenarios_compared",
                    "scenario_selected", "draft_ready", "approval_granted", "transfer_committed",
                ])
                if name == "replay":
                    request.assert_not_called()
                else:
                    self.assertEqual(request.call_count, 2)
                    extraction, selection = [call.args[0] for call in request.call_args_list]
                    self.assertEqual(extraction.full_url, "https://api.openai.com/v1/responses")
                    self.assertEqual(extraction.get_method(), "POST")
                    self.assertEqual(extraction.get_header("Authorization"), "Bearer test-key")
                    extract_body = json.loads(extraction.data)
                    choose_body = json.loads(selection.data)
                    self.assertEqual(extract_body["input"], EMAIL)
                    self.assertFalse(extract_body["store"])
                    self.assertTrue(extract_body["text"]["format"]["strict"])
                    self.assertEqual(choose_body["text"]["format"]["schema"]["required"],
                                     ["scenario_id"])
                    self.assertEqual(json.loads(choose_body["input"])["wait"]["unfilled_units"],
                                     1200)

    def test_02_ambiguous_po_or_conflicting_eta_requires_clarification(self) -> None:
        cases = {
            "ambiguous_po": (EMAIL + "\nPlease confirm whether this was PO-1043.\n", Replay()),
            "conflicting_eta": (EMAIL + "\nRevised ETA: 2027-01-22.\n", Replay()),
            "two_dates_one_line": (
                EMAIL.replace("2027-01-20.", "2027-01-20 or 2027-01-22."), Replay(),
            ),
            "unmatched_po": (EMAIL.replace("PO-1042", "PO-1043"), Replay()),
            "model_quote_edited": (EMAIL, WrongQuote()),
        }
        for name, (email, adapter) in cases.items():
            with self.subTest(case=name), self.database(name) as erp:
                outcome = plan(erp, email, adapter)
                self.assertEqual(outcome["status"], "clarification_required")
                self.assertNotIn("payload", outcome)
                self.assertEqual(erp.orders(), [])

    def test_03_invalid_scenario_or_model_altered_quantity_is_rejected(self) -> None:
        cases = {
            "unknown_id": FixedChoice(scenario_id="transfer-now"),
            "quantity_override": FixedChoice(scenario_id="transfer", units=1199),
        }
        for name, adapter in cases.items():
            with self.subTest(case=name), self.database(name) as erp:
                outcome = plan(erp, EMAIL, adapter)
                self.assertEqual(outcome["status"], "rejected")
                self.assertNotIn("payload", outcome)
                self.assertEqual(erp.orders(), [])

    def test_04_late_or_below_floor_transfer_escalates(self) -> None:
        cases = {
            "arrives_after_demand": (2000, Policy(transit_days=3)),
            "breaches_source_floor": (1999, Policy()),
        }
        for blocker, (source_units, policy) in cases.items():
            with self.subTest(blocker=blocker), self.database(blocker) as erp:
                erp.set_stock("WEST", source_units)
                outcome = plan(erp, EMAIL, FixedChoice(scenario_id="transfer"), policy)
                self.assertEqual(outcome["status"], "escalated")
                self.assertIn(blocker, outcome["blockers"])
                self.assertNotIn("payload", outcome)
                replay = plan(erp, EMAIL, Replay(), policy)
                self.assertEqual(replay["status"], "escalated")
                self.assertIn(blocker, replay["transfer_blockers"])
                self.assertEqual(erp.orders(), [])

    def test_05_missing_approval_or_modified_payload_creates_zero_orders(self) -> None:
        with self.database() as erp:
            payload = plan(erp, EMAIL, Replay())["payload"]
            self.assertEqual(erp.execute(payload)["reason"], "exact_payload_not_approved")
            self.assertEqual(erp.orders(), [])
            edited = {**payload, "units": 1199}
            self.assertEqual(erp.approve(edited)["reason"], "payload_does_not_match_draft")
            self.assertEqual(erp.approve(payload)["status"], "approved")
            self.assertEqual(erp.execute(edited)["reason"], "exact_payload_not_approved")
            self.assertEqual(erp.execute({**payload, "units": 1200.0})["status"], "rejected")
            self.assertEqual(erp.orders(), [])

    def test_06_inventory_change_requires_replanning_and_fresh_approval(self) -> None:
        with self.database() as erp:
            draft = plan(erp, EMAIL, Replay())
            old_payload = draft["payload"]
            self.assertEqual(erp.approve(old_payload)["status"], "approved")
            erp.set_stock("EAST", 400)
            self.assertEqual(erp.execute(old_payload)["status"], "replan_required")
            self.assertEqual(erp.orders(), [])

            erp.set_stock("EAST", 300)
            self.assertEqual(erp.execute(old_payload)["status"], "replan_required")
            self.assertEqual(erp.approve(old_payload)["status"], "replan_required")
            self.assertEqual(erp.orders(), [])

            new_draft = plan(erp, EMAIL, Replay())
            new_payload = new_draft["payload"]
            self.assertEqual(new_payload["units"], old_payload["units"])
            self.assertNotEqual(new_draft["payload_sha256"], draft["payload_sha256"])
            self.assertEqual(erp.execute(new_payload)["reason"], "exact_payload_not_approved")
            self.assertEqual(erp.orders(), [])
            self.assertEqual(erp.approve(new_payload)["status"], "approved")
            self.assertEqual(erp.execute(new_payload)["status"], "executed")
            self.assertEqual(len(erp.orders()), 1)

    def test_07_retry_after_lost_response_replays_receipt_after_reopen(self) -> None:
        with self.database() as erp:
            payload = plan(erp, EMAIL, Replay())["payload"]
            self.assertEqual(erp.approve(payload)["status"], "approved")
            with self.assertRaises(LostResponse):
                erp.execute(payload, lose_response=True)
            original, = erp.orders()

        with ERP(self.directory / "erp.sqlite") as reopened:
            self.assertEqual(reopened.execute(payload)["receipt"], original)
            self.assertEqual(reopened.orders(), [original])
            self.assertEqual(reopened.inventory("WEST", "EAST").source.units, 800)
            self.assertEqual(reopened.events()[-1]["event"], "receipt_replayed")
