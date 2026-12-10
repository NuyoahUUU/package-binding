# 命令参考

所有命令输出 JSON。成功时 `ok: true`，退出码 0；失败时 `ok: false` 并带 `error`，退出码 2。

全局参数：`--repo <路径>`，默认为当前目录（可为任意工作树内）。

## init

初始化绑定仓库，创建 `.git/pbg/state.json`。

```
init [--mode strict|simple] [--force]
```

`--force` 覆盖已有状态，**会丢失全部登记**，仅在确认后使用。

## open

建包：登记元数据、创建分支与开发工作树。

```
open <ID> [--title T] [--need N] [--owner O] [--branch B] [--branch-prefix feat]
          [--worktree PATH] [--inside-repo] [--base BRANCH] [--session S]
          [--domain formal|process] [--no-worktree] [--no-start]
```

| 参数 | 默认 | 说明 |
| --- | --- | --- |
| `--branch` | `feat/<ID>` | 开发分支名 |
| `--branch-prefix` | `feat` | 未指定 `--branch` 时的前缀 |
| `--worktree` | `<父目录>/<仓库名>-wt/dev/<ID>` | 工作树路径，建在仓外 |
| `--inside-repo` | 关 | 改为建在仓内 `worktrees/dev/<ID>`，并自动写 `.git/info/exclude` |
| `--base` | 当前分支 | 从哪切出 |
| `--session` | `<ID>-dev-<yyyymmdd>` | 开发会话标识 |
| `--domain` | `formal` | `process` 表示过程治理类包 |
| `--no-worktree` | 关 | 只登记路径，不执行 `git worktree add` |
| `--no-start` | 关 | 保持 `待开始`，不自动转 `DEV_WIP` |

ID 规则：字母数字开头，允许 `.` `_` `-`，最长 64 字符。

返回值中 `exclude_added` 列出本次写入 exclude 的规则（仓外布局时为空数组）。

## handoff

登记开发完成轮次。

```
handoff <ID> --sha S --tests T [--tree T] [--gates G] [--allow-no-test] [--note N] [--no N] [--session S] [--next X]
```

`--sha` 必填，7-40 位十六进制。非 Git 项目填 `N/A`。
`--tests` 必填，记录实际执行的单元测试证据，如 `"unit 42/42 pass｜tsc 0"`。缺失时拒绝流转并提示补填。纯文档/配置改动确无测试可跑时加 `--allow-no-test`，该豁免记为 `testWaived: true` 并落入台账。
`--session` 传入交棒方会话标识；若与登记的开发会话相同则报错（异常路径，通常不必传）。

轮次号推断：不传 `--no` 时，若末个 dev 轮次的包仍处于 `DEV_DONE`（说明是重复提交同一交棒），沿用该轮次号 → 返回 `duplicate_skipped`；否则自动递增（返修场景产生 `dev#2`）。传 `--no` 则逐字比对。

## accept

登记独立验收会话，并创建验收工作树。

```
accept <ID> --session S [--worktree PATH] [--inside-repo] [--no-worktree] [--replace]
```

校验：会话不得等于开发会话；已有验收会话时须 `--replace` 才能更换。
验收分支默认 `verify/<ID>-acc`，工作树默认 `<父目录>/<仓库名>-wt/acc/<ID>-acc`，从开发分支切出。
`--inside-repo` 改为建在仓内 `worktrees/acc/<ID>-acc`，并自动写 exclude。

复用已有验收工作树时，若开发分支存在、验收树干净且验收分支是其祖先，会自动快进并在 `warnings` 中报告。

## verdict

验收结论。

```
verdict <ID> --result PASS|FAIL [--modules M] [--tests T]
            [--allow-no-module] [--allow-no-test] [--sha S] [--tree T] [--gates G] [--note N] [--no N]
```

`PASS` → `ACCEPTED`；`FAIL` → `DEV_WIP` 并清空 `commit`（返修后重新 handoff 再填）。

`PASS` 时有两项强制证据：

