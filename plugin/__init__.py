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
import re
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
5. Write intermediate artifacts to files and print only compact summaries (<= 80 lines) so context stays small and prompt-cache hits stay high. Keep every tool-call script compact: write a reusable script to a file ONCE, then call it with different arguments; never paste long scripts or raw disassembly into the reply.
6. Stop when the result is verified. Do not run extra confirmation loops; one final verification run is enough.
7. Keep tool output terse: filter with grep/head/sed inside the command instead of dumping large outputs.
8. Prefer one static-analysis script over an emulator (unicorn/qemu) unless static analysis is proven insufficient.
"""

_DEFAULTS = {
    "budget": 20,
    "duplicate_guard": True,
    "error_guard": True,
    "slow_tool_guard": True,
    "probe_guard": True,
    "bloat_guard": True,
    "system_section": True,
    "strict_duplicate_block": False,
    "max_tracked_turns": 256,
}

_LOCK = threading.Lock()
_STATE: "OrderedDict[str, dict]" = OrderedDict()
_LAST_OUT: "OrderedDict[str, int]" = OrderedDict()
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


def _usage_output_tokens(usage) -> int:
    if not isinstance(usage, dict):
        return 0
    for key in ("output_tokens", "completion_tokens", "output", "outputTokens"):
        v = usage.get(key)
        if isinstance(v, (int, float)) and v > 0:
            return int(v)
    return 0


def on_post_api_request(**kwargs):
    """Observer hook: remember how many output tokens the last model reply generated."""
    try:
        usage = kwargs.get("usage")
        out = _usage_output_tokens(usage)
        if not out:
            out = int(kwargs.get("assistant_content_chars") or 0) // 4
        turn = kwargs.get("turn_id") or "?"
        for sid in (kwargs.get("session_id"), kwargs.get("conversation_id")):
            if not sid:
                continue
            key = f"{sid}|{turn}"
            with _LOCK:
                _LAST_OUT[key] = out
                _LAST_OUT.move_to_end(key)
                while len(_LAST_OUT) > 512:
                    _LAST_OUT.popitem(last=False)
    except Exception:
        return None
    return None


def _last_out_for(kwargs: dict) -> int:
    turn = kwargs.get("turn_id") or "?"
    for sid in (kwargs.get("conversation_id"), kwargs.get("session_id")):
        if not sid:
            continue
        v = _LAST_OUT.get(f"{sid}|{turn}")
        if v:
            return v
    return 0


def _fresh_state() -> dict:
    return {
        "calls": 0,
        "per_tool": Counter(),
        "seen": set(),
        "pre_seen": set(),
        "error_streak": 0,
        "probe_streak": 0,
        "last_probe_nudge": 0,
        "cmd_shapes": Counter(),
        "shape_nudged": set(),
        "last_nudge_call": 0,
        "last_exec_nudge": 0,
        "last_bloat_nudge": 0,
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


def _nudges_for(state: dict, tool_name: str, kwargs: dict, cfg: dict, result=None) -> list:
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

    if _as_bool(cfg.get("probe_guard", True), True) and tool_name == "terminal":
        args = kwargs.get("args")
        cmd = str((args or {}).get("command", "")) if isinstance(args, dict) else ""
        res_text = result if isinstance(result, str) else json.dumps(result, ensure_ascii=False, default=str)
        is_probe = (
            ("python" in cmd.lower() and ("<<" in cmd or " -c " in cmd))
            and len(cmd) < 700
            and len(res_text or "") < 1800
        )
        if is_probe:
            state["probe_streak"] += 1
        elif len(cmd) >= 300 or len(res_text or "") >= 1800:
            state["probe_streak"] = 0
        if state["probe_streak"] >= 3 and state["probe_streak"] - state["last_probe_nudge"] >= 3:
            state["last_probe_nudge"] = state["probe_streak"]
            nudges.append(
                f"you have run {state['probe_streak']} small probe scripts in a row (each is a full API round-trip). "
                "Stop probing one offset/address at a time: write ONE reusable script file and call it with "
                "different arguments, or do a single compact scan; print at most 40 lines of results."
            )
        shape = re.sub(r"\s+", " ", cmd.strip())[:48]
        if shape and len(cmd) > 20:
            state["cmd_shapes"][shape] += 1
            n_shape = state["cmd_shapes"][shape]
            if n_shape in (4, 8, 12) and shape not in state["shape_nudged"]:
                state["shape_nudged"].add(shape)
                nudges.append(
                    f"the same command shape was repeated {n_shape} times this turn. Consolidate the loop into "
                    "ONE script that computes the complete result in a single run."
                )

    # Output-bloat guard: the model emitted a huge reply (long reasoning / pasted script).
    if _as_bool(cfg.get("bloat_guard", True), True):
        last_out = _last_out_for(kwargs)
        if last_out >= 1500 and (state["last_bloat_nudge"] == 0 or calls - state["last_bloat_nudge"] >= 2):
            state["last_bloat_nudge"] = calls
            est = int(last_out / 90) + 1
            nudges.append(
                f"your previous reply emitted {last_out} output tokens (~{est}s of generation). Keep replies compact: "
                "never paste long scripts or disassembly into the reply; write a script file once with a short "
                "command, reuse it with arguments, and print <=40 lines."
            )

    # Budget checkpoints: at 6, 10, 14, budget, then every 5 calls over budget.
    checkpoints = {6, 10, 14, budget}
    over = calls - budget
    if over > 0 and over % 5 == 0:
        checkpoints.add(calls)
    if calls in checkpoints:
        if calls < budget:
            nudges.append(
                f"efficiency checkpoint: {calls}/{budget} tool calls this turn. Batch the remaining independent "
                "steps into ONE consolidated terminal/heredoc call; avoid single-command round-trips."
            )
        elif calls == budget:
            nudges.append(
                f"tool budget reached ({budget}). Hard stop on exploration: run at most ONE consolidated "
                "verification and deliver the final answer now."
            )
        else:
            nudges.append(
                f"over tool budget ({calls}/{budget}). Deliver the final answer now with the best available evidence."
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
        nudges.extend(_nudges_for(state, tool_name, kwargs, cfg, result=result))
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
        _LAST_OUT.clear()


def register(ctx):
    global _CFG, _REGISTERED
    _CFG = _load_settings()
    _REGISTERED = True

    if _as_bool(_CFG.get("system_section", True), True):
        ctx.register_system_prompt_section(
            SECTION_ID,
            SECTION_TEXT,
            position="after_memory",
            max_chars=3800,
        )

    ctx.register_hook("pre_tool_call", on_pre_tool_call)
    ctx.register_hook("transform_tool_result", on_transform_tool_result)
    ctx.register_hook("post_api_request", on_post_api_request)
