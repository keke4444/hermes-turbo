# hermes-turbo

**让 Hermes Agent 在不换模型、不换 API 的前提下快 2 倍以上。**

Hermes Agent 慢，很多时候不是 API 慢，也不是 prompt 太长，而是 agent 底层的行为模式在放大每一次任务的成本：

- 每回合结束还会偷偷发 **1 次 `prompt_suggestion`**（带完整上下文猜你下一句）+ 定期 **`background_review` fork**（实测一次 fork 连发 9~10 次 API）+ `title_generation` + `approval` 分类器 + `curator`；
- 工具循环是**一次工具调用 = 一轮 API 往返**，模型在 Hermes 的提示词/工具面下更爱碎步试探；
- `execute_code` 每次调用平均 **1.81s**（27 次 = 49s），因为 25/27 个 cell 内部又调用了 `hermes_tools.terminal()`，走回 Hermes 完整的 terminal 工具链；
- `terminal` 每次平均 **0.78s**（Windows 下输出 drain 轮询 `sleep(0.1)` + 退出后固定等 3 个 poll + 每次重新查 bash 路径）；
- gateway 空闲 600s 自动退出，下次再付 **~5s 冷启动**（`import run_agent` 冷 6.7s / 热 2.1s + 物化 20 个工具 schema）。

`hermes-turbo` 是一个 **配置 + 原生插件 + 可逆运行时微补丁** 的组合包，针对上面每一条做修复，全部可一键撤销。

---

## 实测对比：同一道 RE 题（`w1.rev.plzdebugme.zip`）

同一 API（xxy / deepseek-flash）、同一题目、几乎同一环境：

| 指标 | Pi | Hermes（修复前） |
|---|---|---|
| 答题耗时（发题 → 最终答案） | **3m59s** | **8m46s**（2.2×） |
| 主对话 API 调用次数 | 19 | **39** |
| 单次 API 平均耗时 | 12.4s | 11.95s（几乎一样） |
| API 总耗时 | 235.3s | **465.9s** |
| 输出 token | 15,449 | **50,190**（3.25×） |
| 工具调用 / 总耗时 | 18 次 bash / **3.9s** | **38 次 / 57.6s**（14.6×） |
| 其中 `execute_code` | — | 27 次 × 1.81s = **49.0s** |
| 其中 `terminal` | — | 11 次 × 0.78s = 8.6s |
| 答完后额外后台请求 | 0 | **11 次**（bg-review 9 次跑了 2m09s + prompt_suggestion 1 + title 1） |

总账完全对得上：Pi `235.3 + 3.9 = 239.2s ≈ 3m59s`；Hermes `465.9 + 57.6 = 523.5s ≈ 8m46s`。

> 单次 API 速度几乎一致，说明问题不在 API；差距来自 **2 倍的往返次数 + 3.25 倍的输出 token + 14.6 倍的工具体验开销 + 隐藏后台请求**。
> 复现脚本见 `benchmark/analyze_hermes.py` 与 `benchmark/analyze_pi.py`，完整分析见 `docs/case-study.md`。

---

## hermes-turbo 做了什么

| 问题 | 修复 | 由谁完成 |
|---|---|---|
| 每回合 `prompt_suggestion` 全上下文请求 | `display.prompt_suggestions: false` | `apply.py` 写 config |
| 每 10 轮 `background_review` fork（9~10 次 API） | `auxiliary.background_review.enabled: false` | `apply.py` 写 config |
| 新会话 `title_generation` 请求 | `auxiliary.title_generation.enabled: false` | `apply.py` 写 config |
| memory / skill 复盘触发 | `memory.nudge_interval: 0`、`agent.skills.creation_nudge_interval: 0` | `apply.py` 写 config |
| gateway 空闲 10 分钟退出 → 每次冷启动 5s | `gateway.unmanaged_idle_exit_seconds: 0`（常驻） | `apply.py` 写 config |
| 后台技能维护 curator | `hermes curator pause` | `apply.py` |
| 模型碎步调用、一轮只跑一条命令 | 插件注册 cache-safe 系统提示段 **Execution Efficiency Protocol**（批量优先、合并 heredoc、先规划后执行、失败不重试两次、及时收尾） | `plugin/` |
| 工具调用超过预算还在磨 | `transform_tool_result` 在 8 / 14 / budget / 超预算时把短提示附在工具结果尾部；重复调用、连续失败、`execute_code` 连用 3 次也会提醒 | `plugin/` |
| `execute_code` 每次 1.8s | 默认禁用 `code_execution` 工具集（CLI），强制用 `terminal` heredoc；若保留，提示段要求 cell 内用原生 Python 而不是 `hermes_tools.terminal()`/`write_file()` | `apply.py` + 插件提示 |
| Windows terminal 输出 drain 固定 sleep 0.1s×3 + 每次查 bash | 可逆微补丁：drain 轮询 0.1s→0.01s、退出后 3→2 次；缓存 `_find_bash()` 结果 | `apply.py --no-runtime-patch` 可跳过 |
| 150 轮上限放任它磨 60+ 轮 | `agent.max_turns: 60`（`--max-turns` 可调） | `apply.py` 写 config |

