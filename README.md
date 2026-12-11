# Supplier Exception Agent

A synthetic supplier email moves the ETA for `PO-1042` from January 15 to January 20, 2027.
Waiting leaves 1,200 units of demand unfilled. A $360 transfer arrives by the demand date
and leaves 800 units at WEST, its stock floor. If the supplier later confirms January 15
again, the recommendation switches to waiting and the earlier approval becomes stale.

## Run both cases

Use Python 3.10+ with SQLite support. The default replay needs zero dependencies or credentials.

```sh
python3 -m supplier_exception_agent demo --output-dir demo
python3 -m unittest discover -s tests -v
```

The demo simulates the operator's approval of the exact displayed draft in each case.
Every run creates two fresh SQLite databases and prints their paths. The successful
case has **one persisted order**. The correction case blocks the old approval and has
**zero persisted orders**.

## Review and approve a draft manually

Run from the repository root with a fresh directory. The default email is
[the ordinary-language delay fixture](supplier_exception_agent/fixtures/supplier_delay.txt).

```sh
review="$(mktemp -d)"
agent() { python3 -m supplier_exception_agent --db "$review/erp.sqlite" "$@"; }
agent init
agent plan --payload-out "$review/transfer.json"
cat "$review/transfer.json"
agent approve --payload "$review/transfer.json"
agent execute --payload "$review/transfer.json"
agent orders
```

To review the correction, start a fresh run and stop after `approve`. Then run the
following commands. The attempted execution returns exit code 2 and explains the change.

```sh
agent plan --email supplier_exception_agent/fixtures/supplier_correction.txt
agent execute --payload "$review/transfer.json"
agent orders
agent trace
```

`trace` shows the evidence, simulation, decision, approved payload digest, and
the expected and current values behind a stale approval. Use global `--json`
before a subcommand for raw output. To inspect the inventory check, change EAST
stock after approval with `agent set-stock --warehouse EAST --units 400`.

## How the decision is made

The application verifies the adapter's PO, date, and verbatim quote against the
email. The synthetic parser accepts affirmative arrival statements with a named
date or a labeled ISO ETA. Unclear, conflicting, or conditional statements need
clarification. The adapter's summary is included in the trace.

Code recommends waiting when it covers demand, a transfer when it covers the
shortfall on time and preserves the source floor, and escalation otherwise.
Approval binds to the canonical payload, stock revisions, and accepted supplier
revision. The CLI treats distinct confirmed ETA changes in intake order. Duplicate
messages and confirmations of the same ETA preserve the revision. Approvals
from older database versions without an update binding require replanning.

SQLite rechecks both snapshots under a write lock, then commits the source
reservation, order, and audit event together. An exact retry returns the stored
receipt even after a supplier correction.

## Hosted smoke checks

With an existing `OPENAI_API_KEY`, run the three hosted cases separately from replay.

```sh
python3 -m supplier_exception_agent smoke-openai --output-dir demo
```

The command checks the clear delay, an ambiguous email, and a correction after
approval. Each call reports its model ID and latency. The default model is
`gpt-4.1-mini`, overridable with `OPENAI_MODEL`. Each request sends one synthetic
email to the OpenAI Responses API. To use the hosted adapter in a manual run, add
`--adapter openai` to `plan`.

## Two-minute walkthrough

- **0:00–0:25** Open the delay email, then run the demo and point to the exact quote and ETA change.
- **0:25–1:00** Show the 1,200-unit shortage and the $360 transfer. Point to the approved payload, receipt, and one persisted order.
- **1:00–1:40** Show the same approval in the fresh run and the supplier's January 15 correction. Waiting now covers demand. The old approval is blocked and the database has zero orders.
- **1:40–2:00** Show the audit event with the two supplier revisions and explain why the write was blocked.
