# Hermes Agent ↔ Polymarket Swarm (local Ollama, keyless)

How to expose the `polymarket_swarm` MCP server to **Hermes Agent**
([`NousResearch/hermes-agent`](https://github.com/NousResearch/hermes-agent))
and run the whole thing on a local, keyless stack.

There are **two independent wirings**:

1. **Hermes' own reasoning → local Ollama** (so the agent thinks on a local model).
2. **Hermes → our MCP server** (so the agent can call `run_market_swarm`).

> **⚠️ Verified end-to-end against Hermes Agent v0.14.0 (2026.5.16) on native
> Windows.** Hermes-side syntax can still drift between releases — check
> `hermes --help`, `hermes mcp --help`, and the live docs if yours differs.
> The lesson we learned the hard way: **`hermes mcp add --args "a,b,c"` does
> NOT split on commas in v0.14.0.** It stores the whole comma-string as a
> *single* argument, so the spawned process becomes `uv "run,--directory,…"`
> and `uv` dies with `unrecognized subcommand`. **Register by editing
> `config.yaml` directly (Step 3), not via `hermes mcp add`.** The
> command/path details (full `uv` path, `--directory`, the `python -m` entry,
> the long timeout) are the parts that bite if wrong.

---

## Prerequisites

- **Ollama** installed, the server running, and your model(s) pulled:
  ```
  ollama run llama3        # Hermes' brain (Step 2)
  ollama pull phi3         # the swarm's model — matches OLLAMA_MODEL in Step 3
  ```
  This serves an OpenAI-compatible API at `http://localhost:11434/v1`.
- This repo present at `C:/Users/Tulu/projects/phantom-copy` with deps synced
  (`uv run python scripts/run_swarm.py` works standalone first — prove the
  swarm runs before wiring Hermes on top).
- No API keys. Search is DuckDuckGo (`ddgs`); the LLM is your local Ollama.

---

## Step 1 — Install Hermes

On **native Windows** (early beta — the installer bundles uv, Python 3.11,
Node, ripgrep, ffmpeg and a portable Git Bash; no admin needed), run in
PowerShell:
```
iex (irm https://raw.githubusercontent.com/NousResearch/hermes-agent/main/scripts/install.ps1)
```
On **Linux / macOS / WSL2**:
```
curl -fsSL https://raw.githubusercontent.com/NousResearch/hermes-agent/main/scripts/install.sh | bash
```
**Then open a NEW shell** — the installer adds `hermes` to PATH, but your
current window won't see it until restarted (`hermes : not recognized` means
you skipped this). Run the wizard:
```
hermes setup
```

## Step 2 — Point Hermes' brain at local Ollama

Easiest path is the interactive picker (it writes the config for you):
```
hermes model   # there is NO "local Ollama" entry — the "Ollama Cloud" option
               # is ollama.com, NOT local. Choose "Custom endpoint (enter URL
               # manually)", then answer its prompts:
               #   base_url: http://localhost:11434/v1
               #   API key:  (blank / any dummy — local Ollama ignores it)
               #   API mode: Chat Completions
               #   model:    llama3:latest
```
Equivalent `config.yaml`. On **native Windows** the installer's `~/.hermes`
resolves to `%LOCALAPPDATA%\hermes` — i.e.
`C:\Users\<you>\AppData\Local\hermes\config.yaml`; on Linux / macOS / WSL2
it's `~/.hermes/config.yaml`:
```yaml
model:
  provider: custom
  model: llama3
  base_url: http://localhost:11434/v1
  # local Ollama needs no real key; use any dummy if one is required
```
> Note: Hermes' built-in `OLLAMA_BASE_URL` defaults to **Ollama Cloud**
> (`https://ollama.com/v1`). For *local* Ollama you must override it to
> `http://localhost:11434/v1` (the `provider: custom` block above does this).

## Step 3 — Register the swarm as an MCP server

In the same `config.yaml`, under `mcp_servers:`:
```yaml
mcp_servers:
  polymarket_swarm:
    command: "C:/Users/Tulu/.local/bin/uv.exe"
    args: ["run", "--directory", "C:/Users/Tulu/projects/phantom-copy",
           "python", "-m", "polymarket_swarm.mcp_server"]
    enabled: true         # re-check after any `mcp add`: a failed probe sets it false
    timeout: 1800         # per-tool-call cap (s); a sweep can run minutes on CPU
    connect_timeout: 60   # initial-handshake cap (s); default 60
    env:
      OLLAMA_MODEL: "phi3"      # faster on CPU for multi-market sweeps
      SWARM_MAX_MARKETS: "8"    # cap the work per run_topic_sweep
```

Three details that matter (verified on our side):

- **Full path to `uv`.** `uv` is typically not on PATH for a spawned
  subprocess — use the absolute path (`C:/Users/Tulu/.local/bin/uv.exe`).
  Forward slashes avoid YAML backslash-escaping on Windows.
- **`uv run --directory <project>`.** Hermes' MCP config has no `cwd` field,
  so this tells `uv` where the project + venv live regardless of Hermes'
  working directory.
- **A long `timeout`.** One `run_market_swarm` call fires a DuckDuckGo search
  + a 2-round Bull/Bear debate + adjudication on the local model. On CPU
  that's minutes; a short default timeout would kill it mid-debate.

This single server exposes BOTH tools (`run_market_swarm` + `run_topic_sweep`).

> **Do not register this with `hermes mcp add`.** In v0.14.0 its
> `--args "a,b,c"` flag does not split on commas — it saves the whole string
> as ONE argument (the saved config shows a single `args:` item like
> `- run,--directory,…,polymarket_swarm.mcp_server`), and `uv` then exits with
> `unrecognized subcommand`. Use the `config.yaml` block above, where `args`
> is a real YAML list — one element per line. If `mcp add` already wrote a
> broken single-string entry, fix that entry in place and set `enabled: true`.

## Step 4 — Reload and use

First confirm the server connects and exposes its tools. Run these at a normal
shell — NOT inside the Hermes chat (type a shell command at the chat `>` and
Hermes just *talks about* it):
```
hermes mcp list                   # polymarket_swarm should be listed
hermes mcp test polymarket_swarm  # should connect and show 2 tools
```
Then start (or restart) Hermes so it loads the server. A fresh `hermes` always
re-reads `config.yaml`; `/reload-mcp` may also work inside a running session,
but a restart is the sure thing:
```
hermes
```
Then prompt Hermes, e.g.:
> Use `run_market_swarm` to analyze market `POLY-1`,
> "Will the U.S. invade Iran before 2027?", implied_yes_price `0.26`.

Hermes calls the tool and gets back:
```
--- SWARM ANALYSIS COMPLETE ---
Market: POLY-1
Market Prior P(YES):  0.26
Swarm Probability:    0.40
Detected Edge:        +0.14
Action:               BUY_YES
Suggested Allocation: $94.59 (half-Kelly on a $1,000 paper bankroll)
Adjudicator Rationale: ...
```

Or trigger an autonomous **sector sweep**:
> Use `run_topic_sweep` with topic "iran".

Hermes gets back every contested market in the niche + the aggregate:
```
--- TOPIC SWEEP: iran ---
2 contested market(s) evaluated (half-Kelly on a $1,000 paper bankroll).

  US x Iran permanent peace deal by May 31, 2026?
    prior 0.185 -> swarm 0.235  edge +0.050  PASS  $0.00
  Will the U.S. invade Iran before 2027?
    prior 0.255 -> swarm 0.295  edge +0.040  PASS  $0.00

EDGE DISTRIBUTION (signed: swarm - prior):
  n=2  mean_edge=+0.0450  mean|edge|=0.0450
  swarm>prior=2  swarm<prior=0  swarm=prior=0  actionable=0
```

---

## The tools

- `run_market_swarm(market_id, question, implied_yes_price) -> str` — debate
  one supplied market; returns the single-market summary above.
- `run_topic_sweep(topic) -> str` — fetch every contested market whose
  question/slug matches `topic` (case-insensitive substring), debate each
  (resilient: a flaky market is skipped, not fatal), and return per-market
  calls + the aggregate EDGE DISTRIBUTION. Bounded by `SWARM_MAX_MARKETS`.

Both are ANALYSIS ONLY (paper sizing, no orders). Tunable via the MCP
server's `env:` block:

| Env var | Default | Meaning |
|---|---|---|
| `OLLAMA_MODEL` | `llama3` | Model the swarm debates on (`phi3` is faster) |
| `OLLAMA_URL` | `http://localhost:11434/v1` | Local Ollama endpoint |
| `SWARM_BANKROLL_USD` | `1000` | Notional bankroll for Kelly sizing |
| `SWARM_ROUNDS` | `2` | Debate rounds (opening + rebuttal) |
| `SWARM_MAX_RESULTS` | `4` | DuckDuckGo results per market |
| `SWARM_MAX_MARKETS` | `10` | Max markets per `run_topic_sweep` |

## Gotchas

- **Shared Ollama is the bottleneck.** Hermes' reasoning *and* the swarm's
  ~5 debate calls all queue through one CPU-bound Ollama. It works but is
  slow — consider a smaller/faster model (e.g. `phi3`) for the swarm via
  `OLLAMA_MODEL`, distinct from Hermes' brain.
- **Analysis only — no orders.** `run_market_swarm` returns a suggested
  *paper* allocation; it places no trades. Polymarket order placement is
  unimplemented (and would be gated, like the archived Kalshi `--live` path).
