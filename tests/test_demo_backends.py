import io
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from supplier_exception_agent.demo import FIXTURES, run_cases
from supplier_exception_agent.models import Anthropic, ClaudeCode, Codex, EVIDENCE_SCHEMA, OpenAI, Replay


def supplier_proposal(email: str) -> dict:
    if "might arrive" in email:
        return {"po_id": "", "revised_eta": "", "quote": "", "summary": "Two possible ETAs."}
    day = 15 if "back up" in email else 20
    return {
        "po_id": "PO-1042",
        "revised_eta": f"2027-01-{day}",
        "quote": f"PO-1042 will now arrive on January {day}, 2027.",
        "summary": "The supplier confirmed an updated ETA.",
    }


def response_json(value: dict) -> io.BytesIO:
    return io.BytesIO(json.dumps(value).encode("utf-8"))


class DemoBackendTests(unittest.TestCase):
    def test_backend_schema_and_shared_demo(self) -> None:
        delay = (FIXTURES / "supplier_delay.txt").read_text(encoding="utf-8")
        correction = (FIXTURES / "supplier_correction.txt").read_text(encoding="utf-8")
        ambiguous = (FIXTURES / "supplier_ambiguous.txt").read_text(encoding="utf-8")
        choices = {
            "replay": Replay(), "codex": Codex(), "claude-code": ClaudeCode(),
            "openai": OpenAI("dummy"), "anthropic": Anthropic("dummy"),
        }
        for name, adapter in choices.items():
            received = []

            def api_call(request, *, timeout):
                body = json.loads(request.data)
                self.assertGreater(timeout, 0)
                if name == "openai":
                    self.assertEqual(request.full_url, "https://api.openai.com/v1/responses")
                    email = body["input"]
                    self.assertEqual(body["text"]["format"]["schema"], EVIDENCE_SCHEMA)
                    result = {
                        "status": "completed", "model": "stub-openai",
                        "output": [{"type": "message", "role": "assistant", "content": [
                            {"type": "output_text", "text": json.dumps(supplier_proposal(email))},
                        ]}],
                    }
                else:
                    self.assertEqual(request.full_url, "https://api.anthropic.com/v1/messages")
                    email = body["messages"][0]["content"]
                    self.assertEqual(body["output_config"]["format"]["schema"], EVIDENCE_SCHEMA)
                    result = {
                        "stop_reason": "end_turn", "model": "stub-anthropic", "content": [
                            {"type": "text", "text": json.dumps(supplier_proposal(email))},
                        ],
                    }
                received.append(email)
                return response_json(result)

            def cli_call(args, *, input, cwd, capture_output, encoding, timeout):
                self.assertNotEqual(cwd, Path.cwd())
                self.assertTrue(capture_output)
                self.assertEqual(encoding, "utf-8")
                self.assertGreater(timeout, 0)
                email = json.loads(input.split("\nSupplier email (JSON string)\n", 1)[1])
                received.append(email)
                proposal = supplier_proposal(email)
                if name == "codex":
                    self.assertEqual(args[:2], ["codex", "exec"])
                    self.assertEqual(args[args.index("--sandbox") + 1], "read-only")
                    schema = Path(args[args.index("--output-schema") + 1]).read_text()
                    self.assertEqual(json.loads(schema), EVIDENCE_SCHEMA)
                    provider_output = Path(args[args.index("--output-last-message") + 1])
                    provider_output.write_text(json.dumps(proposal))
                    return subprocess.CompletedProcess(args, 0, "", "model: stub-codex\n")

                self.assertEqual(args[:2], ["claude", "-p"])
                self.assertEqual(args[args.index("--tools") + 1], "")
                self.assertEqual(json.loads(args[args.index("--json-schema") + 1]), EVIDENCE_SCHEMA)
                envelope = {"structured_output": proposal, "modelUsage": {"stub-claude": {}}}
                return subprocess.CompletedProcess(args, 0, json.dumps(envelope), "")

            with (self.subTest(backend=name), tempfile.TemporaryDirectory() as directory,
                  patch("supplier_exception_agent.models.urlopen", side_effect=api_call),
                  patch("supplier_exception_agent.models.subprocess.run", side_effect=cli_call)):
                outcomes = run_cases(Path(directory), adapter, include_ambiguity=True)
                self.assertEqual(outcomes["status"], "cases_passed")
                self.assertTrue(outcomes["simulated_approvals"])
                success, superseded, ambiguity = outcomes["cases"]
                self.assertEqual([case["order_count"] for case in outcomes["cases"]], [1, 0, 0])
                initial, retry = success["steps"][-2:]
                self.assertEqual(initial["receipt"], retry["receipt"])
                self.assertTrue(retry["retry"])
                self.assertEqual(superseded["steps"][-1]["reason"], "supplier_eta_changed")
                self.assertEqual(ambiguity["steps"][-1]["status"], "clarification_required")
                self.assertEqual(received, [] if name == "replay" else [delay, delay, correction, ambiguous])
