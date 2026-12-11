import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from supplier_exception_agent.demo import FIXTURE, FIXTURES
from supplier_exception_agent.domain import Policy
from supplier_exception_agent.erp import ERP, LostResponse
from supplier_exception_agent.models import Extraction, OpenAI, Replay
from supplier_exception_agent.workflow import plan


EMAIL = FIXTURE.read_text(encoding="utf-8")
EXTRACTION = {
    "po_id": "PO-1042",
    "revised_eta": "2027-01-20",
    "quote": "PO-1042 will now arrive on January 20, 2027.",
}
CORRECTION = (FIXTURES / "supplier_correction.txt").read_text(encoding="utf-8")


class EditedExtraction(Replay):
    def __init__(self, **edits: object) -> None:
        self.edits = edits

    def extract(self, email: str) -> Extraction:
        return Extraction({**super().extract(email).proposal, **self.edits})


def hosted_response(proposal: dict) -> io.BytesIO:
    return io.BytesIO(json.dumps({
        "status": "completed",
        "model": "gpt-4.1-mini-2025-04-14",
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
                return_value=hosted_response({**EXTRACTION, "summary": "The supplier updated the ETA."}),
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
                events = [event["event"] for event in erp.events()
                          if event["event"] != "model_call_completed"]
                self.assertEqual(events, [
                    "planning_started", "eta_extracted", "po_matched", "supplier_update_accepted",
                    "scenarios_compared", "scenario_selected", "draft_ready", "approval_granted",
                    "transfer_committed",
                ])
                if name == "replay":
                    request.assert_not_called()
                else:
                    request.assert_called_once()
                    extraction = request.call_args.args[0]
                    self.assertEqual(extraction.full_url, "https://api.openai.com/v1/responses")
                    self.assertEqual(extraction.get_method(), "POST")
                    self.assertEqual(extraction.get_header("Authorization"), "Bearer test-key")
                    extract_body = json.loads(extraction.data)
                    self.assertEqual(extract_body["input"], EMAIL)
                    self.assertFalse(extract_body["store"])
                    self.assertTrue(extract_body["text"]["format"]["strict"])
                    self.assertEqual(extract_body["text"]["format"]["schema"]["required"],
                                     ["po_id", "revised_eta", "quote", "summary"])
                    self.assertEqual(draft["model_call"]["model_id"], "gpt-4.1-mini-2025-04-14")
                    self.assertGreaterEqual(draft["model_call"]["latency_ms"], 0)

    def test_02_ambiguous_po_or_conflicting_eta_requires_clarification(self) -> None:
        cases = {
            "ambiguous_po": (EMAIL + "\nPlease confirm whether this was PO-1043.\n", Replay()),
            "conflicting_eta": (EMAIL + "\nRevised ETA: 2027-01-22.\n", Replay()),
            "two_dates_one_line": (
                EMAIL.replace("January 20, 2027.", "January 20, 2027 or January 22, 2027."), Replay(),
            ),
            "unmatched_po": (EMAIL.replace("PO-1042", "PO-1043"), Replay()),
            "model_quote_edited": (EMAIL, EditedExtraction(quote=EXTRACTION["quote"].rstrip("."))),
            "model_date_wrong": (EMAIL, EditedExtraction(revised_eta="2027-01-22")),
            "tentative": ("PO-1042 might arrive on January 20, 2027.", Replay()),
            "conditional": ("PO-1042 will arrive on January 20, 2027 if a truck is available.", Replay()),
            "shipping_date": ("PO-1042 will ship on January 20, 2027.", Replay()),
            "alternative": (EMAIL + "\nOr January 22, 2027.", Replay()),
        }
        for name, (email, adapter) in cases.items():
            with self.subTest(case=name), self.database(name) as erp:
                outcome = plan(erp, email, adapter)
                self.assertEqual(outcome["status"], "clarification_required")
                self.assertNotIn("payload", outcome)
                self.assertEqual(erp.orders(), [])

    def test_03_invalid_scenario_or_model_altered_quantity_is_rejected(self) -> None:
        cases = {
            "unknown_id": EditedExtraction(scenario_id="transfer-now"),
            "quantity_override": EditedExtraction(units=1199),
        }
        for name, adapter in cases.items():
            with self.subTest(case=name), self.database(name) as erp:
                outcome = plan(erp, EMAIL, adapter)
                self.assertEqual(outcome["status"], "rejected")
                self.assertNotIn("payload", outcome)
                self.assertEqual(erp.orders(), [])
        with self.database("summary") as erp:
            outcome = plan(erp, EMAIL, EditedExtraction(summary="Recommend waiting."))
            self.assertEqual(outcome["recommendation"], "transfer")
            self.assertEqual(outcome["payload"]["units"], 1200)

    def test_04_late_or_below_floor_transfer_escalates(self) -> None:
        cases = {
            "arrives_after_demand": (2000, Policy(transit_days=3)),
            "breaches_source_floor": (1999, Policy()),
        }
        for blocker, (source_units, policy) in cases.items():
            with self.subTest(blocker=blocker), self.database(blocker) as erp:
                erp.set_stock("WEST", source_units)
                outcome = plan(erp, EMAIL, Replay(), policy)
                self.assertEqual(outcome["status"], "escalated")
                self.assertIn(blocker, outcome["blockers"])
                self.assertNotIn("payload", outcome)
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
            self.assertEqual(plan(reopened, CORRECTION, Replay())["recommendation"], "wait")
            self.assertEqual(reopened.execute(payload)["receipt"], original)
            self.assertEqual(reopened.orders(), [original])
            self.assertEqual(reopened.inventory("WEST", "EAST").source.units, 800)
            self.assertEqual(reopened.events()[-1]["event"], "receipt_replayed")

    def test_08_natural_language_arrival_is_grounded_in_verbatim_quote(self) -> None:
        quotes = (
            "PO-1042 will now arrive on January 20, 2027.",
            "We now expect PO-1042 to arrive on Jan. 20, 2027.",
            "The new ETA for PO-1042 is 20 January 2027.",
            "Revised ETA: 2027-01-20.",
            "The delivery date has been updated to Jan 20th, 2027.",
            "We now expect delivery for PO-1042 on January 20, 2027.",
        )
        for index, quote in enumerate(quotes):
            with self.subTest(quote=quote), self.database(f"natural-{index}") as erp:
                email = (f"Schedule update for PO-1042\n\n"
                         f"The original ETA was 2027-01-15. {quote} Thanks for your patience.")
                outcome = plan(erp, email, Replay())
                self.assertEqual(outcome["status"], "ready")
                self.assertEqual(outcome["evidence"]["quote"], quote)
                self.assertEqual(outcome["evidence"]["revised_eta"], "2027-01-20")
                self.assertEqual(outcome["payload"]["supplier_update"]["quote"], quote)
                self.assertEqual(erp.orders(), [])

    def test_09_supplier_correction_supersedes_pending_approval(self) -> None:
        with self.database() as erp:
            old = plan(erp, EMAIL, Replay())["payload"]
            self.assertEqual(erp.approve(old)["status"], "approved")
            later = plan(erp, CORRECTION, Replay())
            self.assertEqual(later["previous_eta"], "2027-01-20")
            self.assertEqual(later["recommendation"], "wait")
            self.assertEqual(later["comparison"]["wait"]["unfilled_units"], 0)
            self.assertNotIn("payload", later)

        with ERP(self.directory / "erp.sqlite") as reopened:
            repeated_old = plan(reopened, EMAIL, Replay())
            self.assertEqual(repeated_old["message_disposition"], "older_duplicate")
            self.assertEqual(repeated_old["recommendation"], "wait")
            result = reopened.execute(old)
            self.assertEqual(result["status"], "replan_required")
            self.assertEqual(result["reason"], "supplier_eta_changed")
            changed = result["changes"]["supplier_update"]
            self.assertEqual(changed["expected"]["revised_eta"], "2027-01-20")
            self.assertEqual(changed["current"]["revised_eta"], "2027-01-15")
            self.assertEqual(reopened.events()[-1]["event"], "draft_stale")
            self.assertEqual(reopened.approve(old)["status"], "replan_required")
            self.assertEqual(reopened.orders(), [])
            self.assertEqual(reopened.inventory("WEST", "EAST").source.units, 2000)

            new_delay = "Correction: PO-1042 will now arrive on January 21, 2027."
            new = plan(reopened, new_delay, Replay())["payload"]
            self.assertEqual(new["units"], old["units"])
            self.assertEqual(new["supplier_update"]["revision"], 3)
            self.assertEqual(reopened.execute(new)["reason"], "exact_payload_not_approved")
            self.assertEqual(reopened.orders(), [])

    def test_10_duplicate_supplier_message_preserves_approval(self) -> None:
        with self.database() as erp:
            draft = plan(erp, EMAIL, Replay())
            approved = erp.approve(draft["payload"])
            self.assertEqual(approved["status"], "approved")

        with ERP(self.directory / "erp.sqlite") as reopened:
            duplicate = plan(reopened, EMAIL.replace("\n", "\r\n"), Replay())
            self.assertEqual(duplicate["message_disposition"], "duplicate")
            self.assertEqual(duplicate["approval_status"], "approved")
            self.assertEqual(duplicate["payload_sha256"], draft["payload_sha256"])
            confirmation = plan(reopened, "The ETA for PO-1042 is January 20, 2027.", Replay())
            self.assertEqual(confirmation["message_disposition"], "same_eta")
            self.assertEqual(confirmation["approval_status"], "approved")
            self.assertEqual(confirmation["payload"], draft["payload"])
            self.assertEqual(reopened.execute(draft["payload"])["status"], "executed")
            self.assertEqual(len(reopened.orders()), 1)
