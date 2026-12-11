"""Command-line interface for drafting, reviewing, and executing the synthetic transfer."""

import argparse
import json
import sqlite3
import sys
from pathlib import Path
from typing import Any

from .demo import FIXTURE, run_cases
from .erp import ERP, LostResponse
from .models import BACKENDS, ModelError, make_adapter
from .serialization import encode_date, json_object
from .workflow import plan


SUCCESS = {
    "initialized", "ready", "wait", "approved", "executed", "stock_set", "orders", "trace",
    "cases_passed",
}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, help="Path to the SQLite mock ERP")
    parser.add_argument("--json", action="store_true", help="Print machine-readable output")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("init", help="Initialize the synthetic case")
    planning = commands.add_parser("plan", help="Accept an email update and recommend a recovery")
    planning.add_argument("--adapter", choices=BACKENDS, default="replay")
    planning.add_argument("--email", type=Path, default=FIXTURE)
    planning.add_argument("--payload-out", type=Path, help="Write the exact draft for review")
    approval = commands.add_parser("approve", help="Approve the exact draft JSON after review")
    approval.add_argument("--payload", type=Path, required=True)
    execution = commands.add_parser("execute", help="Execute the exact approved draft JSON")
    execution.add_argument("--payload", type=Path, required=True)
    execution.add_argument("--lose-response", action="store_true", help="Simulate a lost receipt")
    stock = commands.add_parser("set-stock", help="Simulate an inventory change")
    stock.add_argument("--warehouse", choices=("WEST", "EAST"), required=True)
    stock.add_argument("--units", type=int, required=True)
    commands.add_parser("orders", help="List persisted transfer receipts")
    commands.add_parser("trace", help="List the detailed decision events as JSON")
    for name, help_text in (
        ("demo", "Replay the successful and superseded-approval cases"),
        ("smoke-openai", "Run hosted delay, ambiguity, and correction checks"),
    ):
        suite = commands.add_parser(name, help=help_text)
        suite.add_argument("--output-dir", type=Path, help="Parent directory for the fresh databases")
        if name == "demo":
            suite.add_argument("--backend", choices=BACKENDS, default="replay")
            suite.add_argument("--check-ambiguity", action="store_true",
                               help="Also run the ambiguous-email smoke case")
    args = parser.parse_args()

    if args.command not in {"demo", "smoke-openai"} and args.db is None:
        parser.error("--db is required for individual ERP commands")
    printer = render_json if args.json else summarize
    try:
        if args.command in {"demo", "smoke-openai"}:
            legacy_smoke = args.command == "smoke-openai"
            backend = "openai" if legacy_smoke else args.backend
            result = run_cases(args.output_dir, make_adapter(backend),
                               include_ambiguity=legacy_smoke or args.check_ambiguity)
        else:
            result = run_command(args)
    except (OSError, ValueError, sqlite3.Error, ModelError, LostResponse) as error:
        print(printer({"status": "error", "reason": str(error)}), file=sys.stderr)
        return 1

    print(printer(result))
    if result["status"] == "model_error":
        return 1
    return 0 if result["status"] in SUCCESS else 2


def run_command(args: argparse.Namespace) -> dict[str, Any]:
    with ERP(args.db, create=args.command == "init") as erp:
        if args.command == "init":
            erp.initialize()
            return {"status": "initialized"}
        if args.command == "plan":
            adapter = make_adapter(args.adapter)
            result = plan(erp, args.email.read_text(encoding="utf-8"), adapter)
            if result["status"] == "ready" and args.payload_out:
                args.payload_out.write_text(render_json(result["payload"]) + "\n", encoding="utf-8")
            return result
        if args.command == "approve":
            return erp.approve(json_object(args.payload.read_text(encoding="utf-8")))
        if args.command == "execute":
            payload = json_object(args.payload.read_text(encoding="utf-8"))
            return erp.execute(payload, lose_response=args.lose_response)
        if args.command == "set-stock":
            return {"status": "stock_set", **erp.set_stock(args.warehouse, args.units)}
        if args.command == "orders":
            receipts = erp.orders()
            return {"status": "orders", "count": len(receipts), "receipts": receipts}
        return {"status": "trace", "events": erp.events()}


def render_json(value: object) -> str:
    return json.dumps(value, indent=2, sort_keys=True, default=encode_date)


def order_count(count: int) -> str:
    return f"{count:,} persisted {'order' if count == 1 else 'orders'}."


