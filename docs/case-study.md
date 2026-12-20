# Case study: Pi vs Hermes on the same RE task

- Date: 2026-12-20
- Task: `"D:\gzxhxzG\w1.rev.plzdebugme.zip" plzdebugme 动态调试是学习逆向必不可少的一部分 :) RE的题目`
- Same API/model: `xxy / deepseek-flash` (OpenAI Responses mode, thinking high)
- Same machine, same extracted binary, same flag `flag{It3_D3bugG_T11me!_le3_play}`

## Result

| Metric | Pi | Hermes | Ratio |
|---|---|---|---|
| Wall time (prompt → final answer) | 11:02:22Z → 11:06:21Z = **3m59s** | 21:06:22 → 21:15:08 = **8m46s** | 2.2× |
| Main assistant API calls | 19 | 39 | 2.05× |
| Avg per-call model time | 12.4s | 11.95s | ~same |
| Sum of model time | 235.3s | 465.9s | +230.6s |
| Output tokens | 15,449 | 50,190 | 3.25× |
| Tool calls | 18 (`bash`) | 38 (27 `execute_code` + 11 `terminal`) | 2.1× |
| Tool time | 3.94s (0.197s/call) | 57.6s | 14.6× |
| Total (API + tools) | 239.2s | 523.5s | matches wall time |

After Hermes delivered its final answer it also fired **11 more LLM calls** in the background:

- `background_review` fork: 9 calls, in 14,859 / out 11,905, cache_read 855,040, 21:15:08 → 21:17:17 (**2m09s**), plus `skills_list` / `skill_view` / 3× `skill_manage`
- `prompt_suggestion`: 1 call, 99,584 cached tokens, 5.1s
- `title_generation`: 1 call, 7,050 input tokens

## Where the 287 seconds went

1. **+20 API round trips (+230s)**. Pi batched work into 18 large bash/Python heredoc steps. Hermes disassembled one function per call (x0r, btea, aes_de, chacha_block…), retried unicorn emulation several times, and grew its context from 29,474 → 98,782 input tokens.
2. **+53.7s tool execution**. `execute_code` cost 1.81s/call average (27 calls = 49.0s). 25 of those 27 cells called `hermes_tools.terminal()` and 24 called `hermes_tools.write_file()`; each `terminal()` RPC spawns Hermes's full terminal tool (0.3–0.8s). Pure-Python cells without those RPCs took only 0.15–0.23s. `terminal` itself cost 0.78s/call.
3. **Per-call API speed is not the problem**: Hermes 11.95s vs Pi 12.4s. Hermes's larger output (50k vs 15k tokens) is what turned individual calls into 20–36s generations (e.g. `out=6514 → 36.1s`, `out=6044 → 35.8s`).

## Root causes in Hermes source

| Mechanism | Location | Evidence |
|---|---|---|
| Background memory/skill review fork after every N turns (default on) | `agent/turn_finalizer.py::_mirror_turn_to_memory` → `agent/background_review.py`; config `auxiliary.background_review.enabled` | 9–10 API calls, 98–129s per fork in both observed sessions |
| Full-context next-prompt prediction after every turn (default on) | `agent/prompt_suggestion.py`; config `display.prompt_suggestions` | `side_question_request ... cache_read=57600 ... latency=5.5s` |
| Auxiliary title generation (default on) | `auxiliary.title_generation` | one call per new session; once retried for 33s |
| Approval classifier uses main model by default | `auxiliary.approval` | 2 calls / 14,411 tokens in install session |
| `execute_code` kernel + `hermes_tools.terminal()` RPC | `tools/code_execution_tool.py`, `tools/code_kernel.py` | 25/27 cells called `terminal()` inside |
| `terminal` overhead on Windows: 0.1s sleep poll + 3 idle polls after exit + bash lookup each call | `terminal_backends/environment_output.py::_drain_fd_windows`, `terminal_backends/local.py::_find_bash` | profile: ~0.3s even for `echo hi` |
| Gateway cold start ~5s; exits after 600s idle | `gateway/run.py::_warm_turn_machinery_sync`, `gateway.unmanaged_idle_exit_seconds` | `import run_agent` cold 6.7s / warm 2.1s; `Turn machinery warmed in 5.0s` |

## Reproduction

```bash
python benchmark/analyze_hermes.py --session local-d67be41104dc
python benchmark/analyze_pi.py --jsonl <pi-session.jsonl> --from 11:02:22 --to 11:06:22
```

## What hermes-turbo changes

- turns off prompt suggestions / background review / title generation / nudge intervals, keeps the gateway alive, pauses curator
- disables the `code_execution` toolset on CLI by default (forces `terminal` heredocs)
- registers an always-on batch-first execution section + per-turn budget/duplicate/error/slow-tool nudges through the plugin hook `transform_tool_result`
- applies two reversible micro-patches: faster Windows pipe drain, cached bash lookup
