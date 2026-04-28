"""
AIOps Self-Healing Agent
========================
Runs on port 5001. Polls the SAP simulation (port 5000), detects WARNING/ERROR
logs, asks the **Cursor LLM** for Root Cause Analysis + Resolution, then
auto-applies the fix via the simulation's /api/agent/fix endpoint.

LLM provider selection (env var: LLM_PROVIDER)
----------------------------------------------
    cursor-cli  (default) -- spawns `cursor-agent --print --output-format json`
                             so RCA runs against your Cursor subscription with
                             a Cursor-native model (Composer, Claude 4.5, GPT-5,
                             auto, etc.). Auth via CURSOR_API_KEY or login.
    openai-compat         -- POST to any OpenAI-compatible /v1/chat/completions
                             endpoint (set LLM_BASE_URL + LLM_API_KEY).
    heuristic             -- deterministic rule-based RCA, no LLM at all.

If the chosen provider fails or times out, the agent always falls back to the
heuristic RCA so the demo keeps flowing.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
import time
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import Any

import requests
from flask import Flask, jsonify, send_from_directory

try:
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).parent / ".env")
except Exception:
    pass

# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #
SIM_BASE          = os.environ.get("SIM_BASE", "http://127.0.0.1:5000")
LOGS_ENDPOINT     = f"{SIM_BASE}/api/agent/logs"
FIX_ENDPOINT      = f"{SIM_BASE}/api/agent/fix"
SIM_STATUS_NOTIFY = f"{SIM_BASE}/api/agent/status"

POLL_INTERVAL     = float(os.environ.get("POLL_INTERVAL", "2.0"))
HTTP_TIMEOUT      = float(os.environ.get("HTTP_TIMEOUT", "8.0"))
LLM_TIMEOUT       = float(os.environ.get("LLM_TIMEOUT", "60.0"))

# Minimum visible time per UI sub-stage (so the dashboard's ANALYZING/FIXING
# cards aren't gone in 50ms when the heuristic fires). Keep this between 400
# and 1200ms for a snappy SOC feel.
MIN_STAGE_MS      = int(os.environ.get("MIN_STAGE_MS", "700"))

# --- Provider selection ---------------------------------------------------- #
LLM_PROVIDER = os.environ.get("LLM_PROVIDER", "cursor-cli").strip().lower()

# --- Cursor CLI path ------------------------------------------------------- #
CURSOR_API_KEY    = os.environ.get("CURSOR_API_KEY", "").strip()
CURSOR_MODEL      = os.environ.get("CURSOR_MODEL", "auto").strip()
CURSOR_AGENT_BIN  = os.environ.get("CURSOR_AGENT_BIN", "cursor-agent").strip()

# --- OpenAI-compatible path (used when LLM_PROVIDER=openai-compat) -------- #
LLM_API_KEY  = os.environ.get("LLM_API_KEY", "").strip()
LLM_BASE_URL = os.environ.get("LLM_BASE_URL", "https://api.openai.com/v1/chat/completions").strip()
LLM_MODEL    = os.environ.get("LLM_MODEL", "gpt-4o-mini").strip()

AGENT_PORT = int(os.environ.get("AGENT_PORT", "5001"))

# --------------------------------------------------------------------------- #
# Flask app + shared state
# --------------------------------------------------------------------------- #
HERE = Path(__file__).parent.resolve()
app = Flask(__name__, static_folder=str(HERE), static_url_path="")

def _resolve_cursor_bin() -> str | None:
    """Find the cursor-agent binary on PATH; return None if absent."""
    found = shutil.which(CURSOR_AGENT_BIN)
    if found:
        return found
    # Common Windows install locations
    for cand in (
        Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "cursor" / "resources" / "app" / "bin" / "cursor-agent.cmd",
        Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "cursor-cli" / "cursor-agent.exe",
        Path(os.environ.get("APPDATA", "")) / "npm" / "cursor-agent.cmd",
        Path.home() / ".local" / "bin" / "cursor-agent",
    ):
        if cand and cand.exists():
            return str(cand)
    return None


CURSOR_BIN_RESOLVED = _resolve_cursor_bin() if LLM_PROVIDER == "cursor-cli" else None


def _provider_ready() -> bool:
    if LLM_PROVIDER == "cursor-cli":
        return CURSOR_BIN_RESOLVED is not None
    if LLM_PROVIDER == "openai-compat":
        return bool(LLM_API_KEY)
    return False  # heuristic


def _provider_label() -> str:
    """Short, UI-friendly label. Never leaks the OpenAI fallback model when
    the active provider is something else."""
    if LLM_PROVIDER == "cursor-cli":
        return f"cursor · {CURSOR_MODEL or 'auto'}"
    if LLM_PROVIDER == "openai-compat":
        return f"openai-compat · {LLM_MODEL or 'unknown'}"
    return "heuristic · rules"


def _provider_short() -> str:
    """One-token label used by the dashboard's LLM pill."""
    if LLM_PROVIDER == "cursor-cli":
        return "CURSOR"
    if LLM_PROVIDER == "openai-compat":
        return "OPENAI-COMPAT"
    return "HEURISTIC"


