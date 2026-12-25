# /codex-pair 使用指导说明

这份说明基于当前版本的 [SKILL.md](./SKILL.md) 与 [codex_run.py](./scripts/codex_run.py) 整理，按「双模式定位 → 日常怎么喊 → 默认规则 → 避坑与手动命令」排列，方便随时查阅。

---

## 1. 核心定位与双模式协作

`/codex-pair` 让 **Antigravity** 与 **本地 Codex CLI** 根据任务性质自动切换两种协作关系，底层统一复用 `codex_run.py` 的零轮询与可靠性护栏：

| 模式 | 适用场景 | 协作关系与方式 | 输出与收口 |
| :--- | :--- | :--- | :--- |
| **委派模式（Delegation）** | 蓝图已定稿的重型编码/机械重构、有测试兜底的修 Bug 闭环、**代码/diff** 独立或对抗式 Review、`--worktree` 并行副线 | Antigravity 负责调研、拆蓝图、验收 diff/测试与合并；Codex 按蓝图定向执行或做高密度代码审计 | 写任务带 `=== GIT DIFF SUMMARY ===`；代码审计用 `--receipt review` 结构化 JSON + 0-token 行号接地预检 |
| **平等协作模式（Peer）** | 联手架构设计、方案权衡、规则/文档共审、独立第二意见 | **防锚定平等对话**：双方各自独立分析（Antigravity 不把草稿结论剧透进 prompt），不锁蓝图、不套代码找 Bug 模板 | 自由 Markdown 输出（不挂 `--receipt`）；遇实质分歧自动补**最多 1 轮** `resume` 交叉质证（无分歧直接跳过），按「共识 / 分歧与权衡 / 建议与待拍板项」双视角汇报 |

> 即使项目**只在 Antigravity 里打开过**（从未在 Codex 桌面端添加项目），也完全可用；仅 `--worktree` 要求目标目录是 Git 仓库（非 Git 目录或跨目录审阅会自动加 `--skip-git-repo-check`）。

---

## 2. 日常高频场景（怎么跟 Antigravity 说）

你不需要背命令，直接在对话里用自然语言提出需求即可，Antigravity 会按规则拼装精简的提示词（用文件路径/行号指针代替大段粘贴上下文）并调度 Codex：

### 场景 A：重型编码 / 机械重构（委派 · 默认单次任务）
- **适用**：方案已经敲定、改动面大但规则明确。
- **话术示例**：
  > 「你先调研并定好接口和改动清单，然后用 `/codex-pair` 让 Codex 按蓝图批量改完，改完你帮我验收 diff 和测试。」

### 场景 B：测试兜底的修 Bug 闭环（委派 · 自动 `resume` 返工）
- **适用**：有明确复现命令或单测套，要求修到全绿且不准削弱断言。
- **话术示例**：
  > 「用 `/codex-pair` 让 Codex 修复这批失败用例，不许放宽断言；如果首轮没全过，直接 `resume` 返工，全部通过后再向我汇报。」

### 场景 C：独立只读 / 对抗式代码 Review（委派 · 结构化 JSON 收据）
- **适用**（仅限代码 diff / 源码实现审计）：
  - **常规 `standard` review**：核对改动是否符合蓝图/规格、有无回归与边界遗漏。
  - **对抗式 `adversarial` review**：假定代码里藏着问题，专门攻击架构假设、异常回滚、权限/输入边界、并发竞态与规格漏洞。
- **机制**：新开只读会话并启用 `--receipt review`（绑定 `schemas/review-receipt.json`），Codex 返回结构化 `receipt.json`，Antigravity 逐条对照源码核验真伪后再汇报。
- **话术示例**：
  > 「用 `/codex-pair` 新开一个 `read-only` 会话，按对抗式 review（adversarial）模式审一下当前分支 diff，重点挑权限边界和异常恢复问题，核验后再告诉我真问题。」

