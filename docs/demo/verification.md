# Demo verification

Verified implementation commit [`293e43a`](https://github.com/satyagalla/supplier-exception-agent/commit/293e43ae9231f15c73754066bef6cb98580b2ea1) from a fresh local clone with Python 3.12.14 and SQLite 3.53.1. Both API keys were unset.

```sh
git clone --no-local /workspace/supplier-exception-agent /tmp/supplier-readme-verification.DsM9GP/repo
cd /tmp/supplier-readme-verification.DsM9GP/repo
python -m unittest discover -s tests -v
python -m supplier_exception_agent demo
python -m supplier_exception_agent demo --check-ambiguity
```

| Check | Observed result |
| --- | --- |
| Test suite | 11 tests passed. The backend test exercised all five adapters against replay or stubbed transports. |
| Approved transfer | `ST-db81493e6e43` returned on execution and retry. SQLite held one order for 1,200 units at $360. WEST retained 800 units. |
| Superseded approval | The corrected January 15 ETA made waiting viable. The old approval was blocked with reason `supplier_eta_changed`. SQLite held zero orders. |
| Ambiguous email | Clarification required. SQLite held zero orders. |
| README excerpts and audit files | The excerpts matched the terminal lines. Both linked traces matched fresh SQLite trace output byte for byte. |
| Recording | FFprobe measured 90.000 seconds. The captioned terminal replay uses excerpts from the actual run. |

## Live checks

The signed-in Codex CLI reported its model as `gpt-6.2-sol`. A clean-checkout demo and an independent correction check hit HTTP 401. The timings below measure failed calls, and no live extraction was validated.

| Codex input | Result | Elapsed time |
| --- | --- | ---: |
| Clear delay | HTTP 401 | 1,631 ms |
| Initial delay for the superseded-approval case | HTTP 401 | 1,670 ms |
| Ambiguous email | HTTP 401 | 1,426 ms |
| Correction after a replay-generated approval | HTTP 401 | 1,434 ms |

Claude Code was unavailable. The OpenAI and Anthropic API keys were unset. Those three paths passed transport stubs, and their authenticated smoke checks were skipped.
