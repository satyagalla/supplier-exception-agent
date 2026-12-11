"""SQLite mock ERP with snapshot-bound approvals and atomic transfer receipts."""

import hashlib
import json
import sqlite3
from dataclasses import asdict
from datetime import date
from pathlib import Path
from typing import Any

from .domain import InventorySnapshot, POLookupInput, POLookupOutput, PurchaseOrder, Stock
from .serialization import canonical


SCHEMA = """
CREATE TABLE IF NOT EXISTS purchase_orders (
    po_id TEXT PRIMARY KEY,
    sku TEXT NOT NULL,
    destination TEXT NOT NULL,
    units INTEGER NOT NULL CHECK (units > 0),
    original_eta TEXT NOT NULL,
    status TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS inventory (
    warehouse TEXT PRIMARY KEY,
    units INTEGER NOT NULL CHECK (units >= 0),
    revision INTEGER NOT NULL DEFAULT 0
);
CREATE TRIGGER IF NOT EXISTS inventory_revision
AFTER UPDATE OF units ON inventory
WHEN OLD.units <> NEW.units
BEGIN
    UPDATE inventory SET revision = OLD.revision + 1 WHERE warehouse = NEW.warehouse;
END;
CREATE TABLE IF NOT EXISTS drafts (
    payload_sha256 TEXT PRIMARY KEY,
    payload TEXT NOT NULL,
    approved INTEGER NOT NULL DEFAULT 0 CHECK (approved IN (0, 1))
);
CREATE TABLE IF NOT EXISTS transfer_orders (
    order_id TEXT PRIMARY KEY,
    po_id TEXT NOT NULL UNIQUE REFERENCES purchase_orders (po_id),
    payload_sha256 TEXT NOT NULL UNIQUE REFERENCES drafts (payload_sha256),
    receipt TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS trace (
    seq INTEGER PRIMARY KEY,
    event TEXT NOT NULL,
    detail TEXT NOT NULL
);
INSERT OR IGNORE INTO purchase_orders (po_id, sku, destination, units, original_eta, status)
VALUES ('PO-1042', 'SKU-RED', 'EAST', 1500, '2027-01-15', 'open');
INSERT OR IGNORE INTO inventory (warehouse, units) VALUES ('WEST', 2000), ('EAST', 300);
"""


class LostResponse(RuntimeError):
    """The order committed but the caller did not receive the receipt."""


def payload_identity(payload: dict[str, Any]) -> tuple[str, str]:
    encoded = canonical(payload)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest(), encoded