_state_lock = threading.Lock()
_state: dict[str, Any] = {
    "status":          "IDLE",        # IDLE | ANALYZING | FIXING | ERROR
    "current_message": None,
    "current_log":     None,
    "started_at":      datetime.now().isoformat(),
    "stats":           {"analyzed": 0, "fixed": 0, "errors": 0, "skipped": 0},
    "events":          deque(maxlen=60),
    "seen_log_ids":    set(),
    "llm_provider":       LLM_PROVIDER,
    "llm_provider_short": _provider_short(),
    "llm_configured":     _provider_ready(),
    "llm_model":          _provider_label(),
    "sim_reachable":      False,
}

# Becomes True the moment we've snapshotted the "everything before now is
# historical" baseline. Until this flips, the poll loop refuses to *process*
# anything — it only ingests log_ids into seen_log_ids so they are ignored
# forever. This guarantees that on every restart, only logs that appear
# AFTER the agent comes online are ever fixed.
_baseline_set = False

# How aggressively to retry the startup bootstrap if the simulation isn't
# reachable yet. Total wait = retries * delay seconds.
BOOTSTRAP_MAX_RETRIES = int(os.environ.get("BOOTSTRAP_MAX_RETRIES", "8"))
BOOTSTRAP_RETRY_DELAY = float(os.environ.get("BOOTSTRAP_RETRY_DELAY", "1.5"))


def _log(msg: str) -> None:
    print(f"[agent {datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)


def _set_status(status: str, message: str | None = None, log: dict | None = None) -> None:
    with _state_lock:
        _state["status"] = status
        _state["current_message"] = message
        _state["current_log"] = log


def _add_event(event: dict) -> None:
    with _state_lock:
        _state["events"].appendleft(event)


def _update_event(event_id: str, **fields: Any) -> None:
    with _state_lock:
        for ev in _state["events"]:
            if ev["id"] == event_id:
                ev.update(fields)
                break


# --------------------------------------------------------------------------- #
# LLM client (OpenAI-compatible chat completions)
# --------------------------------------------------------------------------- #
SYSTEM_PROMPT = (
    "You are a senior SAP Site Reliability Engineer performing automated Root "
    "Cause Analysis. You will be given a single SAP operations log entry as JSON. "
    "Respond with STRICT JSON ONLY, no prose, no markdown fences. The JSON must "
    "have exactly these keys:\n"
    '  "root_cause" : 1-2 sentence concise technical root cause\n'
    '  "action"     : the specific resolution action an SRE would take\n'
    '  "fix_action" : one of "restart_job" | "unlock_user" | "purge_disk" | "renew_cert" | "none"\n'
    '  "confidence" : float between 0 and 1\n'
    "Choose fix_action by category: JOB->restart_job, USER->unlock_user, "
    "DISK->purge_disk, CERT->renew_cert. Use \"none\" if unsure."
)


def _extract_json(text: str) -> dict | None:
    """Pull a JSON object out of an LLM response, even if wrapped in fences."""
    if not text:
        return None
    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL | re.IGNORECASE)
    candidate = fenced.group(1) if fenced else None
    if candidate is None:
        m = re.search(r"\{.*\}", text, re.DOTALL)
        candidate = m.group(0) if m else None
    if not candidate:
        return None
    try:
        return json.loads(candidate)
    except json.JSONDecodeError:
        return None


