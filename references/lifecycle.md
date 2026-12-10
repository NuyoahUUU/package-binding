# 生命周期与状态机

## 状态定义

| 状态 | 含义 | 谁可推进 |
| --- | --- | --- |
| `待开始` | 已登记未开工（`open --no-start`） | 开发会话 |
| `DEV_WIP` | 开发中；验收 FAIL 后返修也回到此状态 | 开发会话 |
| `DEV_DONE` | 开发已交棒，等待独立验收 | 开发会话（`handoff`） |
| `ACCEPTING` | 独立验收会话进行中 | 验收会话（`accept`） |
| `ACCEPTED` | 验收通过，等待用户授权集成 | 验收会话（`verdict PASS`） |
| `INTEGRATING` | 已获授权，正在合入 | 验收会话（`integrate --authorize`） |
| `INTEGRATED` | 已合入并收口，终态 | 验收会话（`close`） |
| `已取消` | 放弃该包，终态 | 任意（`round --status 已取消`） |

## 严格模式流转表

| 当前 | 允许流转到 |
| --- | --- |
| 待开始 | DEV_WIP |
| DEV_WIP | DEV_DONE、已取消 |
| DEV_DONE | ACCEPTING、DEV_WIP、已取消 |
| ACCEPTING | ACCEPTED、DEV_WIP |
| ACCEPTED | INTEGRATING |
| INTEGRATING | INTEGRATED、ACCEPTED |
| INTEGRATED | 无（终态） |
| 已取消 | 无（终态） |

`simple` 模式跳过此表，允许任意流转，但仍保留验收会话独立性校验以外的全部字段检查。

## 轮次留痕

每个动作在 `rounds` 数组留一条记录，以 `role#no` 为幂等键：

| 字段 | 说明 |
| --- | --- |
| `role` | `dev` / `acc` / `integ` |
| `no` | 同角色内的轮次序号，字符串 |
| `at` | ISO 8601 带时区 |
| `sha` | 该轮对应的提交 SHA，或空 |
| `tree` | 树对象 SHA，或空 |
| `gates` | 实际门禁结果文本 |
| `result` | `DEV_DONE` / `PASS` / `FAIL` / `INTEGRATING` / `INTEGRATED` |
| `note` | 说明 |

幂等语义：同一 `role#no` 重复写入时，`handoff` 直接跳过并返回 `duplicate_skipped`；其余子命令按字段合并更新。

## 返修闭环

```
DEV_WIP ──handoff(dev#1)──▶ DEV_DONE ──accept──▶ ACCEPTING
   ▲                                                 │
   └──────────── verdict FAIL ◀──────────────────────┘
                                                     │
                          verdict PASS ──▶ ACCEPTED ◀─┘
```

返修后再次 `handoff` 自动记 `dev#2`，随后 `accept` **复用原验收会话**（脚本会自动提示 `acc_session_reused: true`）。这是为了保持"同一包由同一验收责任方复验"，避免每轮换人导致责任断裂。确需换人时加 `--replace`。

### 复验时的代码同步

复用已有验收工作树时，脚本会自动把验收分支**快进**到开发分支最新提交，并在 `warnings` 中报告 `验收工作树已快进到开发分支最新提交：<sha>`。

这是必要动作：否则验收树会停留在上一轮提交，原验收会话复跑测试得到的仍是旧代码结果，可能误判 PASS。快进仅在三个条件同时满足时执行——开发分支存在、验收树工作区干净、验收分支是开发分支的祖先。任一不满足则保持原状，不做 merge 或 rebase，避免破坏验收中的改动。

## 为什么开发不能自验

开发会话对自己写的代码存在确认偏误：容易只跑通过路径、只验证自己想到的边界。独立验收会话的价值在于：
- 从需求出发构造用例，而非从实现出发
- 有动机找出问题（否则自己就要返修）
- 证据由第三方留痕，可追溯

若绕过此约束，本 skill 的核心价值即失效——它退化为一个昂贵的建分支脚本。

## 集成为何要二次授权

`ACCEPTED` 只说明"这个包本身合格"，不代表"现在可以合入"。合入还取决于：
- main 是否已漂移，需重评候选
- 是否有其他包正在集成（互斥）
- 合并后回归结果

这些是用户/调度方的判断，不是验收会话能单方面决定的，故需 `--authorize` 显式确认。