### 场景 D：平等联手讨论 / 架构权衡 / 规则与文档共审（Peer 模式）
- **适用**：联手审阅 `AGENTS.md` / RFC / 技术方案、做开放式架构选型、或者需要第二模型的独立批判视角。
- **机制**（详见 [references/peer.md](./references/peer.md)）：
  1. **防锚定独立分析**：Antigravity 先形成自己的判断但不塞进 Codex 的 prompt，只传原始目标、约束和文件路径指针，让 Codex 独立发挥。
  2. **自由文本传输**：走 `codex_run.py start --mode read-only`（**不挂 `--receipt`**），保留零轮询与防刷屏保护，但不受代码缺陷表束缚。
  3. **自动交叉质证（最多 1 轮）**：若双方独立结论一致或互补，直接汇总；若存在实质分歧，自动 `resume` 1 轮交换反驳意见（避免礼貌妥协）。
  4. **事实核查 + 双视角汇总**：核实所有文件/事实引用后，明确呈现**共识**、**真实分歧与各自理由**、以及**待你拍板的选项**。
- **话术示例**：
  > 「你和 Codex 一起联手审阅一下这两份全局 `AGENTS.md`（或这份架构 RFC），各自独立看，有分歧就碰撞一轮，然后把共识和分歧整理给我拍板。」

### 场景 E：轻量并行 / 隔离试改（`--worktree` · Tier 1 默认模式）
- **适用**：同时跑 1–2 个互不干扰的副线，或不想弄脏主工作区。
- **运行方式**：
  1. `codex_run.py` 在 `~/.gemini/codex-pair-worktrees/<run_name>/<repo>` 托管创建隔离的 detached Git worktree（同时支持 `exec` 与 `app-server` 后端，并发零撞车），**不建额外分支、不自动 commit**，主工作区零污染。
  2. 完成后摘要自动附带 `=== GIT DIFF SUMMARY ===`，Antigravity 直接复核 worktree 的完整 diff 并向你汇报。
  3. 经你确认后，Antigravity 用 `git apply --check` / `git apply --3way` + 拷贝范围内新增文件的方式合回主区并复验。
  4. 确认无误后再用 `git worktree remove` + `git worktree prune` 清理。
- **话术示例**：
  > 「把任务 A 和任务 B 用 `/codex-pair` 的 `--worktree` 并行派给两个 Codex，做完别自动合并，先汇报各自改动，我确认后再合回主工作区。」

### 场景 F：复杂多波次 Spec 自动编排（`--worktree` + DAG · Tier 2 模式）
- **适用**：大型功能/重构存在前后依赖（Wave 2 依赖 Wave 1 的代码），又不想每一步都手动点确认。
- **运行方式（一次前置授权，全程本地自动推进）**：
  1. Antigravity 先把任务拆成 DAG（依赖图），向你**一次性申请授权**建立专属**本地集成分支**（如 `codex/<task>`，绝不直接动 `main`）。
  2. 授权后自动按波次推进：仅并行派发当前无前置阻塞的 frontier 任务 → 核验每个 worktree 基于当前集成分支 `HEAD` → 验收并合并 commit 到本地集成分支 → 自动解锁下一波。
  3. 全部波次完成后，自动跑 **1 次独立 `read-only` review**，将所有问题汇总给 **1 个新会话（或 Antigravity 亲自）** 统一收口修复，并清理临时任务 worktree。
  4. **硬停止边界**：停在已验证的本地集成分支等你审查，**绝不**自动合并 `main`、**绝不** `git push` 或开 PR。
- **话术示例**：
  > 「按这份 spec 走 `/codex-pair` 的 Tier 2 多波次模式：授权你在本地新建 `codex/xxx` 集成分支，按依赖分波并行推进并自动合并提交到该分支，最后做一次独立只读 review 并统一修完，停在本地分支等我验收。」

### 场景 G：长任务运行中纠偏 / 中断（`--backend app-server`，已支持叠加 `--worktree`）
- **适用**：耗时较长、容易跑偏的重任务（无论主工作区还是 `--worktree` 隔离区），希望中途不用等整轮结束就能直接 `steer` 纠偏（可附带 `--image` 截图）或 `interrupt` 优雅中断。
- **机制**：通过 `--backend app-server` 走本地 `codex app-server --stdio`（并建立本地原子控制通道 `run_dir/control/`），运行中随时执行 `status`、`steer` 或 `interrupt`；中断会以退出码 `5` 优雅结束并保留线程与日志以便后续 `resume`。
- **话术示例**：
  > 「用 `/codex-pair` 的 `app-server` 后端加 `--worktree` 让 Codex 做这个模块重构；如果中途我想改方向，直接帮我 `steer` 纠偏。」