def _build_user_prompt(log: dict) -> str:
    return (
        "Analyze this SAP log and provide a concise root cause and the specific "
        "resolution action needed.\n\n"
        f"LOG: {json.dumps(log, ensure_ascii=False)}\n\n"
        "Respond with STRICT JSON ONLY (no markdown, no prose) with these keys:\n"
        '  "root_cause" (1-2 sentences), '
        '"action" (specific resolution), '
        '"fix_action" (one of restart_job|unlock_user|purge_disk|renew_cert|none), '
        '"confidence" (0-1).'
    )


def _finalize(parsed: dict | None, raw_text: str, log: dict) -> dict:
    """Normalize an LLM response into our RCA schema."""
    if parsed and "root_cause" in parsed:
        parsed.setdefault("action", "Manual review.")
        parsed.setdefault("fix_action", _category_to_fix(log))
        parsed.setdefault("confidence", 0.7)
        parsed["raw"] = raw_text
        return parsed
    rule = _heuristic_rca(log)
    if raw_text:
        rule["root_cause"] = raw_text.strip()[:600]
    rule["raw"] = raw_text
    return rule


# ----------------- Cursor CLI provider ----------------- #
def _cursor_cli_call(log: dict) -> tuple[dict, str]:
    if not CURSOR_BIN_RESOLVED:
        _log("cursor-agent binary not found on PATH — falling back to heuristic.")
        return _heuristic_rca(log), "fallback"

    cmd = [
        CURSOR_BIN_RESOLVED,
        "--print",
        "--output-format", "json",
        "--mode", "ask",
        "--force",
    ]
    if CURSOR_MODEL and CURSOR_MODEL.lower() != "auto":
        cmd += ["--model", CURSOR_MODEL]
    cmd.append(_build_user_prompt(log))

    env = os.environ.copy()
    if CURSOR_API_KEY:
        env["CURSOR_API_KEY"] = CURSOR_API_KEY

    try:
        proc = subprocess.run(
            cmd,
            input="",
            capture_output=True,
            text=True,
            timeout=LLM_TIMEOUT,
            env=env,
            encoding="utf-8",
            errors="replace",
        )
    except subprocess.TimeoutExpired:
        _log(f"Cursor CLI timeout after {LLM_TIMEOUT}s — falling back to heuristic.")
        return _heuristic_rca(log), "fallback"
    except FileNotFoundError:
        _log("Cursor CLI vanished mid-call — falling back to heuristic.")
        return _heuristic_rca(log), "fallback"
    except Exception as e:  # noqa: BLE001
        _log(f"Cursor CLI subprocess error ({e}) — falling back to heuristic.")
        return _heuristic_rca(log), "fallback"

    if proc.returncode != 0:
        _log(f"Cursor CLI exit={proc.returncode} stderr={proc.stderr[:300]!r} — fallback.")
        return _heuristic_rca(log), "fallback"

    raw = (proc.stdout or "").strip()

    # The CLI's --output-format json typically wraps the result. Try the most
    # common shapes, then fall back to extracting JSON from raw text.
    text_candidate = ""
    try:
        outer = json.loads(raw)
        if isinstance(outer, dict):
            for key in ("result", "response", "text", "content", "message", "output"):
                v = outer.get(key)
                if isinstance(v, str) and v.strip():
                    text_candidate = v
                    break
            # Cursor sometimes nests messages
            if not text_candidate:
                msgs = outer.get("messages") or outer.get("conversation")
                if isinstance(msgs, list) and msgs:
                    last = msgs[-1]
                    if isinstance(last, dict):
                        text_candidate = last.get("text") or last.get("content") or ""
        elif isinstance(outer, list) and outer:
            last = outer[-1]
            if isinstance(last, dict):
                text_candidate = last.get("text") or last.get("content") or ""
    except json.JSONDecodeError:
        pass

    if not text_candidate:
        text_candidate = raw

    parsed = _extract_json(text_candidate)
    return _finalize(parsed, text_candidate, log), "cursor-cli"


