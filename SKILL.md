---
name: package-binding
description: Use when a software project needs each work package bound to exactly one branch, one git worktree, one development session, and one independent acceptance session that later performs integration. Enforces the three-stage lifecycle (DEV_DONE → ACCEPTING → ACCEPTED → INTEGRATING → INTEGRATED), auto-creates git worktrees, blocks self-acceptance and unauthorized merges, and keeps a cross-worktree shared ledger. Applies to multi-agent parallel development, package handoff, independent acceptance, integration authorization, worktree sprawl cleanup, and verifying that a package's branch/worktree/session bindings are still consistent. 用户提到包绑定、一包一分支一工作树一开发会话一验收会话、独立验收、验收集成会话、工作包生命周期、多 Agent 并行隔离时适用。
agent_created: true
license: MIT
---

# 工作包五元组绑定

把"一个工作包"绑定到唯一的分支、工作树、开发会话和验收会话上，并让这套关系可校验、可交接、可集成。

**核心约束（严格模式）**：
1. 一个包 = 一个分支 + 一个工作树
2. 开发会话与验收会话必须是两个不同会话——开发不得自验
3. 验收与正式集成是同一验收会话的两个阶段，中间必须经用户显式授权
4. 归档不等于删除分支；工作树可回收，分支保留由用户决定
5. 三道测试防线各有其责：开发跑单元测试、验收覆盖全部受影响模块、集成跑基线回归——缺证据即拒绝流转

## 三道测试防线

本 skill 不只管"谁来做"，也管"做到什么程度才算数"。三个阶段各自承担不同的测试责任，**登记证据是流转的前置条件**：

| 阶段 | 命令 | 必填证据 | 责任范围 | 豁免开关 |
| --- | --- | --- | --- | --- |
| 开发 | `handoff` | `--tests` | 必要单元测试：改动逻辑的最小充分集 | `--allow-no-test` |
| 验收 | `verdict --result PASS` | `--tests` + `--modules` | 尽量覆盖**所有受影响模块**，不只跑原有用例 | `--allow-no-test` / `--allow-no-module` |
| 集成 | `integrate` | `--regression` | 基线**全量回归**，防止单包通过而整体破坏 | `--allow-no-regression` |

**为什么分三级而不是只做一次**：开发者的测试天然偏向自己写的路径，覆盖不到自己没想到的边界；验收会话是新眼睛，职责是把影响面扫全；集成面对的是合成后的基线，只有全量回归能发现包间干扰。三级证据链串起来才构成可审计的质量记录。

**豁免必须是显式的**。纯文档、纯配置改动确无测试可跑时，加豁免开关并写明原因——豁免会以 `（豁免）` 标记写入台账，不会被静默吞掉。这是"允许例外"而非"允许默认跳过"。

`--tests` / `--regression` 是**自由文本证据描述**，写真实数字（如 `unit 42/42 pass｜tsc 0`），脚本不做解析校验。它约束的是"有没有留下证据"，不替判断"数字是否可信"——后者靠人审。

## 何时使用

| 场景 | 动作 |
| --- | --- |
| 新包开工，需要隔离的开发和验收环境 | `open` 建包，自动建分支与工作树 |
| 开发完成，移交独立验收 | `handoff` 登记 DEV_DONE，产出验收会话名 |
| 开新验收会话 | `accept` 登记，并建独立验收工作树 |
| 验收出结论 | `verdict` PASS 或 FAIL |
| 用户已授权合并 | `integrate --authorize` |
| 合并完成收口 | `close` |
| 不确定现状 | `status` / `check` |
| 单任务、无隔离需求的小改动 | **不要用本 skill**，直接改即可 |

## 前置检查

脚本依赖 Git（工作树是核心机制）。先确认：

```bash
git rev-parse --show-toplevel   # 必须在仓库内
git worktree list               # 确认现有工作树，避免冲突
```

非 Git 目录无法使用本 skill。若项目用别的隔离方式，不要勉强套用。

## 标准流程

脚本路径：`scripts/binding.py`（仅标准库，无需安装）。首次使用先初始化：

```bash
python3 scripts/binding.py init          # 默认 strict 模式
```

### 1. 建包并开工

```bash
python3 scripts/binding.py open PKG-001 \
  --title "结算单据改造" \
  --need "支持批量导出与签章校验" \
  --owner 张三 \
  --session dev-001
```