| 参数 | 要求 | 示例 |
| --- | --- | --- |
| `--modules` | 逗号分隔的受影响模块清单，尽量覆盖全部受影响面 | `"order,pricing,api-contract"` |
| `--tests` | 实际执行的测试证据 | `"affected 38/38 pass｜regression 156/156"` |

缺失任一项即拒绝写入。确无下游影响加 `--allow-no-module`（记 `moduleWaived`），确无测试可跑加 `--allow-no-test`（记 `testWaived`）。

`FAIL` 不做证据要求——打回不以留证为前提。

## integrate

正式集成。

```
integrate <ID> --authorize --regression R [--sha S] [--tree T] [--gates G] [--allow-no-regression] [--note N] [--no N]
```

`--authorize` 必填，缺失即报错。仅 `ACCEPTED` 状态可用。
`--regression` 必填，记录基线全量回归结果，如 `"full 412/412 pass｜smoke 8/8"`。这是三道测试防线的最后一道，与单包验收证据不可互相替代。纯文档/配置包加 `--allow-no-regression`（记 `regressionWaived`）。

## close

集成收口。

```
close <ID> [--sha MERGE_SHA] [--tree T] [--gates G] [--no N] [--reclaim] [--force]
```

`--sha` 为合并提交，会追加一条 `integ#N` 记录并写入 `commit`。
`--reclaim` 回收开发与验收两个工作树；分支保留。
工作树有未提交改动时回收失败，会在 `warnings` 中提示，不影响状态推进。
`--force` 允许从 `ACCEPTED` 跳过 `INTEGRATING` 直接收口（异常路径）。

## round

通用轮次留痕，用于主流程外的补记。

```
round <ID> --role dev|acc|integ [--no N] [--sha S] [--tree T] [--gates G]
            [--result R] [--note N] [--status ST]
```

`--status` 直接改状态，不做状态机校验，慎用。
本命令不设测试证据门禁——它是主流程外的补记通道，用于历史数据回填。正常流转请用 `handoff` / `verdict` / `integrate`。

## status

```
status [<ID>]
```

无 ID 时返回全量列表：`id` / `title` / `status` / `branch` / `worktree` / `dev_session` / `acc_session` / `rounds` / `issues`。
带 ID 时返回完整记录加 `issues` 问题清单。

## check

一致性校验，无参数。

```
check
```

检查项：
1. `branch`、`session` 非空
2. 需要验收的状态（`ACCEPTING` 及之后）必须有 `accSession`
3. `accSession` 不得等于 `session`
4. `worktree` 路径必须存在
5. 该路径必须已在 `git worktree list` 中注册
6. 工作树实际所在分支须与记录一致
7. `ACCEPTED` 及之后须有 `acc` 轮次；`INTEGRATING` 及之后须有 `integ` 轮次
8. 台账漂移：任务卡/INDEX 与 state 生成结果不一致、文件缺失、存在孤儿卡片

全部通过返回 `ok: true`、`problem_packages: 0`、`ledger_drift: []`。有问题时 `issues` 为 `{包ID: [问题列表]}`，`ledger_drift` 为问题清单，并给出 `hint`。

## ledger

查看或重建开发台账。

```
ledger [--rebuild]
```

无参数时返回台账目录、包数、`INDEX.md` 路径、`drift` 清单与 `in_sync` 布尔值。
加 `--rebuild` 按 `state.json` 重建全部任务卡与 `INDEX.md`，并清理已从 state 移除的孤儿卡片。

台账位于 `<git-common-dir>/pbg/ledger/`，由 `open`/`handoff`/`accept`/`verdict`/`integrate`/`close`/`round` 执行后**自动刷新**，正常流程无需手动调用。

## export

导出为兼容结构（通用 workboard 台账格式，便于迁移对接）。

```
export [--out PATH]
```

无 `--out` 时直接输出 JSON 到标准输出。

## 退出码

| 码 | 含义 |
| --- | --- |
| 0 | 成功 |
| 1 | `check` 发现问题 |
| 2 | 业务错误（参数、状态、约束） |