### 场景 H：会话分叉（`fork`）与多模态截图输入（`--image`）
- **适用**：
  - **会话分叉 (`fork`)**：在已有线程上下文基础上分叉出新线程尝试备选方案（或分叉到 `--worktree`），不污染原线程，也无需重新读取代码库。
  - **多模态输入 (`--image`)**：将 UI 截图、报错图或设计稿直接附加给 Codex 做界面修复或视觉审查。
- **话术示例**：
  > 「把这张报错截图用 `--image` 附给 `/codex-pair`，从刚才那个线程 `fork` 一个新分支去试方案 B。」

---

## 3. 默认配置与自动化机制速查

| 能力项 | 默认行为 | 如何按需开启 / 调整 |
| :--- | :--- | :--- |
| **执行后端 (`--backend`)** | `exec`（支持 `start`/`resume`/`fork`） | 长任务需要中途纠偏/中断时传 `--backend app-server`（支持 `status`/`steer`/`interrupt`）；两者均支持 wrapper 托管 `--worktree` |
| **结构化输出收据与预检** | 默认自由文本 `report.md`（Peer 模式必用自由文本） | 代码/diff 审计传 `--receipt review`，编码任务可传 `--receipt task` 或 `--output-schema <schema.json>` 按 JSON Schema 校验落盘 `receipt.json`；review 收据还会自动执行 0-token 路径/行号接地预检（输出 `grounding_warnings`） |
| **自动 Diff 摘要** | 写模式与 `--worktree` 任务自动采集 | 完成摘要自动附带 `=== GIT DIFF SUMMARY ===`（含 `tracked`/`untracked` 数量、`git status --short`、`git diff --stat` 与 `HEAD` 漂移检测） |
| **CLI 路径与兼容** | 自动发现（`--codex-bin` → `CODEX_BIN` → `PATH` → `ChatGPT.app` / `Codex.app` 内置 CLI → Homebrew） | 纯 Python 标准库（含 Python 3.9/3.10 的 TOML 解析 fallback），脚本已带 `+x` 可直接执行 |
| **模型 / 配置与图片** | 继承 `~/.codex/config.toml` | 临时覆盖：`--model`、`--effort`、`--profile`、可重复 `-c key=value`；附带图片用可重复 `--image <file>`；确需持久化信任项目内 `.codex` 配置时可显式加 `--trust`（仅 `exec`） |
| **权限模式 (`--mode`)** | `workspace-write`（仅限工作区写入、免交互审批；派发前检查 `git status` 避开脏文件冲突） | 代码审阅与 Peer 协作均用 `read-only`；跨目录/系统级写入需你明确授权后才用 `full-access` |
| **Worktree 托管与审计** | `start`/`fork --worktree` 由 wrapper 统一创建在 `~/.gemini/codex-pair-worktrees/` | 并发路径 100% 确定，启动阶段空失败自动清理；`resume --worktree` 前置拦截；随时用 `worktrees` 审计遗留工作树 |
| **终端实时监控 (`watch`)** | **默认关闭**（不自动弹 Terminal 窗口） | 派发时说「帮我开终端看进度」（加 `--watch-terminal`），或随时手动执行 `watch`（0 token 消耗） |
| **等待与防卡死机制** | 后台异步运行，完成后自动唤醒，**零轮询** | 总墙钟超时默认 6 小时（`--timeout 21600`）；易挂起任务可加 `--idle-timeout <秒>`，连续静默无新事件时自动中止并保留 `thread_id` 与日志 |
| **网络防呆** | 启动前结合 `--profile` 与 `-c` 解析真实 provider 端点做 HTTPS preflight；启动阶段连续 3 次重连失败即快速中止 | 极少数场景可用 `--no-preflight` 跳过 |
| **运行归档与运维** | `~/.gemini/codex-pair-runs/<timestamp>-<job_id>/` | `runs` 查看任务清单与标准化 Token 用量，`worktrees` 审计托管工作树，`prune --days 14 --keep 20` 清理旧归档（自动跳过运行中任务） |
| **汇报风格** | 默认仅汇报改动结果、验收/双视角结论与待确认项，隐藏 `thread_id` / `run_dir` / `meta.json` / worktree 路径等底层调度细节 | 如需查看，直接追问或在报错排查时自动展开 |