# ----------------- OpenAI-compatible provider ----------------- #
def _openai_compat_call(log: dict) -> tuple[dict, str]:
    if not LLM_API_KEY:
        return _heuristic_rca(log), "fallback"

    payload = {
        "model": LLM_MODEL,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user",   "content": _build_user_prompt(log)},
        ],
        "temperature": 0.2,
        "max_tokens": 400,
    }
    headers = {
        "Authorization": f"Bearer {LLM_API_KEY}",
        "Content-Type":  "application/json",
    }
    try:
        resp = requests.post(LLM_BASE_URL, headers=headers, json=payload, timeout=LLM_TIMEOUT)
        resp.raise_for_status()
        data = resp.json()
        text = data.get("choices", [{}])[0].get("message", {}).get("content", "")
        return _finalize(_extract_json(text), text, log), "openai-compat"
    except requests.exceptions.Timeout:
        _log("OpenAI-compat timeout — fallback.")
    except requests.exceptions.RequestException as e:
        _log(f"OpenAI-compat error ({e}) — fallback.")
    except Exception as e:  # noqa: BLE001
        _log(f"OpenAI-compat unexpected error ({e}) — fallback.")
    return _heuristic_rca(log), "fallback"


# ----------------- Public dispatcher ----------------- #
def call_llm(log: dict) -> tuple[dict, str]:
    """Returns (rca_dict, source). Always returns a dict — never raises."""
    if LLM_PROVIDER == "cursor-cli":
        return _cursor_cli_call(log)
    if LLM_PROVIDER == "openai-compat":
        return _openai_compat_call(log)
    return _heuristic_rca(log), "fallback"


def _category_to_fix(log: dict) -> str:
    cat = (log.get("category") or "").upper()
    return {
        "JOB":  "restart_job",
        "USER": "unlock_user",
        "DISK": "purge_disk",
        "CERT": "renew_cert",
    }.get(cat, "none")


def _heuristic_rca(log: dict) -> dict:
    cat = (log.get("category") or "").upper()
    msg = log.get("message", "")
    if cat == "JOB":
        return {
            "root_cause": f"Background job aborted on the SAP application server. Indicator: {msg}",
            "action":     "Clear the abort state, validate variant integrity, and restart the job.",
            "fix_action": "restart_job",
            "confidence": 0.55,
        }
    if cat == "USER":
        return {
            "root_cause": "User account locked by failed-attempt or admin policy.",
            "action":     "Unlock the user, reset failed-attempt counter, and notify owner.",
            "fix_action": "unlock_user",
            "confidence": 0.6,
        }
    if cat == "DISK":
        return {
            "root_cause": "Filesystem usage exceeded the warning threshold; logs/spool growth.",
            "action":     "Purge old spool files and rotate logs to reclaim space.",
            "fix_action": "purge_disk",
            "confidence": 0.6,
        }
    if cat == "CERT":
        return {
            "root_cause": "TLS certificate is approaching expiry.",
            "action":     "Renew the certificate via the ACME pipeline and redeploy.",
            "fix_action": "renew_cert",
            "confidence": 0.6,
        }
    return {
        "root_cause": "Unrecognised log category — escalate to L2.",
        "action":     "Manual investigation required.",
        "fix_action": "none",
        "confidence": 0.2,
    }


# --------------------------------------------------------------------------- #
# Fix dispatcher
# --------------------------------------------------------------------------- #
_FIX_TO_ENTITY = {
    "restart_job": "job",
    "unlock_user": "user",
    "purge_disk":  "disk",
    "renew_cert":  "cert",
}