def stale_summary(changes: dict[str, Any]) -> list[str]:
    lines = ["Write blocked. Approval is stale."]
    if "supplier_update" in changes:
        expected = changes["supplier_update"]["expected"]
        current = changes["supplier_update"]["current"]
        if expected and current:
            lines.append(f"Supplier ETA changed from {expected['revised_eta']} "
                         f"(revision {expected['revision']}) to {current['revised_eta']} "
                         f"(revision {current['revision']}).")
        elif expected:
            lines.append(f"Supplier ETA {expected['revised_eta']} is no longer confirmed.")
        else:
            lines.append("The old approval has no bound supplier update.")
    if "inventory" in changes:
        stock = changes["inventory"]
        for side in ("source", "destination"):
            expected, current = stock["expected"][side], stock["current"][side]
            if expected != current:
                lines.append(
                    f"{current['warehouse']} stock changed from {expected['units']:,} units "
                    f"(revision {expected['revision']}) to {current['units']:,} units "
                    f"(revision {current['revision']})."
                )
    lines.append("Replan using the current update before approving another transfer.")
    return lines


def summarize(result: dict[str, Any]) -> str:
    status = result["status"]
    if status == "trace":
        return render_json(result)
    if "cases" in result:
        sections = ["Approvals in this demo are simulated."]
        for case in result["cases"]:
            tag = "PASS" if case["passed"] else "FAIL"
            sections.append("\n".join([
                f"{case['case']} [{tag}]",
                *(summarize(step) for step in case["steps"]),
                order_count(case["order_count"]),
                f"SQLite audit  {case['database']}",
            ]))
        return "\n\n".join(sections)

    lines = []
    if "comparison" in result:
        evidence = result["evidence"]
        comparison = result["comparison"]
        shortage = comparison["wait"]["unfilled_units"]
        cost = comparison["transfer"]["cost_cents"]
        lines.extend([
            f"{evidence['po_id']} ETA  {result['previous_eta']} → {evidence['revised_eta']}",
            f"Supplier quote  “{evidence['quote']}”",
            f"Wait leaves {shortage:,} units unfilled. Transfer cost ${cost // 100:,}.{cost % 100:02d}.",
        ])
        disposition = result["message_disposition"]
        if disposition == "older_duplicate":
            lines.append("Older duplicate ignored. Showing the current accepted update.")
        elif disposition == "duplicate":
            lines.append("Duplicate supplier message. Accepted update is unchanged.")
        elif disposition == "same_eta":
            lines.append("Supplier confirmed the current ETA. Accepted update is unchanged.")

    if status == "ready":
        payload = result["payload"]
        lines.append(f"Recommend transferring {payload['units']:,} units "
                     f"from {payload['source']['warehouse']} to {payload['destination']['warehouse']}.")
        remaining = comparison["transfer"]["source_after"]
        lines.append(f"Transfer arrives on {payload['arrival_on']}, leaving {remaining:,} units "
                     f"at {payload['source']['warehouse']}.")
        lines.append(f"Approval {result['approval_status']}.")
    elif status == "wait":
        lines.append("Recommend waiting. Transfer approval is unnecessary.")
    elif status == "approved":
        digest = result["payload_sha256"][:12]
        if result.get("simulated"):
            lines.append(f"Simulated approval for exact transfer {digest}.")
        else:
            lines.append(f"Approved exact transfer {digest}.")
    elif status == "executed":
        order_id = result["receipt"]["order_id"]
        lines.append(f"Retry returned ERP receipt {order_id}." if result.get("retry")
                     else f"ERP receipt {order_id}.")
    elif status == "replan_required":
        lines.extend(stale_summary(result["changes"]))
    elif status == "orders":
        lines.append(order_count(result["count"]))
        lines.extend(f"ERP receipt {receipt['order_id']}." for receipt in result["receipts"])
    elif status == "initialized":
        lines.append("Initialized the mock ERP.")
    elif status == "stock_set":
        lines.append(f"{result['warehouse']} stock set to {result['units']:,} units "
                     f"(revision {result['revision']}).")
    else:
        lines.append(f"{status.replace('_', ' ').capitalize()}. {result['reason']}")
        if result.get("blockers"):
            lines.append("Transfer blockers  " + ", ".join(
                blocker.replace("_", " ") for blocker in result["blockers"]
            ) + ".")
            lines.append("Transfer approval unavailable.")
    if "model_call" in result:
        call = result["model_call"]
        lines.append(f"Hosted model  {call['model_id']} in {call['latency_ms']:,} ms.")
    return "\n".join(lines)


if __name__ == "__main__":
    raise SystemExit(main())