所有改动都有备份，`python apply.py --uninstall` 一键还原。

---

## 安装

要求：已安装 Hermes Agent（`hermes` 命令可用），Python 3.8+。

```bash
git clone https://github.com/<you>/hermes-turbo.git
cd hermes-turbo
python apply.py --dry-run     # 先看会改什么
python apply.py               # 应用
```

Windows 下如果 `hermes` 不在 PATH 里：

```powershell
python apply.py --hermes "$env:LOCALAPPDATA\hermes\bin\hermes.exe"
```

常用参数：

| 参数 | 作用 |
|---|---|
| `--dry-run` | 只打印计划，不修改任何文件 |
| `--max-turns N` | 设置 `agent.max_turns`（默认 60；0 表示不改） |
| `--keep-code-execution` | 保留 `execute_code` 工具集（不推荐） |
| `--keep-curator` | 不暂停 curator |
| `--no-runtime-patch` | 不应用 terminal/bash 微补丁 |
| `--home PATH` / `--install-dir PATH` | 手动指定 HERMES_HOME / Hermes 源码目录 |
| `--uninstall` | 恢复 config 备份、移除插件、恢复被补丁的源码、恢复工具集和 curator |

安装完 **重启 Hermes / 开一个新会话** 生效（gateway 进程需要重新加载插件和配置）。

### 手动安装（不想跑脚本时）

1. 把 `plugin/` 复制到 `<HERMES_HOME>/plugins/hermes-turbo/`，然后 `hermes plugins enable hermes-turbo`。
2. `hermes config set display.prompt_suggestions false`
3. `hermes config set auxiliary.background_review.enabled false`
4. `hermes config set auxiliary.title_generation.enabled false`
5. `hermes config set memory.nudge_interval 0`
6. `hermes config set agent.skills.creation_nudge_interval 0`
7. `hermes config set gateway.unmanaged_idle_exit_seconds 0`
8. `hermes tools disable code_execution --platform cli`
9. `hermes curator pause`

---

## 验证

```bash
hermes prompt-size          # 看 system prompt / 工具 schema 占用
hermes tools --summary      # CLI 工具列表里不应再有 Code Execution
hermes plugins list         # 应显示 hermes-turbo enabled
hermes curator status       # 应为 paused
```

跑完一个任务后，在 `~/.hermes/state.db`（Windows：`%LOCALAPPDATA%\hermes\state.db`）的 `session_model_usage` 表里按 `task` 分组查看，应该只剩主任务，`prompt_suggestion` / `background_review` / `title_generation` 不再出现；`agent.log` 里也不再出现 `bg-review` / `side_question_request`。

复现对比分析：

```bash
python benchmark/analyze_hermes.py --latest
python benchmark/analyze_pi.py --jsonl <pi-session.jsonl> --from 11:02:22 --to 11:06:22
```

---

## 第二次实测：题测2「采一朵花，送给艾达（1）」（三次同时计时）

同一 prompt、同一 zip（`w2.rev.flower-for-ada-1.zip`）、同时启动（启动时间差 3ms）、各自独立目录。三轮结果（同一 API/模型，单次波动很大）：

| 轮次 | Pi 耗时 | Hermes 耗时 | Pi API 次数 / 输出 token | Hermes API 次数 / 输出 token | Hermes 工具耗时 |
|---|---|---|---|---|---|
| v0.1 | 212.2s | 248.7s | 25 / 18,192 | 33 / 17,047 | 17.4s |
| v0.2 | 282.2s | 465.3s | 32 / 18,467 | 26 / 57,909 | 13.8s |
| v0.3 | 147.6s | 294.7s | 18 / 8,561 | 26 / 19,322 | 11.2s |
| 平均 | **214.0s** | **336.2s** | 25 / 15,073 | 28.3 / 31,426 | 14.1s |

- v0.1：Hermes 差距从修复前 +120% 缩到 +17%；隐藏后台请求为 0，`execute_code` 为 0。
- v0.2：新增 anti-probe/命令形状检测后，调用次数降到 26、工具耗时降到 13.8s，但模型改为内联写超长脚本/unicorn 模拟，单轮输出 token 暴涨到 57,909（单次 40s），总耗时反而变慢——说明**输出 token 是新的主要变量**。
- v0.3：新增 `post_api_request` 输出膨胀守卫 + 收紧 anti-probe 措辞后，输出 token 回落到 19,322，工具耗时 11.2s，API 调用 26 次；本轮 Pi 只用 18 次调用（147.6s），单轮波动明显，需多次取平均。

两轮都解出同一 flag：`flag{Junk_C0d3s_4Re_345y_t0_rEc0gn1Ze!!}`。

### v0.2 追加优化

- 插件新增 **anti-probe 检测**：连续 3 次「小 python heredoc / `-c` 探测脚本 + 短输出」时，提示模型停止逐地址试探，一次性 dump sections/imports/strings+xrefs/反汇编到文件再分析；同形状命令重复 4/8/12 次也会提示合并循环。
- 预算收紧：默认 `budget=20`，检查点 6/10/14/20，超预算每 5 次提示；到预算时改为硬停措辞。
- terminal 微补丁 v2：Windows drain 轮询 `0.1s→0.01s→0.005s`，`_find_bash` + `_user_tools_first` PATH 组合结果缓存。
- 本机 `LocalEnvironment.execute("echo hi")`：**0.284s → 0.190s → 0.162s**。