产出：分支 `feat/PKG-001`、工作树 `<仓库父目录>/<仓库名>-wt/dev/PKG-001`、状态 `DEV_WIP`。

**开发工作必须在该工作树内进行**，不要在主工作区改该包的代码。

工作树默认建在主仓**同级**目录（如 `/path/myproj-wt/dev/PKG-001`），因此**不会污染主仓 `git status`**。若必须建在仓内，加 `--inside-repo`，脚本会自动把顶层目录写入 `.git/info/exclude`（幂等，不重复写）。

`--base` 指定从哪个分支切出（默认当前分支）。`--worktree` 指定任意路径。`--no-worktree` 只登记不建树。`--no-start` 建包后保持 `待开始`，暂不进入开发中——适用于先排期、后开工的场景。

### 2. 开发完成交棒

```bash
python3 scripts/binding.py handoff PKG-001 \
  --sha <开发提交SHA> \
  --tests "unit 42/42 pass｜tsc 0" \
  --gates "lint 0" \
  --note "改动范围：3 文件"
```

状态转 `DEV_DONE`，并给出验收会话建议名。**不要在这一步自行宣布包已完成**——完成需要独立验收。

`--tests` 必填。确属纯文档/纯配置改动无测试可跑，加 `--allow-no-test` 并在 `--note` 说明。

### 3. 开独立验收会话

验收**必须由另一个会话执行**。原开发会话执行此命令会被拒绝，这是设计意图，不是 bug。

```bash
python3 scripts/binding.py accept PKG-001 --session acc-PKG-001-1
```

同时创建验收工作树 `<仓库父目录>/<仓库名>-wt/acc/PKG-001-acc`（从开发分支切出），保证验收环境独立可复现。

### 4. 验收结论

```bash
# 通过 —— 必须说明测了哪些受影响模块、跑了什么
python3 scripts/binding.py verdict PKG-001 --result PASS \
  --modules "settlement,export,seal" \
  --tests "affected 38/38 pass｜regression 156/156"

# 不通过 —— 退回原开发会话返修（FAIL 不要求证据）
python3 scripts/binding.py verdict PKG-001 --result FAIL --note "P1 缺陷 2 项"
```

`PASS` 时 `--modules` 与 `--tests` 均为必填。**验收的职责边界是把影响面扫全**：不止验证开发者写的用例，要判断改动波及哪些模块并逐一覆盖。确无下游影响加 `--allow-no-module`，确无测试可跑加 `--allow-no-test`，均需说明理由。

`FAIL` 不做证据要求——打回比放过更安全，不应给发现问题设置障碍。

FAIL 后包回到 `DEV_WIP`。返修完成再次 `handoff`（自动记 `dev#2`），然后**由原验收会话**执行 `accept` 复验——脚本会自动复用原验收会话名，不会另开新会话。复验时脚本会把验收工作树快进到开发分支最新提交，避免对着旧代码误判。

### 5. 正式集成（需授权）

用户明确授权合并后：

```bash
python3 scripts/binding.py integrate PKG-001 --authorize \
  --regression "full 412/412 pass｜smoke 8/8"
```

无 `--authorize` 会被拒绝。这是防止验收会话自作主张合并的闸门。

`--regression` 必填，记录的是**基线全量回归**结果——集成是在合成后的主干上验证，与单包验收的证据不可互相替代。纯文档/配置包可加 `--allow-no-regression`。

### 6. 收口

```bash
python3 scripts/binding.py close PKG-001 --sha <merge SHA> --reclaim
```

`--reclaim` 回收两个工作树；**分支默认保留**。归档不等于删除分支，是否删分支由用户决定。

## 状态机

严格模式下的合法流转，其余一律拒绝：

```
待开始 → DEV_WIP → DEV_DONE → ACCEPTING → ACCEPTED → INTEGRATING → INTEGRATED
              ↑                    ↓
              └──── FAIL 返修 ──────┘
```

`已取消` 可从 `DEV_WIP` 或 `DEV_DONE` 进入。

## 数据存放

共享状态：`<git-common-dir>/pbg/state.json`

- 落在 `.git/` 内，**所有工作树立即可见**，任一工作树写入全仓生效
- **不入版本库**，不产生提交噪音，不污染 diff
- 写入带文件锁，多 Agent 并发安全

不要在 `.git/pbg/state.json` 里手工编辑。所有变更走脚本，`check` 会校验一致性。

### 开发台账（自动维护）

每次状态变更后，脚本自动重建 `<git-common-dir>/pbg/ledger/`：