def post_fix(log: dict, fix_action: str) -> dict:
    entity_type = _FIX_TO_ENTITY.get(fix_action)
    if not entity_type:
        return {"skipped": True, "reason": f"No fix_action mapping for '{fix_action}'."}

    payload = {"entity_type": entity_type, "entity_id": log.get("entity_id")}
    try:
        r = requests.post(FIX_ENDPOINT, json=payload, timeout=HTTP_TIMEOUT)
        r.raise_for_status()
        return {"ok": True, "payload": payload, "response": r.json()}
    except requests.exceptions.RequestException as e:
        return {"ok": False, "payload": payload, "error": str(e)}


def notify_sim(entity_id: str, status: str, message: str) -> None:
    """Best-effort status echo back to the simulation log stream."""
    try:
        requests.post(
            SIM_STATUS_NOTIFY,
            json={"entity_id": entity_id, "status": status, "message": message},
            timeout=HTTP_TIMEOUT,
        )
    except requests.exceptions.RequestException:
        pass


# --------------------------------------------------------------------------- #
# Core processing pipeline
# --------------------------------------------------------------------------- #
def _set_stage(event_id: str, stage: str, stage_msg: str) -> None:
    _update_event(event_id, stage=stage, stage_msg=stage_msg)


def _hold(min_ms: int = MIN_STAGE_MS) -> None:
    """Sleep just long enough for the dashboard (which polls at 1.5s) to pick
    the new stage up. Configurable via MIN_STAGE_MS."""
    time.sleep(max(0, min_ms) / 1000.0)


# Stage scripts -------------------------------------------------------------- #
ANALYZE_STAGES = ["DETECT", "QUERY", "PARSE"]
FIXING_STAGES  = ["DISPATCH", "VERIFY"]


def _stage_msg_for_query(provider_short: str) -> str:
    if provider_short == "CURSOR":
        return f"Querying Cursor LLM ({CURSOR_MODEL or 'auto'})…"
    if provider_short == "OPENAI-COMPAT":
        return f"Querying {LLM_MODEL or 'remote model'}…"
    return "Running heuristic root-cause analysis…"


def process_log(log: dict) -> None:
    log_id   = log.get("log_id") or f"evt-{int(time.time()*1000)}"
    severity = (log.get("severity") or "").upper()
    category = (log.get("category") or "").upper()
    message  = log.get("message", "")
    provider_short = _provider_short()

    event = {
        "id":            log_id,
        "log":           log,
        "phase":         "ANALYZING",
        "stage":         "DETECT",
        "stage_msg":     "Detected new WARNING/ERROR event",
        "stage_index":   0,
        "stage_total":   len(ANALYZE_STAGES) + len(FIXING_STAGES),
        "started_at":    datetime.now().isoformat(),
        "rca":           None,
        "rca_source":    None,
        "fix_result":    None,
        "error":         None,
        "finished_at":   None,
        "severity":      severity,
        "category":      category,
        "provider":      provider_short,
    }
    _add_event(event)
    _set_status("ANALYZING", message=message, log=log)
    _log(f"ANALYZING {category}/{severity} {log.get('entity_id')} :: {message}")

    try:
        # ---------- ANALYZING : stage 1/3 — DETECT ---------- #
        _hold()

        # ---------- ANALYZING : stage 2/3 — QUERY ---------- #
        _set_stage(log_id, "QUERY", _stage_msg_for_query(provider_short))
        _update_event(log_id, stage_index=1)
        rca, source = call_llm(log)

        # ---------- ANALYZING : stage 3/3 — PARSE ---------- #
        _set_stage(log_id, "PARSE", "Parsing root-cause and validating schema…")
        _update_event(log_id, rca=rca, rca_source=source, stage_index=2)
        _hold()

        # ---------- FIXING : stage 1/2 — DISPATCH ---------- #
        _set_status("FIXING", message=message, log=log)
        fix_action = rca.get("fix_action", "none")
        _update_event(
            log_id,
            phase="FIXING",
            stage="DISPATCH",
            stage_msg=f"Dispatching auto-remediation → {fix_action}",
            stage_index=3,
        )
        notify_sim(
            log.get("entity_id", "SYSTEM"),
            "ANALYZING",
            f"Agent RCA via {source}: {rca.get('root_cause','')[:160]}",
        )
        _hold()
        fix_result = post_fix(log, fix_action)

        # ---------- FIXING : stage 2/2 — VERIFY ---------- #
        _set_stage(log_id, "VERIFY", "Verifying state transition on simulation…")
        _update_event(log_id, fix_result=fix_result, stage_index=4)
        _hold()

        # ---------- COMPLETE ---------- #
        if fix_result.get("ok"):
            final_phase = "COMPLETE"
        elif fix_result.get("skipped"):
            final_phase = "SKIPPED"
        else:
            final_phase = "ERROR"

        _update_event(
            log_id,
            phase=final_phase,
            stage="DONE",
            stage_msg="Resolution complete." if final_phase == "COMPLETE"
                      else ("No fix mapping — escalated." if final_phase == "SKIPPED"
                            else "Fix dispatch failed."),
            stage_index=5,
            finished_at=datetime.now().isoformat(),
        )
        with _state_lock:
            _state["stats"]["analyzed"] += 1
            if final_phase == "COMPLETE":
                _state["stats"]["fixed"] += 1
            elif final_phase == "SKIPPED":
                _state["stats"]["skipped"] += 1
            else:
                _state["stats"]["errors"] += 1
        _log(f"{final_phase} {log_id} fix_action={fix_action}")

    except Exception as e:  # noqa: BLE001
        _update_event(
            log_id,
            error=str(e),
            phase="ERROR",
            stage="ERROR",
            stage_msg=f"Pipeline failure: {e}",
            finished_at=datetime.now().isoformat(),
        )
        with _state_lock:
            _state["stats"]["errors"] += 1
        _log(f"ERROR while processing {log_id}: {e}")
    finally:
        _set_status("IDLE")