## 第三次实测：两个方向一次给（reverse + crypto，新 API opencode-go / deepseek-v4.1-flash，thinking high，1M 上下文）

同一 prompt 同时包含两道题，同时启动（时间差 4ms），各自独立目录：

| 指标 | Pi | Hermes (hermes-turbo v0.2) |
|---|---|---|
| 总耗时 | **1940.1s（32m20s）** | **716.6s（11m57s）** |
| 主 API 调用 | 128（127 bash） | 54 |
| 单次 API 平均 | 10.03s | 9.27s |
| 输出 token | 127,717 | 47,437 |
| 工具耗时 | 654.6s | 194.0s（terminal 41 次 177.9s / web_search 9 次 15.7s / read_file 1 次） |
| 额外后台请求 | 0 | 0 |
| 结果 | crypto ✅，reverse ❌（提交平台返回 incorrect） | crypto ✅，reverse ✅（均提交平台验证 correct） |

两道题：`veryez_xor`（reverse，难度 3）与 `01 欢迎来到密文大陆`（crypto，难度 1）。Hermes 给出的
`flag{beichu_a7e3_d9f1_c2b8_47a6}` 与 `flag{h3x_w31c0me_bdf64294}` 均被平台判定正确；Pi 给出的 crypto flag 正确，reverse flag `flag{very_ez_xor_is_easy_0006ce}` 被平台判定错误。

## 本机实测效果（Windows 11 + Hermes 2026.9.24）

- `terminal_backends.local.LocalEnvironment.execute("echo hi")`：**0.28–0.29s → 0.187–0.191s**（drain 轮询 0.1s→0.01s、退出后 idle poll 3→2、缓存 `_find_bash`）
- gateway 预热：`Turn machinery warmed in 5.0s (20 tool schema(s))` → **`1.0s (19 tool schema(s))`**
- 工具 schema：36,410 B → **33,384 B**（`code_execution` 工具集已禁用，`execute_code` 从工具面移除）
- 新会话日志：`Session plugin prompt section: id=hermes-turbo.execution-discipline plugin=hermes-turbo chars=1760`（插件提示段已注入）
- 新会话 `session_model_usage`：只有 `main` 1 次调用，**没有** `prompt_suggestion` / `background_review` / `title_generation`
- `hermes -z "Reply with exactly the two letters OK"` 实测返回 `OK`，退出码 0
- `hermes plugins validate plugin/`：全部通过（含 isolation / security scan）

## 仓库结构

```text
hermes-turbo/
├── apply.py                     # 一键安装/卸载（stdlib only）
├── plugin/                      # Hermes 原生插件
│   ├── plugin.yaml
│   └── __init__.py              # 系统提示段 + transform_tool_result 提示 + 可选严格模式
├── benchmark/
│   ├── analyze_hermes.py        # 解析 state.db + agent.log
│   └── analyze_pi.py            # 解析 Pi jsonl 会话
├── docs/
│   └── case-study.md            # Pi vs Hermes 完整案例与源码定位
├── prompt/
│   └── soul-addendum.md         # 只用提示词、不装插件时的替代片段
├── tests/
│   └── test_plugin.py           # python -m unittest discover -s tests
├── LICENSE
└── README.md
```

---

## 设计原则与限制

- **不改模型、不改 API、不代理流量**：只通过 Hermes 官方支持的 config 项、插件 hook、工具集开关做修复。
- **提示是“软预算”**：`transform_tool_result` 只在工具结果尾部追加几十个 token 的提醒，不会让主提示词失效；如要硬拦截重复调用，可设 `hermes_turbo.strict_duplicate_block: true`（或环境变量 `HERMES_TURBO_STRICT=1`）。
- **运行时微补丁可逆**：只改两处（`terminal_backends/environment_output.py` 的 Windows drain 轮询、`terminal_backends/local.py` 的 `_find_bash` 缓存），原文件备份为 `*.hermes-turbo.bak`；`hermes update` 后重新跑一次 `python apply.py` 即可。
- **execute_code 禁用是可选项**：若你的工作流依赖持久 Python kernel，用 `--keep-code-execution`，插件提示会要求 cell 内避免 `hermes_tools.terminal()/write_file()` 以把 1.8s/call 降回 ~0.2s/call。
- 效果取决于模型是否遵循提示；插件提供的是确定性提醒和边界，不改变模型能力本身。

---

## Roadmap

- [ ] 把 terminal drain 修复提 PR 给 Hermes 上游（`environment_output.py` + `_find_bash` cache）
- [ ] 插件增加按任务统计：API 次数 / 工具耗时 / 重复调用率，任务结束时写一份本地 `turbo-report.json`
- [ ] 支持 `pre_background_review` 返回 block 的版本检测（配置关闭之外的第二道保险）
- [ ] 针对 Linux/macOS 的 terminal 轮询开销做同样分析

## License

MIT
