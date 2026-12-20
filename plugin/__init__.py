"""hermes-turbo - execution-efficiency plugin for Hermes Agent.

Works with any model / any API. It does not replace tools or touch provider
requests; it only:

1. Registers a cache-safe system prompt section that tells the model to batch
   independent steps into one consolidated terminal/heredoc call instead of
   spending a full round-trip per trivial command.
2. Appends short, bounded nudges to tool results when the agent is fragmenting
   a turn (many small calls, duplicate calls, repeated failures, heavy use of
   the slow ``execute_code`` kernel).
3. Optionally (strict mode) blocks exact duplicate tool calls.

Configuration (all optional):
  config.yaml:
    hermes_turbo:
      budget: 24
      duplicate_guard: true
      error_guard: true
      slow_tool_guard: true
      system_section: true
      strict_duplicate_block: false
  Environment overrides:
    HERMES_TURBO_BUDGET, HERMES_TURBO_STRICT=1, HERMES_TURBO_DISABLE_SECTION=1
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
from collections import Counter, OrderedDict

__version__ = "0.1.0"

SECTION_ID = "hermes-turbo.execution-discipline"

SECTION_TEXT = """## Execution Efficiency Protocol (hermes-turbo)

Wall-clock time is dominated by the number of model round-trips and per-call tool overhead. Optimize for the FEWEST turns, not the smallest steps.