---

## 4. 关键铁律与避坑指南

1. **会话隔离原则**
   - `resume` 只用于**同一个任务**的紧凑返工循环（修 Bug 通常 1–3 轮）或 Peer 模式的交叉质证（最多 1 轮）；想试备选方案用 `fork`；换新需求、做独立 review / Peer 协作、或连续 2–3 轮返工仍跑偏时，果断放弃旧 `thread_id` 重开新会话。
2. **遇到桌面端写锁报错（`locked_by_desktop`，退出码 `4`）**
   - 如果你在 ChatGPT/Codex 桌面端正停留在某个线程里，CLI `resume` 会报错 `already has an active writer` 并以退出码 `4` 退出。
   - **解法**：在桌面端切到别的对话（或关闭该窗口），让 Antigravity 重试 `resume` 即可。
3. **Worktree 必知细节**
   - `--worktree` 永远从当前 Git `HEAD` 分叉，**看不到主工作区未提交的改动**。
   - 在已有 worktree 里返工时，**不能**再传 `--worktree`（`codex_run.py` 会直接拦截报错），应省略 `--worktree` 并指定 `--cwd <已有 worktree 路径>`。
   - 清理前可用 `codex_run.py worktrees --existing-only` 盘点所有遗留工作树，清理必须走 `git worktree remove [--force] <path>` + `git worktree prune`，切勿手动 `rm -rf`。

---

## 5. 手动终端常用命令速查

平时由 Antigravity 代劳即可；如果你自己想在终端里临时查看进度、演练参数或清理归档：

```bash
# 1. 随时实时监控最近一次正在跑的 Codex 任务（0 token 消耗，Ctrl+C 退出不影响后台任务）
~/.gemini/config/skills/codex-pair/scripts/codex_run.py watch

# 2. 回放某次历史运行的事件流并立即退出
~/.gemini/config/skills/codex-pair/scripts/codex_run.py watch \
  --run-dir ~/.gemini/codex-pair-runs/<timestamp>-<job_id> --no-follow

# 3. 演练检查最终解析出的 CLI 路径与完整命令（不实际运行、不建归档目录）
~/.gemini/config/skills/codex-pair/scripts/codex_run.py start \
  --cwd /abs/project/path --receipt review --dry-run

# 4. 查看当前运行中/最近一次任务的紧凑状态、任务清单（含 Token 用量）或托管 worktree 状态
~/.gemini/config/skills/codex-pair/scripts/codex_run.py status
~/.gemini/config/skills/codex-pair/scripts/codex_run.py runs --active
~/.gemini/config/skills/codex-pair/scripts/codex_run.py worktrees --existing-only

# 5. 向正在运行的 --backend app-server 任务注入中途纠偏或优雅中断
~/.gemini/config/skills/codex-pair/scripts/codex_run.py steer \
  --message "改用方案 B，不要修改 public API 签名"
~/.gemini/config/skills/codex-pair/scripts/codex_run.py interrupt

# 6. 预览并清理超过 14 天的旧归档（保留最近 20 条，绝不删运行中任务）
~/.gemini/config/skills/codex-pair/scripts/codex_run.py prune --days 14 --keep 20 --dry-run
```

**退出码速查**：
- `0`：正常完成
- `1`：Codex 执行失败、墙钟超时（`timeout`）或静默无事件超时（`idle_timeout`）
- `2`：参数错误、文件不存在或控制命令前置异常
- `3`：网络 preflight 未通过，或启动阶段连续重连失败（快速止损）
- `4`：`locked_by_desktop` — 目标 `thread_id` 正被桌面端占用写锁
- `5`：`interrupted` — 正在运行的 `app-server` 轮次已被 `interrupt` 优雅中断（会话与日志已保留，可继续 `resume`）
