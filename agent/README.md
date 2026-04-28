# AIOps Self-Healing Agent

A Python Flask-based "self-healing" SRE agent that watches your SAP simulation, asks **Cursor's LLM** to perform Root Cause Analysis (RCA), and applies the fix automatically. Comes with a high-tech SOC-style dashboard.

```
+----------------------+      poll 1.5s    +----------------------+      cursor-agent       +-------------------+
|  dashboard.html      |  <------------->  |  agent.py  :5001     |  ----- subprocess --->  |  Cursor LLM       |
|  (Tailwind, dark)    |                   |  - polling loop      |                         |  (Composer / GPT  |
+----------------------+                   |  - LLM RCA           |  <----- JSON RCA -----  |   / Claude / auto)|
                                           |  - auto-fix          |                         +-------------------+
                                           +----------+-----------+
                                                      |
                                            poll 2s   |  POST /api/agent/fix
                                                      v
                                           +----------------------+
                                           |  app.py (Simulation) |
                                           |  :5000               |
                                           +----------------------+
```

## Layout

```
agent/
├── agent.py            # Flask app on port 5001 (poller + LLM client + state machine)
├── dashboard.html      # SOC dashboard, served by agent.py at /
├── requirements.txt
├── .env.example        # Copy to .env and fill in your CURSOR_API_KEY
└── README.md
```

## Why Cursor CLI (not GPT)?

The `api.cursor.com` REST API is the [**Cloud Agents API**](https://cursor.com/docs/background-agent/api/endpoints) — it launches long-running cloud agents that need a GitHub repo and run for ~30s+. That's the wrong shape for fast log RCA.

The right shape for "use my Cursor subscription to analyse a log in 1-3 seconds" is the **Cursor CLI** in non-interactive mode:

```bash
cursor-agent --print --output-format json --model auto --mode ask "Analyze this SAP log…"
```

This agent spawns exactly that command for every WARNING/ERROR log, parses the JSON, and applies the fix.

## Setup

### 1. Install the Cursor CLI

```powershell
# Windows (PowerShell)
iwr -useb https://cursor.com/install | iex
```

Then either authenticate interactively …

```powershell
cursor-agent login
```

… or grab an API key from [cursor.com/dashboard/integrations](https://cursor.com/dashboard/integrations) and put it in `.env` as `CURSOR_API_KEY`.

Verify:

```powershell
cursor-agent --version
cursor-agent models      # list available Cursor models
```

### 2. Install Python deps

```powershell
cd agent
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt

copy .env.example .env
# edit .env  →  set CURSOR_API_KEY (or skip if you ran `cursor-agent login`)
# optional: change CURSOR_MODEL  (auto | composer-1 | claude-4.5-sonnet-thinking | gpt-5.2 …)
```

## Run

1. Start the existing simulation in one terminal:

   ```powershell
   cd ..\Simulation
   python app.py        # serves on :5000
   ```

2. Start the agent in another terminal:

   ```powershell
   cd ..\agent
   python agent.py      # serves on :5001
   ```

3. Open the SOC dashboard: <http://127.0.0.1:5001/>

4. Trigger a fault from the simulation UI (<http://127.0.0.1:5000/>) — break a job, lock a user, expire a cert, or fill a disk. Within ~2 seconds you'll see:
   - Top status bar pulses **ANALYZING** (orange) → **FIXING** (cyan) → **IDLE** (green)
   - "Analysis in Progress" card on the right with a spinner ("querying CURSOR-CLI…")
   - Card flips to "Resolution Complete" with the model's root cause + action
   - Corresponding entity in the simulation flips back to `SUCCESS`

## How it works

1. **Polling** (`agent.py :: poll_loop`) — every 2 s, GETs `/api/agent/logs` from the simulation, diffs against `seen_log_ids`, and queues any new `WARNING`/`ERROR` log. `AGENT`-category logs are skipped to avoid feedback loops.
2. **RCA** (`_cursor_cli_call`) — spawns `cursor-agent --print --output-format json --mode ask --force --model <CURSOR_MODEL>` with the prompt:

   > Analyze this SAP log and provide a concise root cause and the specific resolution action needed: `<log JSON>`

   The agent parses the CLI's JSON output, extracts the assistant's text, and pulls out a strict-JSON block with `root_cause`, `action`, `fix_action`, `confidence`. On any timeout / non-zero exit, it falls back to a deterministic heuristic so the demo never stalls.
3. **Auto-fix** (`post_fix`) — maps `fix_action` → `entity_type` (`restart_job → job`, `unlock_user → user`, `purge_disk → disk`, `renew_cert → cert`) and POSTs to the simulation's `/api/agent/fix`.
4. **State** — a thread-safe `_state` dict tracks `status` (`IDLE` / `ANALYZING` / `FIXING`), `current_message`, the running event list, and counters. Exposed via `/api/agent/status` for the dashboard (polled at 1.5 s).

## API

| Method | Path                  | Description                                      |
|--------|-----------------------|--------------------------------------------------|
| GET    | `/`                   | Serves `dashboard.html`                          |
| GET    | `/api/agent/status`   | Live agent state, stats, and event stream        |
| GET    | `/api/agent/logs`     | Proxy of the simulation's logs                   |
| POST   | `/api/agent/clear`    | Clears the in-memory event stream                |
| GET    | `/api/agent/health`   | Liveness + sim/LLM reachability                  |

## Choosing a different LLM provider

`LLM_PROVIDER` in `.env` accepts:

| Value           | What it does                                                                   |
|-----------------|--------------------------------------------------------------------------------|
| `cursor-cli`    | (default) Uses Cursor CLI + Cursor models. Configure via `CURSOR_MODEL`.       |
| `openai-compat` | POSTs to any OpenAI-compatible endpoint (`LLM_BASE_URL` + `LLM_API_KEY`).      |
| `heuristic`     | No LLM at all — uses the built-in rule-based RCA. Useful for offline demos.    |

## Resilience

- All HTTP calls have explicit timeouts (`HTTP_TIMEOUT`, `LLM_TIMEOUT`).
- The CLI subprocess is killed if it exceeds `LLM_TIMEOUT`.
- LLM JSON is parsed defensively: fenced ```json blocks, raw braces, and free-text are all handled.
- If the simulation goes offline, the dashboard's `SIM` pill flips red and the agent keeps retrying.
- If `cursor-agent` isn't on PATH, the agent automatically uses the heuristic provider and the dashboard's `LLM` pill shows `FALLBACK`.
- Pre-existing logs (anything in `logs.csv` at startup) are marked seen so the agent only reacts to *new* events.