```
.git/pbg/ledger/
├── INDEX.md            # 总索引：状态分布 + 全包一览
├── ORD-101.md          # 单包任务卡：绑定关系 + 轮次表
└── ORD-102.md
```

无需额外命令——`open`、`handoff`、`accept`、`verdict`、`integrate`、`close`、`round` 执行完即刷新。台账是 `state.json` 的**纯渲染产物**，`state.json` 始终是唯一事实来源。

台账同样位于 `.git/` 内，不污染工作区。`check` 会检出漂移（手工改动、文件缺失、孤儿卡片）：

```bash
python3 scripts/binding.py ledger            # 查看台账位置与是否同步
python3 scripts/binding.py ledger --rebuild  # 按 state 重建，修复漂移
```

单包任务卡包含：包 ID、名称、需求、负责人、当前状态、开发/验收分支与会话、两处工作树路径、提交 SHA、创建与更新时间，以及完整轮次表（轮次 / 角色 / 时间 / 提交 SHA / 结果 / **测试证据** / **覆盖模块** / 门禁 / 说明）。可直接作为交付证据或交接材料。

轮次表的测试证据列会如实反映每轮留下了什么：有证据显示原文，显式豁免显示 `（豁免）`，未登记显示 `—`。返修过程因此可追溯——例如 `dev#1 unit 4/4` → `acc#1 FAIL` → `dev#2 unit 9/9` → `acc#2 PASS affected 9/9`，能直接看出差距是在哪一轮补上的。

## 校验与排障

```bash
python3 scripts/binding.py status            # 全量概览
python3 scripts/binding.py status PKG-001    # 单包详情
python3 scripts/binding.py check             # 一致性校验，非 0 退出即有问题
```

`check` 覆盖：字段完整性、验收会话与开发会话是否相同、工作树是否存在并已注册、工作树实际分支与记录是否一致、关键状态的轮次留痕是否齐全。

常见问题：

| 报错 | 原因与处置 |
| --- | --- |
| 分支已存在 | 断点续做请确认是否复用；否则 `--branch` 指定新名 |
| 工作树路径已存在 | 先 `git worktree list` 核对，或 `--worktree` 指定新路径 |
| 验收会话与开发会话相同 | 换一个独立会话执行验收，不可绕过 |
| 交棒必须登记单元测试结果 | 补 `--tests "unit N/N pass"`，确无测试用 `--allow-no-test` |
| 验收 PASS 必须登记受影响模块 | 补 `--modules "a,b,c"`，确无下游影响用 `--allow-no-module` |
| 验收 PASS 必须登记测试证据 | 补 `--tests "affected N/N pass"`，或 `--allow-no-test` |
| 正式集成必须登记回归测试结果 | 补 `--regression "full N/N pass"`，或 `--allow-no-regression` |
| 非法流转 | 按状态机顺序执行，或用 `status` 确认当前状态 |
| 工作树回收失败 | 该工作树有未提交改动，先处理再 `close --reclaim` |

## 模式选择

- `strict`（默认）：完整三段式，开发与验收强制分离，集成需授权。**多人协作、对外交付、有合规要求时用这个。**
- `simple`：`init --mode simple`，放宽流转校验，适合单人项目快速推进。**会失去独立性保障，仅在小改动时使用。**

## 与其他流程的衔接

本 skill 只管"绑定关系与生命周期"，不替代测试、代码审查、构建等专业流程。它能强制三阶段各自留下测试证据，但**证据内容是否成立仍需人审**——`--tests` 里写的是真实跑过的数字，不是宣称。

需要迁移到已有台账体系时，用 `export` 导出为通用结构：

```bash
python3 scripts/binding.py export --out ./bindings-export.json
```

字段（`branch` / `worktree` / `session` / `rounds[role,no]`）与常见 workboard 台账兼容，可双向迁移。

## 平台与依赖

- 依赖 Git 与 Python 3.8+，**只用标准库**，无第三方包
- 文件锁：POSIX 用 `fcntl.flock`，Windows 用 `msvcrt.locking`。两者都不可用时退化为无锁，并在 stderr 打印显式警告（不会静默）
- macOS / Linux / Windows 均可运行；跨平台并发写入 Windows 的锁粒度较粗，仍建议串行

## 参考文档

- 生命周期与状态机细节：[references/lifecycle.md](references/lifecycle.md)
- 命令完整参数与输出字段：[references/commands.md](references/commands.md)
