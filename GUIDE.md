# /codex-worker 使用指导说明

这份说明基于当前最终版本的 [SKILL.md](./SKILL.md) 与 [codex_run.py](./scripts/codex_run.py) 整理，按「怎么分工 → 日常怎么喊 → 默认规则 → 避坑与手动命令」排列，方便随时查阅。

---

## 1. 核心定位与分工

`/codex-worker` 的设计原则是**把 Antigravity 额度用在思考和统筹，把 Codex 额度花在刀刃上**：

| 角色 | 负责的事情 | 不该交给它的事情 |
| :--- | :--- | :--- |
| **Antigravity（主帅 / 架构师）** | 代码库调研、拆解蓝图/规格、小改动与探索性修改、验收 diff/测试、合并与清理 worktree、向你汇报 | — |
| **Codex CLI（定向执行 / 独立审查）** | 蓝图已定稿的重型编码/机械重构、有明确测试兜底的修 Bug 闭环、独立 `read-only` Code Review、`--worktree` 并行副线 | 开放式项目摸底、需求模糊的试探性修改、常规分支合并 |

> 即使项目**只在 Antigravity 里打开过**（从未在 Codex 桌面端添加项目），也完全可用；仅 `--worktree` 要求目标目录是 Git 仓库（非 Git 目录会自动加 `--skip-git-repo-check`）。

---

## 2. 日常 5 大高频场景（怎么跟 Antigravity 说）

你不需要背命令，直接在对话里用自然语言提出需求即可，Antigravity 会按规则拼装精简的提示词（用文件路径/行号指针代替大段粘贴上下文）并调度 Codex：

### 场景 A：重型编码 / 机械重构（默认单次任务）
- **适用**：方案已经敲定、改动面大但规则明确。
- **话术示例**：
  > 「你先调研并定好接口和改动清单，然后用 `/codex-worker` 让 Codex 按蓝图批量改完，改完你帮我验收 diff 和测试。」

### 场景 B：测试兜底的修 Bug 闭环（自动 `resume` 返工）
- **适用**：有明确复现命令或单测套，要求修到全绿且不准削弱断言。
- **话术示例**：
  > 「用 `/codex-worker` 派 Codex 修复这批失败用例，不许放宽断言；如果首轮没全过，直接 `resume` 返工，验收通过后再在桌面端打开会话。」

### 场景 C：独立只读 Code Review（防自我确认偏见）
- **适用**：写完大改动后，让另一套模型挑边界条件、竞态、空值或与需求不符之处。
- **话术示例**：
  > 「用 `/codex-worker` 新开一个 `read-only` 会话，让 Codex 独立 review 当前改动，不要复用刚才写代码的线程。」

### 场景 D：轻量并行 / 隔离试改（`--worktree` · Tier 1 默认模式）
- **适用**：同时跑 1–2 个互不干扰的副线，或不想弄脏主工作区。
- **运行方式**：
  1. Codex 在 `~/.codex/worktrees/<id>/<repo>` 中隔离修改，**不建额外分支、不自动 commit**，主工作区零污染。
  2. 完成后 Antigravity 直接检查 worktree 的 `git status` / `git diff` 并向你汇报。
  3. 经你确认后，Antigravity 用 `git apply --check` / `git apply --3way` + 拷贝范围内新增文件的方式合回主区并复验。
  4. 确认无误后再用 `git worktree remove` + `git worktree prune` 清理。
- **话术示例**：
  > 「把任务 A 和任务 B 用 `/codex-worker` 的 `--worktree` 并行派给两个 Codex，做完别自动合并，先汇报各自改动，我确认后再合回主工作区。」

### 场景 E：复杂多波次 Spec 自动编排（`--worktree` + DAG · Tier 2 模式）
- **适用**：大型功能/重构存在前后依赖（Wave 2 依赖 Wave 1 的代码），又不想每一步都手动点确认。
- **运行方式（一次前置授权，全程本地自动推进）**：
  1. Antigravity 先把任务拆成 DAG（依赖图），向你**一次性申请授权**建立专属**本地集成分支**（如 `codex/<task>`，绝不直接动 `main`）。
  2. 授权后自动按波次推进：仅并行派发当前无前置阻塞的 frontier 任务 → 核验每个 worktree 基于当前集成分支 `HEAD` → 验收并合并 commit 到本地集成分支 → 自动解锁下一波。
  3. 全部波次完成后，自动跑 **1 次独立 `read-only` review**，将所有问题汇总给 **1 个新 worker（或 Antigravity 亲自）** 统一收口修复，并清理临时任务 worktree。
  4. **硬停止边界**：停在已验证的本地集成分支等你审查，**绝不**自动合并 `main`、**绝不** `git push` 或开 PR。
- **话术示例**：
  > 「按这份 spec 走 `/codex-worker` 的 Tier 2 多波次模式：授权你在本地新建 `codex/xxx` 集成分支，按依赖分波并行推进并自动合并提交到该分支，最后做一次独立只读 review 并统一修完，停在本地分支等我验收。」

