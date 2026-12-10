# package-binding

面向多 Agent 并行开发与多阶段交付的**工作包五元组绑定与生命周期管理工具**。把一个工作包严格绑定到唯一的**分支**、**Git 工作树**、**开发会话**与**独立验收会话**，并提供状态机校验、显式集成授权、工作树回收与一致性审计。

- **零第三方依赖**：仅依赖 Git 与 Python 3.8+，只用标准库
- **跨工作树共享状态**：状态写在 `<git-common-dir>/pbg/state.json`，不入版本库，所有工作树实时可见
- **严格三段式门禁**：`DEV_DONE → ACCEPTING → ACCEPTED → INTEGRATING → INTEGRATED`，默认拦截开发自验、未授权集成与非法跳步
- **三道测试防线**：开发必登单元测试、验收必登受影响模块覆盖、集成必登基线回归，缺证据即拒绝流转
- **可迁移数据结构**：保留 `branch`、`worktree`、`session`、`rounds`（按 `role#no` 幂等）等通用字段，支持 JSON 导出

## 它解决什么问题

多 Agent 并行开发时，常见五类失控：

1. **工作树与分支对不上**——记录说在 `feat/A`，实际工作树挂着 `feat/B`
2. **自己写的代码自己验**——确认偏误导致问题漏出，返工成本后移
3. **验收的人只跑原有绿灯**——开发者写的用例全过，但改动波及的模块没人看
4. **验收的人顺手合了 main**——越权合并，且无人知道当时 main 是否漂移
5. **收口了但证据散了**——谁在哪个树、哪轮跑的什么门禁，事后无法追溯

本工具把上述关系写成可校验的数据，并用状态机强制约束流转，而不是靠约定和记性。

## 三道测试防线

阶段划分解决的是"谁来做"，三道防线解决的是"做到什么程度才算数"：

| 阶段 | 命令 | 必填证据 | 责任范围 |
| --- | --- | --- | --- |
| 开发 | `handoff` | `--tests` | 必要单元测试 |
| 验收 | `verdict --result PASS` | `--tests` + `--modules` | 尽量覆盖**所有受影响模块** |
| 集成 | `integrate` | `--regression` | 基线**全量回归** |

分工的理由：开发者的测试天然偏向自己写的路径；验收是新眼睛，职责是把影响面扫全；集成面对合成后的主干，只有全量回归能发现包间干扰。三级证据串起来才是可审计的质量记录。

纯文档/配置改动确无测试可跑时，用对应的 `--allow-no-*` 显式豁免并写明原因，台账会记 `（豁免）`——**允许例外，但不允许默认跳过**。

## 目录结构

```
package-binding/
├── SKILL.md                    # Agent Skill 主文档（流程与约束）
├── README.md                   # 本文件
├── scripts/
│   └── binding.py              # 全部实现，单文件，仅标准库
└── references/
    ├── lifecycle.md            # 状态机、返修闭环、设计动机
    └── commands.md             # 全部参数、输出字段、退出码
```

## 安装

### 作为 Agent Skill

把整个目录复制到所用工具的 skills 目录，无需构建或安装：

- **WorkBuddy**：`~/.workbuddy/skills/package-binding/`
- **其他支持本地 Skill 的客户端**：复制到各自 skills 目录，或在配置中引用 `SKILL.md`

### 作为独立 CLI

不需要安装，直接调用脚本：

```bash
python3 /path/to/package-binding/scripts/binding.py init
python3 /path/to/package-binding/scripts/binding.py status
```

## 核心工作流

```
init → open → handoff → accept → verdict (PASS/FAIL) → integrate --authorize → close
```

### 1. 建包与开辟开发工作树

```bash
python3 scripts/binding.py init
python3 scripts/binding.py open PKG-001 --title "示例包" --owner 张三 --session dev-001
```

- 创建开发分支 `feat/PKG-001`
- 创建开发工作树，默认建在**主仓同级**：`<父目录>/<仓库名>-wt/dev/PKG-001`，因此不污染主仓 `git status`
- 如需仓内布局，加 `--inside-repo`，脚本会幂等写入 `<git-common-dir>/info/exclude`
- 默认进入 `DEV_WIP`；先排期后开工可加 `--no-start` 保持 `待开始`

### 2. 开发交棒

```bash
python3 scripts/binding.py handoff PKG-001 --sha <开发SHA> --tests "unit 42/42 pass｜tsc 0"
```

流转至 `DEV_DONE`，并给出建议的验收会话名。同一 `dev#<no>` 重复提交返回 `duplicate_skipped`，不重复写入。

`--tests` 必填，记录实际跑过的单元测试结果。确无测试可跑加 `--allow-no-test`。

### 3. 独立验收

```bash
python3 scripts/binding.py accept PKG-001 --session acc-PKG-001-1
python3 scripts/binding.py verdict PKG-001 --result PASS \
  --modules "settlement,export,seal" \
  --tests "affected 38/38 pass｜regression 156/156"
```

`accept` **必须由不同于开发会话的独立会话执行**，默认从开发分支切出独立验收工作树 `<父目录>/<仓库名>-wt/acc/PKG-001-acc`，状态进 `ACCEPTING`。

`verdict PASS` 强制登记 `--modules`（受影响模块）与 `--tests`（执行证据）→ `ACCEPTED`；`verdict FAIL` → 退回 `DEV_WIP` 并清空 `commit`，FAIL 不设证据门槛。返修后再次 `handoff`，由**原验收会话**复验（脚本自动复用会话名，避免责任断裂）。

