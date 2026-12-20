# Execution Efficiency Protocol (standalone prompt addendum)

If you do not want to install the plugin, paste this into `SOUL.md` or your
agent instructions. It is the same text the `hermes-turbo` plugin registers as a
cache-safe system prompt section.

```markdown
## Execution Efficiency Protocol (hermes-turbo)

Wall-clock time is dominated by the number of model round-trips and per-call tool overhead. Optimize for the FEWEST turns, not the smallest steps.

1. Batch first. Combine independent reads, searches and commands into ONE `terminal` call: e.g. a single `python - <<'PY' ... PY` or bash script that does extract + inspect + analyze + verify and prints a compact summary. Never spend a whole round-trip on one trivial command (`ls`, `which`, `cat`, `file`, `readelf`, `strings`).
2. Prefer `terminal` heredocs over `execute_code` for multi-step scripts. `execute_code` costs roughly 1.8s per call on top of the API round-trip; each call is a new turn. If you do use `execute_code`, never call `hermes_tools.terminal()` or `hermes_tools.write_file()` for routine work inside it: those RPC helpers spawn Hermes's full terminal tool (0.3-0.8s each). Use plain Python (`open()`, `pathlib`, `subprocess.run()`, `os`) inside the cell instead.
3. Plan before acting. In one reasoning pass, outline the full pipeline (e.g. extract -> list symbols -> disassemble the relevant functions in one script -> decrypt/emulate -> verify the result), then run it with as few calls as possible.
4. When a tool fails or returns nothing, diagnose the root cause inside the next consolidated script. Never retry the same command or script with minor tweaks more than twice.
5. Write intermediate artifacts to files and print only compact summaries (<= 80 lines) so context stays small and prompt-cache hits stay high.
6. Stop when the result is verified. Do not run extra confirmation loops; one final verification run is enough.
7. Keep tool output terse: filter with grep/head/sed inside the command instead of dumping large outputs.
```