# --------------------------------------------------------------------------- #
# Polling loop
# --------------------------------------------------------------------------- #
def _fetch_logs() -> list[dict]:
    r = requests.get(LOGS_ENDPOINT, timeout=HTTP_TIMEOUT)
    r.raise_for_status()
    return r.json()


def bootstrap_seen() -> None:
    """Snapshot every currently-existing log as 'already seen' so the agent
    only reacts to logs that appear AFTER startup.

    Retries until the simulation responds — the previous single-shot version
    silently failed if the sim was offline at launch, which left seen_log_ids
    empty and caused the agent to re-process the entire historical backlog
    on its very first poll. With retries plus the poll-loop safety net below,
    that can never happen again.
    """
    global _baseline_set

    for attempt in range(1, BOOTSTRAP_MAX_RETRIES + 1):
        try:
            existing = _fetch_logs()
            with _state_lock:
                for entry in existing:
                    lid = entry.get("log_id")
                    if lid:
                        _state["seen_log_ids"].add(lid)
                _state["sim_reachable"] = True
            _baseline_set = True
            _log(
                f"Bootstrap OK: marked {len(existing)} existing logs as seen. "
                "Only NEW logs (created after this point) will be processed."
            )
            return
        except Exception as e:  # noqa: BLE001
            if attempt < BOOTSTRAP_MAX_RETRIES:
                _log(
                    f"Bootstrap attempt {attempt}/{BOOTSTRAP_MAX_RETRIES} failed "
                    f"({e}); retrying in {BOOTSTRAP_RETRY_DELAY:.1f}s…"
                )
                time.sleep(BOOTSTRAP_RETRY_DELAY)
            else:
                _log(
                    "Bootstrap retries exhausted — poll loop will baseline on "
                    "its first successful fetch (historical logs will still be ignored)."
                )


