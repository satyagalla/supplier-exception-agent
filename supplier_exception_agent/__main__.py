"""Command-line interface for drafting, reviewing, and executing the synthetic transfer."""

import argparse
import json
import sqlite3
import sys
from pathlib import Path

from .erp import ERP, LostResponse
from .models import ModelError, OpenAI, Replay
from .serialization import encode_date, json_object
from .workflow import plan


FIXTURE = Path(__file__).parent / "fixtures" / "supplier_delay.txt"
SUCCESS = {"initialized", "ready", "wait", "approved", "executed", "stock_set", "orders", "trace"}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True, type=Path, help="Path to the SQLite mock ERP")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("init", help="Initialize the synthetic case")
    planning = commands.add_parser("plan", help="Compare recovery options and save a draft")
    planning.add_argument("--adapter", choices=("replay", "openai"), default="replay")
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
    commands.add_parser("trace", help="List persisted decision events")
    args = parser.parse_args()

    try:
        with ERP(args.db, create=args.command == "init") as erp:
            if args.command == "init":
                erp.initialize()
                result = {"status": "initialized"}
            elif args.command == "plan":
                adapter = Replay() if args.adapter == "replay" else OpenAI.from_env()
                result = plan(erp, args.email.read_text(encoding="utf-8"), adapter)
                if result["status"] == "ready" and args.payload_out:
                    args.payload_out.write_text(render(result["payload"]) + "\n", encoding="utf-8")
            elif args.command == "approve":
                result = erp.approve(json_object(args.payload.read_text(encoding="utf-8")))
            elif args.command == "execute":
                payload = json_object(args.payload.read_text(encoding="utf-8"))
                result = erp.execute(payload, lose_response=args.lose_response)
            elif args.command == "set-stock":
                result = {"status": "stock_set", **erp.set_stock(args.warehouse, args.units)}
            elif args.command == "orders":
                receipts = erp.orders()
                result = {"status": "orders", "count": len(receipts), "receipts": receipts}
            else:
                result = {"status": "trace", "events": erp.events()}
    except (OSError, ValueError, sqlite3.Error, ModelError, LostResponse) as error:
        print(render({"status": "error", "reason": str(error)}), file=sys.stderr)
        return 1

    print(render(result))
    if result["status"] == "model_error":
        return 1
    return 0 if result["status"] in SUCCESS else 2


def render(value: object) -> str:
    return json.dumps(value, indent=2, sort_keys=True, default=encode_date)


if __name__ == "__main__":
    raise SystemExit(main())