1. Batch first. Combine independent reads, searches and commands into ONE `terminal` call: e.g. a single `python - <<'PY' ... PY` or bash script that does extract + inspect + analyze + verify and prints a compact summary. Never spend a whole round-trip on one trivial command (`ls`, `which`, `cat`, `file`, `readelf`, `strings`).
2. Prefer `terminal` heredocs over `execute_code` for multi-step scripts. `execute_code` costs roughly 1.8s per call on top of the API round-trip; each call is a new turn. If you do use `execute_code`, never call `hermes_tools.terminal()` or `hermes_tools.write_file()` for routine work inside it: those RPC helpers spawn Hermes's full terminal tool (0.3-0.8s each). Use plain Python (`open()`, `pathlib`, `subprocess.run()`, `os`) inside the cell instead.
3. Plan before acting. In one reasoning pass, outline the full pipeline (e.g. extract -> list symbols -> disassemble the relevant functions in one script -> decrypt/emulate -> verify the result), then run it with as few calls as possible.
4. When a tool fails or returns nothing, diagnose the root cause inside the next consolidated script. Never retry the same command or script with minor tweaks more than twice.
5. Write intermediate artifacts to files and print only compact summaries (<= 80 lines) so context stays small and prompt-cache hits stay high.
6. Stop when the result is verified. Do not run extra confirmation loops; one final verification run is enough.
7. Keep tool output terse: filter with grep/head/sed inside the command instead of dumping large outputs.
"""

_DEFAULTS = {
    "budget": 24,
    "duplicate_guard": True,
    "error_guard": True,
    "slow_tool_guard": True,
    "system_section": True,
    "strict_duplicate_block": False,
    "max_tracked_turns": 256,
}

_LOCK = threading.Lock()
_STATE: "OrderedDict[str, dict]" = OrderedDict()
_CFG = dict(_DEFAULTS)
_REGISTERED = False


def _load_settings() -> dict:
    cfg = dict(_DEFAULTS)
    try:
        from hermes_cli.config import load_config_readonly

        raw = (load_config_readonly() or {}).get("hermes_turbo") or {}
        if isinstance(raw, dict):
            cfg.update({k: v for k, v in raw.items() if k in _DEFAULTS})
    except Exception:
        pass
    env_budget = os.environ.get("HERMES_TURBO_BUDGET", "").strip()
    if env_budget.isdigit() and int(env_budget) > 0:
        cfg["budget"] = int(env_budget)
    if os.environ.get("HERMES_TURBO_STRICT", "").strip().lower() in ("1", "true", "yes", "on"):
        cfg["strict_duplicate_block"] = True
    if os.environ.get("HERMES_TURBO_DISABLE_SECTION", "").strip().lower() in ("1", "true", "yes", "on"):
        cfg["system_section"] = False
    return cfg


def _as_bool(value, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in ("1", "true", "yes", "on")
    return default if value is None else bool(value)


def _turn_key(kwargs: dict) -> str:
    conv = kwargs.get("conversation_id") or kwargs.get("session_id") or "?"
    turn = kwargs.get("turn_id") or "?"
    return f"{conv}|{turn}"


def _fresh_state() -> dict:
    return {
        "calls": 0,
        "per_tool": Counter(),
        "seen": set(),
        "pre_seen": set(),
        "error_streak": 0,
        "last_nudge_call": 0,
        "last_exec_nudge": 0,
        "duplicates": 0,
    }


def _state_for(key: str, max_turns: int) -> dict:
    state = _STATE.get(key)
    if state is None:
        state = _fresh_state()
        _STATE[key] = state
        _STATE.move_to_end(key)
        while len(_STATE) > max_turns:
            _STATE.popitem(last=False)
    return state


def _args_fingerprint(tool_name: str, args) -> str:
    try:
        blob = json.dumps(args, sort_keys=True, ensure_ascii=False, default=str)
    except Exception:
        blob = str(args)
    return hashlib.sha256(f"{tool_name}\0{blob}".encode("utf-8", "replace")).hexdigest()


def _append_nudge(result, nudge: str) -> str:
    if isinstance(result, str):
        base = result
    else:
        try:
            base = json.dumps(result, ensure_ascii=False, default=str)
        except Exception:
            base = str(result)
    if nudge in base:
        return base
    sep = "" if base.endswith("\n") or not base else "\n"
    return f"{base}{sep}\n[hermes-turbo] {nudge}"


def _nudges_for(state: dict, tool_name: str, kwargs: dict, cfg: dict) -> list:
    nudges = []
    calls = state["calls"]
    budget = int(cfg["budget"])

    if _as_bool(cfg.get("error_guard", True), True):
        status = str(kwargs.get("status") or "").lower()
        failed = status in ("error", "failed", "failure") or bool(kwargs.get("error_type")) or bool(kwargs.get("error_message"))
        if failed:
            state["error_streak"] += 1
        else:
            state["error_streak"] = 0
        if state["error_streak"] >= 2:
            nudges.append(
                f"{state['error_streak']} consecutive tool failures. Stop retrying; diagnose the root cause and "
                "write ONE corrected consolidated script instead."
            )

    if _as_bool(cfg.get("slow_tool_guard", True), True) and tool_name == "execute_code":
        n = state["per_tool"]["execute_code"]
        if n >= 3 and (state["last_exec_nudge"] == 0 or n - state["last_exec_nudge"] >= 4):
            state["last_exec_nudge"] = n
            nudges.append(
                f"execute_code used {n}x (~1.8s overhead each). Prefer ONE terminal heredoc "
                "(python - <<'PY' ... PY) for the remaining multi-step work."
            )

    # Budget checkpoints: at 8, 14, budget, then every 6 calls over budget.
    checkpoints = {8, 14, budget}
    over = calls - budget
    if over > 0 and over % 6 == 0:
        checkpoints.add(calls)
    if calls in checkpoints:
        if calls < budget:
            nudges.append(
                f"efficiency checkpoint: {calls}/{budget} tool calls this turn. Batch the remaining independent "
                "steps into ONE consolidated terminal/heredoc call; avoid single-command round-trips."
            )
        elif calls == budget:
            nudges.append(
                f"tool budget reached ({budget}). Do not start new exploration; run at most one consolidated "
                "verification and deliver the final answer."
            )
        else:
            nudges.append(
                f"over tool budget ({calls}/{budget}). Finish now with the best available evidence."
            )
        state["last_nudge_call"] = calls
    return nudges


def _observe(kwargs: dict, *, result=None):
    """Update per-turn state; return (nudges, duplicate_bool)."""
    cfg = _CFG
    tool_name = str(kwargs.get("tool_name") or "?")
    args = kwargs.get("args")
    key = _turn_key(kwargs)
    fp = _args_fingerprint(tool_name, args)
    with _LOCK:
        state = _state_for(key, int(cfg.get("max_tracked_turns", 256)))
        state["calls"] += 1
        state["per_tool"][tool_name] += 1
        duplicate = fp in state["seen"]
        state["seen"].add(fp)
        nudges = []
        if duplicate:
            state["duplicates"] += 1
            if _as_bool(cfg.get("duplicate_guard", True), True):
                nudges.append(
                    "duplicate tool call detected (same tool + same arguments). Do not repeat it; "
                    "change the approach or answer with what you have."
                )
        nudges.extend(_nudges_for(state, tool_name, kwargs, cfg))
        return nudges, duplicate


def on_transform_tool_result(result=None, **kwargs):
    """transform_tool_result hook: append short efficiency nudges to the model-visible result."""
    try:
        nudges, _dup = _observe(kwargs, result=result)
        if not nudges:
            return None
        return _append_nudge(result, " ".join(nudges))
    except Exception:
        return None


def on_pre_tool_call(**kwargs):
    """pre_tool_call hook: strict mode optionally blocks exact duplicate calls."""
    try:
        if not _as_bool(_CFG.get("strict_duplicate_block", False), False):
            return None
        tool_name = str(kwargs.get("tool_name") or "?")
        key = _turn_key(kwargs)
        fp = _args_fingerprint(tool_name, kwargs.get("args"))
        with _LOCK:
            state = _state_for(key, int(_CFG.get("max_tracked_turns", 256)))
            if fp in state["pre_seen"]:
                return {
                    "action": "block",
                    "message": "hermes-turbo strict mode: identical tool call already executed this turn. "
                    "Change the approach instead of repeating it.",
                }
            state["pre_seen"].add(fp)
        return None
    except Exception:
        return None


def reset_state():
    """Test helper: clear per-turn tracking."""
    with _LOCK:
        _STATE.clear()


def register(ctx):
    global _CFG, _REGISTERED
    _CFG = _load_settings()
    _REGISTERED = True

    if _as_bool(_CFG.get("system_section", True), True):
        ctx.register_system_prompt_section(
            SECTION_ID,
            SECTION_TEXT,
            position="after_memory",
            max_chars=3500,
        )

    ctx.register_hook("pre_tool_call", on_pre_tool_call)
    ctx.register_hook("transform_tool_result", on_transform_tool_result)