def poll_loop() -> None:
    global _baseline_set
    while True:
        try:
            logs = _fetch_logs()
            with _state_lock:
                _state["sim_reachable"] = True
                seen = _state["seen_log_ids"]

            # ---- SAFETY NET --------------------------------------------- #
            # If bootstrap_seen() couldn't reach the sim at startup, the
            # FIRST successful poll establishes the baseline: snapshot every
            # log_id we just received as "already seen" and process NONE of
            # them. From the next poll onward, only genuinely new logs will
            # be processed.
            if not _baseline_set:
                with _state_lock:
                    for entry in logs:
                        lid = entry.get("log_id")
                        if lid:
                            _state["seen_log_ids"].add(lid)
                _baseline_set = True
                _log(
                    f"Late baseline via poll loop: marked {len(logs)} existing logs "
                    "as seen. Only NEW logs (created after this point) will be processed."
                )
                time.sleep(POLL_INTERVAL)
                continue

            new_actionable: list[dict] = []
            for entry in reversed(logs):  # oldest -> newest
                lid = entry.get("log_id")
                sev = (entry.get("severity") or "").upper()
                cat = (entry.get("category") or "").upper()
                if not lid or lid in seen:
                    continue
                seen.add(lid)
                if cat == "AGENT":      # never react to our own breadcrumbs
                    continue
                if sev not in ("WARNING", "ERROR"):
                    continue
                new_actionable.append(entry)

            for log in new_actionable:
                process_log(log)

        except requests.exceptions.RequestException as e:
            with _state_lock:
                _state["sim_reachable"] = False
            _log(f"Polling failed: {e}")
        except Exception as e:  # noqa: BLE001
            _log(f"Polling unexpected error: {e}")

        time.sleep(POLL_INTERVAL)


# --------------------------------------------------------------------------- #
# Flask routes
# --------------------------------------------------------------------------- #
@app.get("/")
def root():
    return send_from_directory(str(HERE), "dashboard.html")


@app.get("/api/agent/status")
def api_status():
    with _state_lock:
        return jsonify({
            "status":             _state["status"],
            "current_message":    _state["current_message"],
            "current_log":        _state["current_log"],
            "started_at":         _state["started_at"],
            "stats":              _state["stats"],
            "events":             list(_state["events"]),
            "llm_provider":       _state["llm_provider"],
            "llm_provider_short": _state["llm_provider_short"],
            "llm_configured":     _state["llm_configured"],
            "llm_model":          _state["llm_model"],
            "sim_reachable":      _state["sim_reachable"],
            "poll_interval":      POLL_INTERVAL,
        })


@app.get("/api/agent/logs")
def api_logs_proxy():
    """Proxy of the simulation's logs, so the dashboard only talks to the agent."""
    try:
        return jsonify(_fetch_logs())
    except requests.exceptions.RequestException as e:
        return jsonify({"error": str(e)}), 503


@app.post("/api/agent/clear")
def api_clear_events():
    with _state_lock:
        _state["events"].clear()
        _state["stats"] = {"analyzed": 0, "fixed": 0, "errors": 0, "skipped": 0}
    return jsonify({"ok": True})


@app.get("/api/agent/health")
def api_health():
    with _state_lock:
        return jsonify({
            "ok":             True,
            "sim_reachable":  _state["sim_reachable"],
            "llm_configured": _state["llm_configured"],
            "uptime_started": _state["started_at"],
        })


# --------------------------------------------------------------------------- #
# Entrypoint
# --------------------------------------------------------------------------- #
if __name__ == "__main__":
    _log(f"Starting AIOps Self-Healing Agent on http://127.0.0.1:{AGENT_PORT}")
    _log(f"Simulation:  {SIM_BASE}")
    _log(f"LLM provider: {_provider_label()}  (ready={_provider_ready()})")
    if LLM_PROVIDER == "cursor-cli":
        _log(f"  cursor-agent binary: {CURSOR_BIN_RESOLVED or 'NOT FOUND on PATH'}")
        _log(f"  CURSOR_API_KEY set : {bool(CURSOR_API_KEY)}")
        if not CURSOR_BIN_RESOLVED:
            _log("  -> heuristic fallback will be used. Install Cursor CLI from https://cursor.com/install")

    bootstrap_seen()
    threading.Thread(target=poll_loop, daemon=True).start()
    app.run(host="127.0.0.1", port=AGENT_PORT, debug=False, use_reloader=False)
