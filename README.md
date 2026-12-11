# Supplier Exception Agent

A supplier delay turns one open purchase order into a recovery decision. The CLI
extracts the revised ETA and a verbatim quote from a synthetic email, matches
`PO-1042`, and compares waiting with a stock transfer for `SKU-RED`.

| Scenario | Unfilled units by January 16, 2027 | Transfer cost | WEST stock remaining |
| --- | ---: | ---: | ---: |
| Wait for the revised January 20 ETA | 1,200 | $0 | 2,000 |
| Transfer 1,200 units to EAST, arriving January 15 | 0 | $360 | 800 |

## Run from the repository root

Use Python 3.10+ with SQLite support. Setup requires zero dependencies or credentials.
Run each demo against a fresh database.

```sh
python3 -m unittest discover -s tests -v
mkdir -p demo
agent() { python3 -m supplier_exception_agent "$@"; }
```

### Successful replay

Review the comparison and exact JSON before running the approval command.

```sh
agent --db demo/success.sqlite init
agent --db demo/success.sqlite plan --adapter replay --payload-out demo/success.json
cat demo/success.json
agent --db demo/success.sqlite approve --payload demo/success.json
agent --db demo/success.sqlite execute --payload demo/success.json
agent --db demo/success.sqlite execute --payload demo/success.json
agent --db demo/success.sqlite orders
agent --db demo/success.sqlite trace
```

The two execute calls return the same receipt. The ERP has one order and reserves
1,200 units at WEST. The trace records the quote, simulation inputs and outcomes,
selected scenario, approved payload digest, commit, and receipt replay.

### Stale-inventory replay

```sh
agent --db demo/stale.sqlite init
agent --db demo/stale.sqlite plan --adapter replay --payload-out demo/stale.json
cat demo/stale.json
agent --db demo/stale.sqlite approve --payload demo/stale.json
agent --db demo/stale.sqlite set-stock --warehouse EAST --units 400
if agent --db demo/stale.sqlite execute --payload demo/stale.json; then
  exit 1
else
  test "$?" -eq 2
fi
agent --db demo/stale.sqlite orders
agent --db demo/stale.sqlite trace
```

Execution returns `replan_required` with reason `inventory_changed`. The ERP has
zero orders. The trace shows the approved and current stock snapshots. Plan
again to get a new payload and approve it before executing.

## Hosted adapter and guardrails

With an existing `OPENAI_API_KEY` in your environment, repeat either demo using
fresh database and payload paths and `plan --adapter openai`. The adapter uses the
OpenAI Responses API and defaults to `gpt-4.1-mini` (`OPENAI_MODEL` overrides it).
The two requests send the synthetic email and the simulated options, respectively.

Both adapters propose an extraction and a scenario ID. The application checks the
extraction against the email, looks up the open PO, and computes all quantities,
dates, and costs. Approval binds to a SHA-256 digest of canonical JSON, including
both stock revisions. SQLite rechecks the snapshot under a write lock and
commits the receipt, reservation, and trace event together. Retrying the exact
payload returns the stored receipt even after a client loses the response.

This fixture uses a labeled ISO date and a single PO reference. The simulation
models one demand date, fixed transit time, and a per-unit transfer cost. The CLI
approval represents a local operator action. The ERP mock ends at order creation
and source reservation.

## Two-minute walkthrough

- **0:00–0:20** Show the synthetic email and trace entry with the quoted January 20 ETA and matching PO.
- **0:20–0:45** Show the two simulations. Waiting leaves 1,200 units unfilled. Transferring those units costs $360 and leaves WEST at its 800-unit floor.
- **0:45–1:15** Review and approve the transfer JSON. Execute it twice and show the same receipt and one persisted order.
- **1:15–1:45** Switch to the stale demo. Change EAST stock after approval, then show the snapshot mismatch, `replan_required`, and zero orders.
- **1:45–2:00** Show the seven test results, including the lost-response test that reopens SQLite and recovers the original receipt.