class ERP:
    def __init__(self, path: Path, *, create: bool = False) -> None:
        mode = "rwc" if create else "rw"
        self.db = sqlite3.connect(f"{path.resolve().as_uri()}?mode={mode}", uri=True,
                                  isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA foreign_keys = ON")

    def __enter__(self) -> "ERP":
        return self

    def __exit__(self, *_: object) -> None:
        self.db.close()

    def initialize(self) -> None:
        with self.db:
            self.db.executescript("BEGIN IMMEDIATE;\n" + SCHEMA)

    def lookup_po(self, inputs: POLookupInput) -> POLookupOutput:
        row = self.db.execute(
            "SELECT po_id, sku, destination, units, original_eta FROM purchase_orders "
            "WHERE po_id = ? AND status = 'open'", (inputs.po_id,),
        ).fetchone()
        if row is None:
            return POLookupOutput(None)
        return POLookupOutput(PurchaseOrder(
            row["po_id"], row["sku"], row["destination"], row["units"],
            date.fromisoformat(row["original_eta"]),
        ))

    def inventory(self, source: str, destination: str) -> InventorySnapshot:
        rows = self.db.execute(
            "SELECT warehouse, units, revision FROM inventory WHERE warehouse IN (?, ?)",
            (source, destination),
        )
        stock = {row["warehouse"]: Stock(**dict(row)) for row in rows}
        return InventorySnapshot(stock[source], stock[destination])

    def set_stock(self, warehouse: str, units: int) -> dict[str, Any]:
        if not 0 <= units <= 2**63 - 1:
            raise ValueError("Stock must be a nonnegative SQLite integer.")
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            cursor = self.db.execute("UPDATE inventory SET units = ? WHERE warehouse = ?",
                                     (units, warehouse))
            if cursor.rowcount != 1:
                raise ValueError(f"Unknown warehouse {warehouse}.")
            stock = dict(self.db.execute(
                "SELECT warehouse, units, revision FROM inventory WHERE warehouse = ?",
                (warehouse,),
            ).fetchone())
            self.record("stock_set", **stock)
        return stock

    def record(self, event: str, **detail: Any) -> None:
        self.db.execute("INSERT INTO trace (event, detail) VALUES (?, ?)",
                        (event, canonical(detail)))

    def events(self) -> list[dict[str, Any]]:
        return [{"seq": row["seq"], "event": row["event"], "detail": json.loads(row["detail"])}
                for row in self.db.execute("SELECT * FROM trace ORDER BY seq")]

    def orders(self) -> list[dict[str, Any]]:
        return [json.loads(row["receipt"]) for row in
                self.db.execute("SELECT receipt FROM transfer_orders ORDER BY order_id")]

    def save_draft(self, payload: dict[str, Any]) -> dict[str, Any]:
        digest, encoded = payload_identity(payload)
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            problem = self._preflight(payload, digest)
            if problem:
                return problem
            self.db.execute("INSERT OR IGNORE INTO drafts (payload_sha256, payload) VALUES (?, ?)",
                            (digest, encoded))
            self.record("draft_ready", payload_sha256=digest, payload=payload)
        return {"status": "ready", "payload_sha256": digest, "payload": payload}

    def approve(self, payload: dict[str, Any]) -> dict[str, Any]:
        digest, encoded = payload_identity(payload)
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            draft = self._find_draft(digest, encoded)
            if draft is None:
                return self._reject("approval_rejected", digest, "payload_does_not_match_draft")
            problem = self._preflight(payload, digest)
            if problem:
                return problem
            self.db.execute("UPDATE drafts SET approved = 1 WHERE payload_sha256 = ?", (digest,))
            self.record("approval_granted", payload_sha256=digest)
        return {"status": "approved", "payload_sha256": digest}

    def execute(self, payload: dict[str, Any], *, lose_response: bool = False) -> dict[str, Any]:
        digest, encoded = payload_identity(payload)
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            draft = self._find_draft(digest, encoded)
            if draft is None or not draft["approved"]:
                return self._reject("execution_rejected", digest, "exact_payload_not_approved")

            existing = self.db.execute(
                "SELECT receipt FROM transfer_orders WHERE payload_sha256 = ?", (digest,),
            ).fetchone()
            if existing:
                receipt = json.loads(existing["receipt"])
                self.record("receipt_replayed", payload_sha256=digest, order_id=receipt["order_id"])
                return {"status": "executed", "receipt": receipt}

            problem = self._preflight(payload, digest)
            if problem:
                return problem
            receipt = {"order_id": f"ST-{digest[:12]}", "payload_sha256": digest, "payload": payload}
            self.db.execute(
                "INSERT INTO transfer_orders (order_id, po_id, payload_sha256, receipt) "
                "VALUES (?, ?, ?, ?)",
                (receipt["order_id"], payload["po_id"], digest, canonical(receipt)),
            )
            source = payload["source"]
            self.db.execute("UPDATE inventory SET units = units - ? WHERE warehouse = ?",
                            (payload["units"], source["warehouse"]))
            self.record("transfer_committed", payload_sha256=digest, order_id=receipt["order_id"],
                        source_remaining=source["units"] - payload["units"])
        if lose_response:
            raise LostResponse("Simulated response loss after commit. Retry the same payload.")
        return {"status": "executed", "receipt": receipt}

    def _find_draft(self, digest: str, encoded: str) -> sqlite3.Row | None:
        return self.db.execute(
            "SELECT approved FROM drafts WHERE payload_sha256 = ? AND payload = ?",
            (digest, encoded),
        ).fetchone()

    def _preflight(self, payload: dict[str, Any], digest: str) -> dict[str, Any] | None:
        existing = self.db.execute("SELECT order_id FROM transfer_orders WHERE po_id = ?",
                                   (payload["po_id"],)).fetchone()
        if existing:
            return self._reject("order_already_exists", digest, "po_already_has_transfer")

        expected = {"source": payload["source"], "destination": payload["destination"]}
        current = asdict(self.inventory(expected["source"]["warehouse"],
                                        expected["destination"]["warehouse"]))
        if current != expected:
            self.record("draft_stale", payload_sha256=digest, expected=expected, current=current)
            return {"status": "replan_required", "reason": "inventory_changed"}
        return None

    def _reject(self, event: str, digest: str, reason: str) -> dict[str, Any]:
        self.record(event, payload_sha256=digest, reason=reason)
        return {"status": "rejected", "reason": reason}