复验时验收工作树会自动**快进**到开发分支最新提交，保证复跑的是返修后的代码，而不是上一轮的旧提交。

### 4. 显式授权集成与收口

```bash
python3 scripts/binding.py integrate PKG-001 --authorize --regression "full 412/412 pass｜smoke 8/8"
python3 scripts/binding.py close PKG-001 --sha <merge SHA> --reclaim
```

`integrate` 缺少 `--authorize` 会被拒绝——这是防止验收会话自作主张合并的闸门。`--regression` 必填，记录基线全量回归结果。

`close` 进入 `INTEGRATED`；`--reclaim` 回收两个工作树，**分支默认保留**（归档不等于删除分支）。

## 命令速查

| 命令 | 作用 |
| --- | --- |
| `init [--mode strict\|simple] [--force]` | 初始化 `<git-common-dir>/pbg/state.json` |
| `open <ID> [选项]` | 建包、切分支、创建开发工作树并登记开发会话 |
| `handoff <ID> --sha <SHA> --tests <证据> [选项]` | 登记开发完成轮次与单元测试，流转至 `DEV_DONE` |
| `accept <ID> --session <会话名> [选项]` | 登记独立验收会话并创建验收工作树 |
| `verdict <ID> --result PASS\|FAIL [--modules] [--tests] [选项]` | 写入验收结论；PASS 时模块与测试必填 |
| `integrate <ID> --authorize --regression <证据> [选项]` | 经显式授权后进入 `INTEGRATING`，登记基线回归 |
| `close <ID> [--sha <SHA>] [--reclaim] [--force]` | 收口至 `INTEGRATED`，可选回收工作树 |
| `round <ID> --role dev\|acc\|integ [选项]` | 按 `role#no` 幂等补记轮次 |
| `status [<ID>]` | 查看单包详情或全量概览 |
| `check` | 校验会话独立性、工作树注册与分支一致性、轮次留痕、台账漂移 |
| `ledger [--rebuild]` | 查看开发台账同步状态，或按 state 重建 |
| `export [--out <路径>]` | 导出状态 JSON，便于迁移或台账对接 |

所有命令输出 JSON；成功 `ok: true` 退出码 0，业务失败 `ok: false` 退出码 2，`check` 发现问题退出码 1。

参数细节见 [SKILL.md](SKILL.md)、[references/lifecycle.md](references/lifecycle.md)、[references/commands.md](references/commands.md)。

## `check` 校验什么

| 检查项 | 说明 |
| --- | --- |
| 字段完整性 | `branch`、`session` 非空 |
| 会话独立性 | 需验收的状态必须有验收会话，且不得等于开发会话 |
| 工作树存在性 | 记录路径必须存在 |
| 工作树注册 | 必须已在 `git worktree list` 中 |
| 分支一致性 | 工作树实际所在分支须与记录一致 |
| 轮次留痕 | `ACCEPTED` 及之后须有 `acc` 轮次，`INTEGRATING` 及之后须有 `integ` 轮次 |

## 数据存放

共享状态位于 `<git-common-dir>/pbg/state.json`：

- 落在 `.git/` 内，**所有工作树立即可见**，任一工作树写入全仓生效
- **不入版本库**，不产生提交噪音，不污染 diff
- 写入带跨进程文件锁，多 Agent 并发安全

请勿手工编辑该文件。所有变更走脚本，一致性由 `check` 校验。

## 开发台账（自动维护）

每次状态变更后，脚本自动重建 `.git/pbg/ledger/` 下的 Markdown 台账：

```
.git/pbg/ledger/
├── INDEX.md      # 总索引：状态分布 + 全包一览
└── ORD-101.md    # 单包任务卡：绑定关系 + 轮次表
```

无需额外命令。台账是 `state.json` 的纯渲染产物，始终反映最新状态，可直接作为交付证据或交接材料。

单包任务卡记录：包 ID、名称、需求、负责人、当前状态、开发/验收分支与会话、两处工作树路径、提交 SHA、创建与更新时间，以及完整轮次表（轮次/角色/时间/提交 SHA/结果/**测试证据**/**覆盖模块**/门禁/说明）。

测试证据列会如实反映每轮留下了什么：有证据显示原文，显式豁免显示 `（豁免）`，未登记显示 `—`。返修全过程因此可追溯。

`check` 会检出漂移（手工改动、文件缺失、孤儿卡片）；`ledger --rebuild` 一键修复。

## 平台与并发

- **操作系统**：macOS、Linux、Windows（依赖 Git 与 Python 3.8+）
- **文件锁**：POSIX 用 `fcntl.flock`，Windows 用 `msvcrt.locking`；两者均不可用时退化为无锁，并在 stderr 输出显式警告。多 Agent 并发写入建议串行
- **路径解析**：状态通过 `git rev-parse --git-common-dir` 定位，因此在 `.git` 为文件的子工作树内执行同样正确

## 适用边界

**适合**：多包并行开发、需要工作树隔离与独立验收的工程任务、有交付合规要求的场景。

**不适合**：单任务小改动——直接改即可，引入绑定机制是净成本。非 Git 目录无法使用（工作树是核心机制）。

## License

[MIT](LICENSE) © 2026 Sun Liang