---

## 3. 默认配置与自动化机制速查

| 能力项 | 默认行为 | 如何按需开启 / 调整 |
| :--- | :--- | :--- |
| **CLI 路径** | 自动发现（`--codex-bin` → `CODEX_BIN` → `PATH` → `ChatGPT.app` / `Codex.app` 内置 CLI → Homebrew） | 一般无需指定 |
| **模型与思考深度** | 继承 `~/.codex/config.toml`（桌面端配置） | 临时覆盖：`--model <slug>`、`--effort <level>` |
| **权限模式 (`--mode`)** | `workspace-write`（仅限工作区写入、免交互审批） | 只读检查用 `read-only`；跨目录/系统级操作需你明确授权后才用 `full-access` |
| **终端实时监控 (`watch`)** | **默认关闭**（不自动弹 Terminal 窗口） | 派发时说「帮我开终端看进度」（加 `--watch-terminal`），或随时手动执行 `watch`（0 token 消耗） |
| **桌面端自动打开 (`--open`)** | **脚本内默认关闭**（防抢占写锁） | Antigravity 验收并结束所有 `resume` 返工后再执行 `open "codex://threads/<thread_id>"`；若明确是一次性任务可加 `--open` |
| **等待机制** | 后台异步运行，完成后自动唤醒，**零轮询** | 默认超时 6 小时（`--timeout 21600`） |
| **网络防呆** | 启动前做 HTTPS preflight 校验；启动阶段连续 3 次重连失败即自动中止，避免留下空会话 | 极少数场景可用 `--no-preflight` 跳过 |
| **运行归档** | `~/.gemini/codex-worker-runs/<timestamp>-<job_id>/` | 内含 `prompt.md`、`report.md`、`meta.json`、`events.jsonl`、`stderr.log`、`live.json` |
| **汇报风格** | 默认仅汇报改动结果、验收结论与待确认项，隐藏 `thread_id` / `run_dir` / `meta.json` / worktree 路径等底层调度细节 | 如需查看，直接追问或在报错排查时自动展开 |

---

## 4. 关键铁律与避坑指南

1. **会话隔离原则**
   - `resume` 只用于**同一个任务**的紧凑返工循环（通常 1–3 轮）；换新需求、做独立 review、或连续 2–3 轮返工仍跑偏时，果断放弃旧 `thread_id` 重开新会话。
2. **遇到桌面端写锁报错（`locked_by_desktop`，退出码 `4`）**
   - 如果你在 ChatGPT/Codex 桌面端正停留在某个线程里，CLI `resume` 会报错 `already has an active writer` 并以退出码 `4` 退出。
   - **解法**：在桌面端切到别的对话（或关闭该窗口），让 Antigravity 重试 `resume` 即可。
3. **Worktree 必知细节**
   - `--worktree` 永远从当前 Git `HEAD` 分叉，**看不到主工作区未提交的改动**。
   - 在已有 worktree 里返工时，**不能**再传 `--worktree`（会新建一个新 worktree），而是省略 `--worktree` 并指定 `--cwd <已有 worktree 路径>`。
   - 清理必须走 `git worktree remove [--force] <path>` + `git worktree prune`（或在 Codex 桌面端 UI 清理），切勿手动 `rm -rf`。
4. **想从一开始就在桌面端侧边栏实时看到对话？**
   - 先在 ChatGPT/Codex 桌面端新建一个空线程，复制它的 `thread_id` UUID 给 Antigravity，让它用 `resume --thread-id <UUID>` 驱动即可（注意驱动前在桌面端先切出该线程以免抢写锁）。

---

## 5. 手动终端常用命令速查

平时由 Antigravity 代劳即可；如果你自己想在终端里临时查看进度、演练参数或排查：

```bash
# 1. 随时实时监控最近一次正在跑的 Codex 任务（0 token 消耗，Ctrl+C 退出不影响后台任务）
python3 ~/.gemini/config/skills/codex-worker/scripts/codex_run.py watch

# 2. 回放某次历史运行的事件流并立即退出
python3 ~/.gemini/config/skills/codex-worker/scripts/codex_run.py watch \
  --run-dir ~/.gemini/codex-worker-runs/<timestamp>-<job_id> --no-follow

# 3. 演练检查最终解析出的 CLI 路径与完整命令（不实际运行、不建归档目录）
python3 ~/.gemini/config/skills/codex-worker/scripts/codex_run.py start \
  --cwd /abs/project/path --dry-run
```

**退出码速查**：
- `0`：正常完成
- `1`：Codex 执行失败或超时
- `2`：参数错误、文件不存在等脚本前置异常
- `3`：网络 preflight 未通过，或启动阶段连续重连失败（快速止损）
- `4`：`locked_by_desktop` — 目标 `thread_id` 正被桌面端占用写锁
