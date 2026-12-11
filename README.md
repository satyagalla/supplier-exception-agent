# Supplier Exception Agent

Turns a supplier delay into a recovery recommendation and a transfer order a planner can approve.

A supplier pushes back `PO-1042`. Waiting leaves **1,200 units unfilled**. A **$360 warehouse transfer** covers the shortfall.

- **Run 1 · Approved transfer.** The mock ERP writes one order. Retrying returns the same receipt.
- **Run 2 · Supplier corrects the ETA.** The recommendation switches to waiting. The prior approval becomes stale, and the mock ERP writes zero orders.

### Run 1 · Approved transfer

```text
Supplier quote  “PO-1042 will now arrive on January 20, 2027.”
Wait leaves 1,200 units unfilled. Transfer cost $360.00.
Simulated approval for exact transfer db81493e6e43.
ERP receipt ST-db81493e6e43.
Retry returned ERP receipt ST-db81493e6e43.
1 persisted order.
```

### Run 2 · Supplier corrects the ETA

```text
Supplier quote  “PO-1042 will now arrive on January 15, 2027.”
Wait leaves 0 units unfilled. Transfer cost $0.00.
Recommend waiting. Transfer approval is unnecessary.
Write blocked. Approval is stale.
Supplier ETA changed from 2027-01-20 (revision 1) to 2027-01-15 (revision 2).
0 persisted orders.
```

### Run both cases

Run the same demo from the repository root with Python 3.10+ and SQLite support.

```sh
python -X utf8 -m supplier_exception_agent demo
```

Replay is the default. It needs no API key or extra packages. Approvals are simulated.
Each run creates fresh temporary SQLite databases and prints their paths.

### Watch the 90-second terminal walkthrough

The supplier correction starts at **0:34**. The recording shows both runs in a real terminal and includes on-screen captions.

[![Watch the 90-second terminal walkthrough](docs/demo/terminal-walkthrough.png)](https://cdn.jsdelivr.net/gh/satyagalla/supplier-exception-agent@main/docs/demo/terminal-walkthrough.mp4)

[Play the recording](https://cdn.jsdelivr.net/gh/satyagalla/supplier-exception-agent@main/docs/demo/terminal-walkthrough.mp4) · [Jump to the correction](https://cdn.jsdelivr.net/gh/satyagalla/supplier-exception-agent@main/docs/demo/terminal-walkthrough.mp4#t=34) · [Download the MP4 from GitHub](https://raw.githubusercontent.com/satyagalla/supplier-exception-agent/main/docs/demo/terminal-walkthrough.mp4)

## Inspect the workflow

[Delay email](supplier_exception_agent/fixtures/supplier_delay.txt) · [Correction email](supplier_exception_agent/fixtures/supplier_correction.txt) · [Approved-transfer trace](docs/demo/approved-transfer.trace.json) · [Superseded-approval trace](docs/demo/superseded-approval.trace.json) · [Clean-checkout verification](docs/demo/verification.md)

The adapter returns the PO, ETA, exact quote, and a one-sentence summary. Code verifies the evidence and runs the recovery policy. Approval binds the exact transfer to the accepted supplier update and both warehouses' inventory revisions. The mock ERP rechecks those bindings inside the write transaction.

<details>
<summary>Review and approve the payload manually</summary>

```sh
review="$(mktemp -d)"
agent() { python -X utf8 -m supplier_exception_agent --db "$review/erp.sqlite" "$@"; }
agent init
agent plan --payload-out "$review/transfer.json"
cat "$review/transfer.json"
agent approve --payload "$review/transfer.json"
agent execute --payload "$review/transfer.json"
agent orders
```

To inspect the superseded approval, start with a fresh database and stop after `approve`.

```sh
agent plan --email supplier_exception_agent/fixtures/supplier_correction.txt
agent execute --payload "$review/transfer.json"  # Expected exit code 2.
agent orders                                     # Expected count 0.
agent trace
```

</details>

## Optional live backends

All backends use the same extraction schema, planner, approval gate, and mock ERP. Only replay has a completed end-to-end run without mocks in this release. The live options below are experimental.

| What you have | Command | Verification |
| --- | --- | --- |
| Python only | `python -X utf8 -m supplier_exception_agent demo` | Clean-checkout replay passed |
| Signed-in Codex CLI | `python -X utf8 -m supplier_exception_agent demo --backend codex` | Stub passed. Live attempt received HTTP 401 |
| Signed-in Claude Code CLI | `python -X utf8 -m supplier_exception_agent demo --backend claude-code` | Stub passed. CLI unavailable in the verification environment |
| OpenAI API key | `python -X utf8 -m supplier_exception_agent demo --backend openai` | Stub passed. No API key configured for verification |
| Anthropic API key | `python -X utf8 -m supplier_exception_agent demo --backend anthropic` | Stub passed. No API key configured for verification |

Set `OPENAI_API_KEY` or `ANTHROPIC_API_KEY` for the corresponding API backend. Append `--check-ambiguity` to include the ambiguous-email smoke case. Live runs send synthetic emails to the selected backend and report the model ID and call latency. [Codex non-interactive mode](https://learn.chatgpt.com/docs/non-interactive-mode) · [Claude Code structured output](https://code.claude.com/docs/en/headless#get-structured-output) · [Anthropic API structured outputs](https://platform.claude.com/docs/en/build-with-claude/structured-outputs)
