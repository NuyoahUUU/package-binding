#!/usr/bin/env python3
"""package-binding —— 工作包 / 分支 / 工作树 / 开发会话 / 验收会话 的绑定与生命周期管理。

设计约束：单文件、仅标准库、无数据库、无后台服务、不依赖项目既有工具。
共享状态存放在 <git-common-dir>/pbg/state.json：所有 worktree 共用同一 git 目录，
因此任一 worktree 的写入对全仓立即可见，且该文件不入版本库。

开发台账（自动维护）：每次状态变更后，脚本自动重建
<git-common-dir>/pbg/ledger/ 下的 Markdown 台账 —— 每包一张任务卡，
外加一份总索引 INDEX.md。台账是 state.json 的纯渲染产物，不可手工编辑；
state.json 始终是唯一事实来源。台账同样位于 .git 内，不污染工作区。

严格三段式生命周期（默认）：
    DEV_DONE  →  ACCEPTING  →  ACCEPTED  →  INTEGRATING  →  INTEGRATED
开发会话不得自验自合；验收会话必须独立于开发会话；正式集成需二次显式授权。

子命令：
    init      初始化绑定仓库（写入 .git/pbg/state.json）
    open      建包：登记元数据 + 创建分支与 git worktree + 指定开发会话
    handoff   开发交棒：登记 DEV_DONE 轮次，产出验收会话建议名
    accept    登记独立验收会话（全新会话，不得复用开发会话）
    verdict   验收结论：PASS → ACCEPTED / FAIL → 退回开发返修
    integrate 正式集成：需显式 --authorize，登记 INTEGRATING 轮次
    close     集成完成：登记 INTEGRATED，可选回收工作树
    round     通用轮次留痕（dev / acc / integ，role#no 幂等）
    status    查看单包或全量绑定状态
    ledger    查看/重建开发台账（确认渲染结果、修正漂移）
    check     一致性校验（五元组完整性、会话独立性、工作树真实性、台账漂移）
    export    导出为通用 workboard 兼容格式
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

try:
    import fcntl
    LOCK_MODE = "flock"
except ImportError:
    fcntl = None
    try:
        import msvcrt
        LOCK_MODE = "msvcrt"
    except ImportError:
        msvcrt = None
        LOCK_MODE = "none"

SCHEMA_VERSION = 1

# 严格三段式状态机。simple 模式下 DEV_DONE 可直接进 ACCEPTED。
STRICT_FLOW = {
    "待开始": {"DEV_WIP"},
    "DEV_WIP": {"DEV_DONE", "已取消"},
    "DEV_DONE": {"ACCEPTING", "DEV_WIP"},
    "ACCEPTING": {"ACCEPTED", "DEV_WIP"},
    "ACCEPTED": {"INTEGRATING"},
    "INTEGRATING": {"INTEGRATED", "ACCEPTED"},
    "INTEGRATED": set(),
    "已取消": set(),
}
ROLES = ("dev", "acc", "integ")
ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
SHA_RE = re.compile(r"^([0-9a-f]{7,40}|N/A)$")


class BindingError(Exception):
    pass


# ---------------- Git 与环境 ----------------

def git(args, cwd=None, check=True):
    """执行 git 命令，返回 stdout。失败时按 check 决定抛错或返回空串。"""
    try:
        r = subprocess.run(["git"] + args, cwd=cwd, capture_output=True, text=True)
    except FileNotFoundError:
        raise BindingError("未找到 git 可执行文件")
    if r.returncode != 0:
        if check:
            raise BindingError(f"git {' '.join(args)} 失败：{(r.stderr or r.stdout).strip()}")
        return ""
    return r.stdout.strip()


def repo_root(cwd=None) -> Path:
    out = git(["rev-parse", "--show-toplevel"], cwd=cwd, check=False)
    if not out:
        raise BindingError(f"当前目录不是 Git 仓库：{cwd or os.getcwd()}"
                           "（本 skill 依赖 git worktree，请先 git init）")
    return Path(out).resolve()


def common_dir(root: Path) -> Path:
    out = git(["rev-parse", "--path-format=absolute", "--git-common-dir"], cwd=str(root), check=False)
    if not out:
        out = git(["rev-parse", "--git-common-dir"], cwd=str(root))
        return (root / out).resolve() if not os.path.isabs(out) else Path(out)
    return Path(out).resolve()


def state_path(root: Path) -> Path:
    return common_dir(root) / "pbg" / "state.json"


def ledger_dir(root: Path) -> Path:
    return common_dir(root) / "pbg" / "ledger"


def atomic_write(path: Path, content: str) -> None:
    """原子写入：同目录临时文件 + fsync + rename，避免半截文件。"""
    import tempfile
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp-", suffix=".md")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


LEDGER_BANNER = (
    "> 本目录由 `binding.py` 自动生成，**请勿手工编辑**。\n"
    "> 唯一事实来源是 `.git/pbg/state.json`；修改后运行 `binding.py ledger --rebuild` 重建。\n"
    "<!-- AUTO-GENERATED: package-binding ledger v1 -->"
)


def _md_cell(v) -> str:
    """把任意值渲染为表格单元格，转义竖线与换行。"""
    s = "" if v is None else str(v)
    return s.replace("|", "\\|").replace("\n", " ").strip() or "—"


def _test_cell(r: dict) -> str:
    """轮次的测试证据列：有证据显示证据，显式豁免显示豁免标记，否则占位。"""
    t = (r.get("tests") or "").strip()
    if t:
        return t
    if r.get("testWaived"):
        return "（豁免）"
    if r.get("regressionWaived"):
        return "（豁免）"
    return "—"


def _module_cell(r: dict) -> str:
    """轮次的覆盖模块列。"""
    mods = r.get("modules") or []
    if isinstance(mods, str):
        mods = [m.strip() for m in mods.split(",") if m.strip()]
    if mods:
        return ", ".join(mods)
    if r.get("moduleWaived"):
        return "（豁免）"
    return "—"


def render_package_card(rec: dict) -> str:
    """渲染单包任务卡（Markdown）。"""
    rounds = rec.get("rounds", [])
    lines = [
        f"# {rec.get('id', '')} {rec.get('title', '')}",
        "",
        LEDGER_BANNER,
        "",
        "| 字段 | 值 |",
        "| --- | --- |",
        f"| 包 ID | {_md_cell(rec.get('id'))} |",
        f"| 名称 | {_md_cell(rec.get('title'))} |",
        f"| 需求 | {_md_cell(rec.get('need'))} |",
        f"| 负责人 | {_md_cell(rec.get('owner'))} |",
        f"| 当前状态 | **{_md_cell(rec.get('status'))}** |",
        f"| 模式 | {_md_cell(rec.get('mode'))} |",
        f"| 开发分支 | {_md_cell(rec.get('branch'))} |",
        f"| 开发工作树 | {_md_cell(rec.get('worktree'))} |",
        f"| 开发会话 | {_md_cell(rec.get('session'))} |",
        f"| 验收分支 | {_md_cell(rec.get('accBranch'))} |",
        f"| 验收工作树 | {_md_cell(rec.get('accWorktree'))} |",
        f"| 验收会话 | {_md_cell(rec.get('accSession'))} |",
        f"| 提交 SHA | {_md_cell(rec.get('commit'))} |",
        f"| 创建时间 | {_md_cell(rec.get('createdAt'))} |",
        f"| 更新时间 | {_md_cell(rec.get('updatedAt'))} |",
        "",
        "## 轮次留痕",
        "",
    ]
    if rounds:
        lines.append("| 轮次 | 角色 | 时间 | 提交 SHA | 结果 | 测试证据 | 覆盖模块 | 门禁 | 说明 |")
        lines.append("| --- | --- | --- | --- | --- | --- | --- | --- | --- |")
        for r in rounds:
            role = r.get("role", "")
            lines.append(
                f"| {_md_cell(r.get('no'))} | {_md_cell(role)} | "
                f"{_md_cell(r.get('at'))} | {_md_cell(r.get('sha'))} | "
                f"{_md_cell(r.get('result'))} | {_md_cell(_test_cell(r))} | "
                f"{_md_cell(_module_cell(r))} | {_md_cell(r.get('gates'))} | "
                f"{_md_cell(r.get('note'))} |"
            )
    else:
        lines.append("_尚无轮次留痕。_")
    return "\n".join(lines) + "\n"


def render_index(packages: dict, mode: str) -> str:
    """渲染总索引（Markdown）。"""
    rows = []
    counts: dict[str, int] = {}
    for pid in sorted(packages):
        rec = packages[pid]
        st = rec.get("status", "")
        counts[st] = counts.get(st, 0) + 1
        rounds = rec.get("rounds", [])
        chain = " → ".join(
            f"{r.get('role')}#{r.get('no')}" for r in rounds) or "—"
        rows.append(
            f"| [{_md_cell(pid)}]({pid}.md) | {_md_cell(rec.get('title'))} | "
            f"{_md_cell(st)} | {_md_cell(rec.get('owner'))} | "
            f"{_md_cell(rec.get('branch'))} | {_md_cell(rec.get('accSession'))} | "
            f"{_md_cell(chain)} | {_md_cell(rec.get('updatedAt'))} |"
        )
    summary = " · ".join(f"{k} {v}" for k, v in sorted(counts.items())) or "无工作包"
    head = [
        "# 开发包台账",
        "",
        LEDGER_BANNER,
        "",
        f"**模式**：{mode}　**工作包总数**：{len(packages)}",
        "",
        f"**状态分布**：{summary}",
        "",
        "| 包 ID | 名称 | 状态 | 负责人 | 分支 | 验收会话 | 轮次 | 更新时间 |",
        "| --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    return "\n".join(head + rows) + "\n"


def sync_ledger(root: Path, data: dict) -> list[str]:
    """按当前 state 重建台账目录，清理已不存在的包卡片。返回写出的文件列表。"""
    d = ledger_dir(root)
    d.mkdir(parents=True, exist_ok=True)
    pkgs = data.get("packages", {})
    written: list[str] = []

    for pid, rec in pkgs.items():
        p = d / f"{pid}.md"
        atomic_write(p, render_package_card(rec))
        written.append(p.name)

    # 清理已从 state 中移除的孤儿卡片
    for f in d.glob("*.md"):
        if f.name != "INDEX.md" and f.stem not in pkgs:
            f.unlink()

    atomic_write(d / "INDEX.md", render_index(pkgs, data.get("mode", "strict")))
    written.append("INDEX.md")
    return written


def ledger_drift(root: Path, data: dict) -> list[str]:
    """检测台账是否与 state 不一致（缺失、内容漂移、孤儿卡片）。"""
    d = ledger_dir(root)
    if not d.exists():
        return []  # 未生成不算漂移，首次写入时自动补齐
    issues: list[str] = []
    pkgs = data.get("packages", {})
    for pid, rec in pkgs.items():
        p = d / f"{pid}.md"
        if not p.exists():
            issues.append(f"{pid}: 任务卡缺失")
        elif p.read_text(encoding="utf-8").strip() != render_package_card(rec).strip():
            issues.append(f"{pid}: 任务卡内容与 state 不一致")
    idx = d / "INDEX.md"
    if not idx.exists():
        issues.append("INDEX.md 缺失")
    elif idx.read_text(encoding="utf-8").strip() != render_index(
            pkgs, data.get("mode", "strict")).strip():
        issues.append("INDEX.md 内容与 state 不一致")
    for f in d.glob("*.md"):
        if f.name != "INDEX.md" and f.stem not in pkgs:
            issues.append(f"{f.name}: 孤儿任务卡（state 中已无此包）")
    return issues


def current_branch(cwd=None) -> str:
    return git(["rev-parse", "--abbrev-ref", "HEAD"], cwd=cwd, check=False) or "—"


def current_head(cwd=None) -> str:
    return git(["rev-parse", "--short=8", "HEAD"], cwd=cwd, check=False) or "—"


def branch_exists(name: str, root: Path) -> bool:
    return bool(git(["rev-parse", "--verify", "--quiet", f"refs/heads/{name}"],
                    cwd=str(root), check=False))


def worktree_map(root: Path) -> dict[str, str]:
    """返回 {规范化路径: 分支名或 detached}。"""
    out = git(["worktree", "list", "--porcelain"], cwd=str(root), check=False)
    result: dict[str, str] = {}
    cur: str | None = None
    for line in out.splitlines():
        if line.startswith("worktree "):
            cur = str(Path(line[9:]).resolve())
            result[cur] = ""
        elif line.startswith("branch ") and cur:
            result[cur] = line[7:].replace("refs/heads/", "")
        elif line.startswith("detached") and cur:
            result[cur] = "(detached)"
    return result


# ---------------- 状态读写 ----------------

def empty_state() -> dict:
    return {"version": SCHEMA_VERSION, "mode": "strict", "packages": {}, "updatedAt": None}


def load_state(root: Path) -> dict:
    p = state_path(root)
    if not p.exists():
        raise BindingError(f"绑定仓库未初始化：{p}\n请先运行：binding.py init")
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise BindingError(f"state.json 解析失败：{exc}")
    if not isinstance(data.get("packages"), dict):
        raise BindingError("state.json 结构异常：缺少 packages 字典")
    data.setdefault("version", SCHEMA_VERSION)
    data.setdefault("mode", "strict")
    return data


def save_state(root: Path, data: dict, sync: bool = True) -> None:
    """写入 state.json。sync=True 时同步重建台账，保证台账始终反映最新状态。"""
    import datetime
    p = state_path(root)
    p.parent.mkdir(parents=True, exist_ok=True)
    data["updatedAt"] = datetime.datetime.now().astimezone().isoformat(timespec="seconds")
    tmp = p.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, p)
    if sync:
        try:
            sync_ledger(root, data)
        except OSError as exc:
            # 台账是派生视图，写失败不应阻断主流程，但要显式告警
            sys.stderr.write(f"[package-binding] 警告：台账同步失败：{exc}\n")


class StateLock:
    """跨进程互斥：多 Agent 并发写入时避免互相覆盖。"""

    def __init__(self, root: Path):
        self.lock_path = state_path(root).with_suffix(".lock")
        self.fh = None

    def __enter__(self):
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        self.fh = open(self.lock_path, "a+")
        if LOCK_MODE == "flock":
            fcntl.flock(self.fh.fileno(), fcntl.LOCK_EX)
        elif LOCK_MODE == "msvcrt":
            self.fh.seek(0)
            msvcrt.locking(self.fh.fileno(), msvcrt.LK_LOCK, 1)
        else:
            sys.stderr.write(
                "[package-binding] 警告：当前平台无可用文件锁，"
                "并发写入不做互斥保护。请勿多 Agent 同时操作同一仓库。\n")
        return self

    def __exit__(self, *exc):
        if self.fh:
            if LOCK_MODE == "flock":
                fcntl.flock(self.fh.fileno(), fcntl.LOCK_UN)
            elif LOCK_MODE == "msvcrt":
                self.fh.seek(0)
                try:
                    msvcrt.locking(self.fh.fileno(), msvcrt.LK_UNLCK, 1)
                except OSError:
                    pass
            self.fh.close()
        return False


# ---------------- 轮次（幂等） ----------------

def round_key(r: dict) -> str:
    return f"{r.get('role', '')}#{r.get('no', '')}"


def upsert_round(rec: dict, entry: dict) -> str:
    """按 role#no 幂等写入轮次。返回 'inserted' 或 'updated'。"""
    rounds = rec.setdefault("rounds", [])
    key = round_key(entry)
    for i, r in enumerate(rounds):
        if round_key(r) == key:
            rounds[i] = {**r, **entry}
            return "updated"
    rounds.append(entry)
    return "inserted"


def next_round_no(rec: dict, role: str) -> str:
    nos = [r.get("no") for r in rec.get("rounds", []) if r.get("role") == role]
    nums = [int(n) for n in nos if str(n).isdigit()]
    return str(max(nums) + 1 if nums else 1)


def now_iso() -> str:
    import datetime
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


# ---------------- 路径规划 ----------------

def plan_worktree(root: Path, pkg_id: str, role: str, mode: str) -> Path:
    """按角色规划工作树路径：<仓库父目录>/<仓库名>-wt/<dev|acc>/<包ID>[-role]。

    默认建在主仓**同级**目录，不落在仓内，因此不会污染主仓 git status，
    也无需维护 .git/info/exclude。跨卷或需仓内布局时用 --worktree /
    --inside-repo 显式覆盖。
    """
    sub = "dev" if role in ("dev", "audit") else "acc"
    name = pkg_id if role == "dev" else f"{pkg_id}-{role}"
    return (root.parent / f"{root.name}-wt" / sub / name).resolve()


def plan_worktree_inside(root: Path, pkg_id: str, role: str) -> Path:
    """仓内布局（需配合 ensure_exclude 使用）。"""
    sub = "dev" if role in ("dev", "audit") else "acc"
    name = pkg_id if role == "dev" else f"{pkg_id}-{role}"
    return (root / "worktrees" / sub / name).resolve()


EXCLUDE_MARK = "# package-binding worktrees (added by binding.py)"


def ensure_exclude(root: Path, worktree: Path) -> list[str]:
    """当工作树位于仓内时，把顶层目录写入 .git/info/exclude，避免污染 git status。

    幂等：规则已存在则不改动。返回本次新增的规则列表（空表示无需变更）。
    """
    try:
        rel = worktree.resolve().relative_to(root.resolve())
    except ValueError:
        return []  # 工作树不在仓内，无需 exclude

    rule = "/" + str(rel).replace(os.sep, "/").split("/")[0] + "/"
    info_dir = common_dir(root) / "info"
    info_dir.mkdir(parents=True, exist_ok=True)
    exclude = info_dir / "exclude"
    text = exclude.read_text(encoding="utf-8") if exclude.exists() else ""

    if any(line.strip() == rule for line in text.splitlines()):
        return []

    buf = []
    if text and not text.endswith("\n"):
        buf.append("")
    if EXCLUDE_MARK not in text:
        buf.append(EXCLUDE_MARK)
    buf.append(rule)
    with open(exclude, "a", encoding="utf-8") as f:
        f.write("\n".join(buf) + "\n")
    return [rule]


def plan_branch(pkg_id: str, role: str, branch_prefix: str) -> str:
    if role == "dev":
        return f"{branch_prefix}/{pkg_id}"
    if role == "acc":
        return f"verify/{pkg_id}-acc"
    return f"integrate/{pkg_id}"


# ---------------- 子命令 ----------------

def cmd_init(args) -> dict:
    root = repo_root(args.repo)
    p = state_path(root)
    if p.exists() and not args.force:
        return {"result": "exists", "state": str(p),
                "message": "绑定仓库已存在，未做修改（如需重置请加 --force）"}
    data = empty_state()
    data["mode"] = args.mode
    data["repo"] = str(root)
    save_state(root, data)
    return {"result": "initialized", "state": str(p), "repo": str(root), "mode": args.mode}


def cmd_open(args) -> dict:
    root = repo_root(args.repo)
    if not ID_RE.match(args.id):
        raise BindingError(f"包 ID 非法「{args.id}」：只允许字母、数字、点、下划线、连字符，且以字母数字开头")

    with StateLock(root):
        data = load_state(root)
        pkgs = data["packages"]
        if args.id in pkgs:
            raise BindingError(f"包已存在：{args.id}（如需更新请用 round / handoff 等子命令）")

        branch = args.branch or plan_branch(args.id, "dev", args.branch_prefix)
        if args.worktree:
            worktree = Path(args.worktree).expanduser().resolve()
        elif args.inside_repo:
            worktree = plan_worktree_inside(root, args.id, "dev")
        else:
            worktree = plan_worktree(root, args.id, "dev", data["mode"])

        warnings: list[str] = []
        exclude_rules: list[str] = []
        action = "registered"

        if args.no_worktree:
            worktree_str = ""
            warnings.append("已按 --no-worktree 跳过工作树创建，仅登记路径")
        else:
            if branch_exists(branch, root):
                raise BindingError(
                    f"分支 {branch} 已存在。若为断点续做，请确认是否复用；"
                    f"否则改用 --branch 指定其它分支名")
            if worktree.exists():
                raise BindingError(f"工作树路径已存在：{worktree}")
            base = args.base or current_branch(root)
            worktree.parent.mkdir(parents=True, exist_ok=True)
            git(["worktree", "add", "-b", branch, str(worktree), base], cwd=str(root))
            worktree_str = str(worktree)
            action = "worktree_created"
            exclude_rules = ensure_exclude(root, worktree)

        session = args.session or f"{args.id}-dev-{now_iso()[:10].replace('-', '')}"
        rec = {
            "id": args.id,
            "title": args.title or args.id,
            "need": args.need or "",
            "owner": args.owner or "",
            "status": "DEV_WIP" if not args.no_start else "待开始",
            "mode": data["mode"],
            "branch": branch,
            "worktree": worktree_str,
            "session": session,
            "accSession": "",
            "commit": "",
            "done": [],
            "tests": [],
            "blockers": [],
            "next": "",
            "rounds": [],
            "registration": {
                "domain": args.domain,
                "at": now_iso(),
                "by": args.owner or "user",
                "basis": "binding.py open",
            },
            "createdAt": now_iso(),
            "updatedAt": now_iso(),
            "rev": 1,
        }
        pkgs[args.id] = rec
        save_state(root, data)

    return {"result": action, "id": args.id, "branch": branch,
            "worktree": worktree_str or "—", "session": session,
            "exclude_added": exclude_rules, "warnings": warnings}


def _get(root: Path, data: dict, pkg_id: str) -> dict:
    if pkg_id not in data["packages"]:
        raise BindingError(f"包不存在：{pkg_id}（可用 binding.py status 查看全部）")
    return data["packages"][pkg_id]


def _require_sha(sha: str) -> str:
    s = (sha or "").strip()
    if not SHA_RE.match(s):
        raise BindingError(f"提交 SHA 格式异常「{sha}」：应为 7-40 位十六进制，无提交填 N/A")
    return s


def _transition(rec: dict, target: str, pkg_id: str) -> None:
    """校验状态流转合法性。严格模式下不允许跳步（如 DEV_DONE 直接进 ACCEPTED）。"""
    cur = rec.get("status", "待开始")
    if rec.get("mode", "strict") != "strict":
        rec["status"] = target
        return
    allowed = STRICT_FLOW.get(cur)
    if allowed is None:
        raise BindingError(f"包 {pkg_id} 状态「{cur}」不在严格状态机中，无法流转")
    if target not in allowed:
        raise BindingError(
            f"非法流转：{pkg_id} 当前「{cur}」→「{target}」"
            f"（严格模式允许的目标：{sorted(allowed) or '无，已是终态'}）")
    rec["status"] = target


def cmd_handoff(args) -> dict:
    """开发交棒：登记 DEV_DONE，产出验收会话建议名。不创建验收会话本身。"""
    root = repo_root(args.repo)
    with StateLock(root):
        data = load_state(root)
        rec = _get(root, data, args.id)
        if rec["status"] in ("INTEGRATED", "已取消"):
            raise BindingError(f"包 {args.id} 已处于终态「{rec['status']}」，不可再交棒")
        if args.session and args.session == rec.get("session"):
            raise BindingError(
                "交棒会话与开发会话相同。验收必须由全新独立会话执行——"
                "这是本 skill 的核心约束，不可绕过")

        sha = _require_sha(args.sha)
        dtest = (args.tests or "").strip()
        if not dtest and not args.allow_no_test:
            raise BindingError(
                "开发交棒必须登记单元测试结果（--tests）。\n"
                "例如：--tests \"unit 42/42 pass｜tsc 0\"\n"
                "确无测试可跑（纯文档/纯配置改动）时加 --allow-no-test 并说明原因，"
                "该豁免会记入台账审计。")
        # 幂等：不传 --no 时按"本次是否已交棒"推断轮次，显式 --no 才逐字比对。
        # 若末轮已是 dev 且状态仍为 DEV_DONE，说明同一交棒被重复提交，
        # 应落到幂等分支而不是自动递增出一个新轮次号。
        if args.no:
            want_no = str(args.no)
        else:
            dev_rounds = [r for r in rec.get("rounds", []) if r.get("role") == "dev"]
            if dev_rounds and rec["status"] == "DEV_DONE":
                want_no = str(dev_rounds[-1].get("no", ""))
            else:
                want_no = next_round_no(rec, "dev")
        entry = {
            "role": "dev",
            "no": want_no,
            "at": now_iso(),
            "sha": sha,
            "tree": args.tree or "",
            "gates": args.gates or "",
            "tests": dtest,
            "testWaived": bool(args.allow_no_test and not dtest),
            "result": "DEV_DONE",
            "note": args.note or "",
        }
        # 幂等：同一 dev#no 已存在时直接跳过，不重复写入、不改状态
        if any(round_key(r) == round_key(entry) for r in rec.get("rounds", [])):
            return {"result": "duplicate_skipped", "id": args.id,
                    "status": rec["status"], "dev_round": round_key(entry),
                    "message": "该开发轮次已登记，未重复写入，状态未变"}
        op = upsert_round(rec, entry)
        rec["commit"] = sha
        _transition(rec, "DEV_DONE", args.id)
        if args.next:
            rec["next"] = args.next
        rec["updatedAt"] = now_iso()
        rec["rev"] = int(rec.get("rev", 0)) + 1
        save_state(root, data)

    acc_name = rec.get("accSession") or f"acc-{args.id}-{entry['no']}"
    reuse = bool(rec.get("accSession"))
    return {"result": op, "id": args.id, "status": "DEV_DONE",
            "dev_round": round_key(entry),
            "suggested_acc_session": acc_name,
            "acc_session_reused": reuse,
            "next_step": (f"返修后由原验收会话复验：binding.py accept {args.id} --session {acc_name}"
                          if reuse else
                          f"新建独立验收会话后执行：binding.py accept {args.id} --session {acc_name}"),
            "state": str(state_path(root))}


def _sync_acc_worktree(root: Path, acc_wt: Path, dev_branch: str) -> str:
    """把已存在的验收工作树快进到开发分支最新提交。

    仅在满足以下全部条件时执行，否则保持原状并返回空串：
      - 开发分支存在
      - 验收树工作区干净（无未提交改动，避免覆盖验收中的改动）
      - 验收分支是开发分支的祖先（可快进，不做 merge/rebase）
    返回快进后的短 SHA。
    """
    if not dev_branch:
        return ""
    if not branch_exists(dev_branch, root):
        return ""
    # 工作区必须干净
    if git(["status", "--porcelain"], cwd=str(acc_wt), check=False).strip():
        return ""

    acc_head = git(["rev-parse", "HEAD"], cwd=str(acc_wt), check=False)
    dev_head = git(["rev-parse", f"refs/heads/{dev_branch}"], cwd=str(root), check=False)
    if not acc_head or not dev_head or acc_head == dev_head:
        return ""
    # 仅当 acc_head 是 dev_head 的祖先时才快进
    r = subprocess.run(["git", "merge-base", "--is-ancestor", acc_head, dev_head],
                       cwd=str(root), capture_output=True, text=True)
    if r.returncode != 0:
        return ""
    git(["merge", "--ff-only", dev_head], cwd=str(acc_wt))
    return git(["rev-parse", "--short=8", "HEAD"], cwd=str(acc_wt), check=False)


def cmd_accept(args) -> dict:
    """登记独立验收会话，并（默认）为其创建独立验收工作树。"""
    root = repo_root(args.repo)
    with StateLock(root):
        data = load_state(root)
        rec = _get(root, data, args.id)
        if rec["status"] not in ("DEV_DONE", "ACCEPTING"):
            raise BindingError(
                f"包 {args.id} 当前状态「{rec['status']}」，尚未 DEV_DONE，不能进入验收")
        if args.session == rec.get("session"):
            raise BindingError(
                f"验收会话「{args.session}」与开发会话相同。"
                "严格模式下验收必须由独立会话承担，否则独立性失效")
        if rec.get("accSession") and rec["accSession"] != args.session and not args.replace:
            raise BindingError(
                f"该包已有验收会话「{rec['accSession']}」。"
                "返修后应由原验收会话复验；确需更换请加 --replace")

        warnings: list[str] = []
        exclude_rules: list[str] = []
        acc_wt = ""
        if not args.no_worktree:
            acc_branch = rec.get("accBranch") or plan_branch(args.id, "acc", "verify")
            if args.worktree:
                acc_wt_path = Path(args.worktree).expanduser().resolve()
            elif args.inside_repo:
                acc_wt_path = plan_worktree_inside(root, args.id, "acc")
            else:
                acc_wt_path = plan_worktree(root, args.id, "acc", data["mode"])
            if acc_wt_path.exists():
                acc_wt = str(acc_wt_path)
                rec["accBranch"] = acc_branch
                rec["accWorktree"] = acc_wt
                # 返修复验：验收树必须同步到开发分支最新提交，否则会对着旧代码误判
                synced = _sync_acc_worktree(root, acc_wt_path, rec.get("branch", ""))
                if synced:
                    warnings.append(f"验收工作树已快进到开发分支最新提交：{synced}")
                else:
                    warnings.append(f"验收工作树已存在，复用未重建：{acc_wt_path}")
            else:
                base = rec.get("branch") or current_branch(root)
                acc_wt_path.parent.mkdir(parents=True, exist_ok=True)
                git(["worktree", "add", "-b", acc_branch, str(acc_wt_path), base],
                    cwd=str(root))
                acc_wt = str(acc_wt_path)
                rec["accBranch"] = acc_branch
                rec["accWorktree"] = acc_wt
                exclude_rules = ensure_exclude(root, acc_wt_path)
        else:
            warnings.append("已按 --no-worktree 跳过验收工作树创建")

        rec["accSession"] = args.session
        # 返修复验时包已处于 ACCEPTING，不重复流转；仅刷新工作树与时间戳
        if rec["status"] != "ACCEPTING":
            _transition(rec, "ACCEPTING", args.id)
        rec["updatedAt"] = now_iso()
        rec["rev"] = int(rec.get("rev", 0)) + 1
        save_state(root, data)

    return {"result": "accepting", "id": args.id, "status": "ACCEPTING",
            "dev_session": rec.get("session"), "acc_session": args.session,
            "acc_branch": rec.get("accBranch", ""),
            "acc_worktree": rec.get("accWorktree", "") or "—",
            "exclude_added": exclude_rules, "warnings": warnings}


def cmd_verdict(args) -> dict:
    """验收结论。PASS → ACCEPTED；FAIL → 退回 DEV_WIP 由原开发会话返修。"""
    root = repo_root(args.repo)
    with StateLock(root):
        data = load_state(root)
        rec = _get(root, data, args.id)
        if rec["status"] != "ACCEPTING":
            raise BindingError(f"包 {args.id} 当前状态「{rec['status']}」，不在验收中")

        passed = args.result.upper() == "PASS"
        modules = [m.strip() for m in (args.modules or "").split(",") if m.strip()]
        # 验收覆盖度：PASS 时必须说明测了哪些受影响模块
        if passed and not modules and not args.allow_no_module:
            raise BindingError(
                "验收 PASS 必须登记受影响模块的覆盖情况（--modules）。\n"
                "例如：--modules \"order,pricing,api-contract\"\n"
                "验收要尽量覆盖全部受影响模块，不只跑原有用例。\n"
                "确无下游影响时加 --allow-no-module 并说明理由，该豁免会记入台账。")
        atest = (args.tests or "").strip()
        if passed and not atest and not args.allow_no_test:
            raise BindingError(
                "验收 PASS 必须登记实际执行的测试证据（--tests）。\n"
                "例如：--tests \"affected 38/38 pass｜regression 156/156\"\n"
                "确无测试可跑时加 --allow-no-test 并说明原因。")
        entry = {
            "role": "acc",
            "no": args.no or next_round_no(rec, "acc"),
            "at": now_iso(),
            "sha": args.sha or "",
            "tree": args.tree or "",
            "gates": args.gates or "",
            "tests": atest,
            "modules": modules,
            "testWaived": bool(passed and args.allow_no_test and not atest),
            "moduleWaived": bool(passed and args.allow_no_module and not modules),
            "result": "PASS" if passed else "FAIL",
            "note": args.note or "",
        }
        op = upsert_round(rec, entry)
        if passed:
            _transition(rec, "ACCEPTED", args.id)
        else:
            _transition(rec, "DEV_WIP", args.id)
            rec["commit"] = ""
        rec["updatedAt"] = now_iso()
        rec["rev"] = int(rec.get("rev", 0)) + 1
        save_state(root, data)

    return {"result": op, "id": args.id, "verdict": "PASS" if passed else "FAIL",
            "status": rec["status"],
            "next_step": ("等待用户显式授权后执行 binding.py integrate ... --authorize"
                          if passed else "退回开发会话返修，完成后重新 handoff；原验收会话复验")}


def cmd_integrate(args) -> dict:
    """正式集成：必须显式 --authorize，防止验收会话自行合并。"""
    if not args.authorize:
        raise BindingError(
            "正式集成需用户显式授权。请确认已获授权后加 --authorize 重试")
    root = repo_root(args.repo)
    with StateLock(root):
        data = load_state(root)
        rec = _get(root, data, args.id)
        if rec["status"] != "ACCEPTED":
            raise BindingError(
                f"包 {args.id} 当前状态「{rec['status']}」，仅 ACCEPTED 状态可进入正式集成")

        # 集成回归：合入基线前必须跑全量回归，防止单包通过但整体破坏
        regression = (args.regression or "").strip()
        if not regression and not args.allow_no_regression:
            raise BindingError(
                "正式集成必须登记回归测试结果（--regression）。\n"
                "例如：--regression \"full 412/412 pass｜smoke 8/8\"\n"
                "集成阶段跑的是基线全量回归，而非单包用例——这是三道测试防线的最后一道。\n"
                "确无回归可跑（纯文档/纯配置包）时加 --allow-no-regression 并说明原因。")
        entry = {
            "role": "integ",
            "no": args.no or next_round_no(rec, "integ"),
            "at": now_iso(),
            "sha": args.sha or "",
            "tree": args.tree or "",
            "gates": args.gates or "",
            "tests": regression,
            "regressionWaived": bool(args.allow_no_regression and not regression),
            "result": "INTEGRATING",
            "note": args.note or "",
        }
        op = upsert_round(rec, entry)
        _transition(rec, "INTEGRATING", args.id)
        rec["updatedAt"] = now_iso()
        rec["rev"] = int(rec.get("rev", 0)) + 1
        save_state(root, data)

    return {"result": op, "id": args.id, "status": "INTEGRATING",
            "integ_round": round_key(entry),
            "next_step": "合并完成后执行：binding.py close <id> --merge <merge-sha>"}


def cmd_close(args) -> dict:
    """集成完成收口。可选回收工作树（归档不等于删除分支——默认保留分支）。"""
    root = repo_root(args.repo)
    removed: list[str] = []
    warnings: list[str] = []
    with StateLock(root):
        data = load_state(root)
        rec = _get(root, data, args.id)
        if rec["status"] not in ("INTEGRATING", "ACCEPTED"):
            raise BindingError(f"包 {args.id} 当前状态「{rec['status']}」，不可收口")
        if rec["status"] == "ACCEPTED" and not args.force:
            raise BindingError("尚未进入 INTEGRATING，不能直接收口。如确需强制收口请加 --force")

        if args.sha:
            entry = {
                "role": "integ", "no": args.no or next_round_no(rec, "integ"),
                "at": now_iso(), "sha": _require_sha(args.sha), "tree": args.tree or "",
                "gates": args.gates or "", "result": "INTEGRATED", "note": "",
            }
            upsert_round(rec, entry)
            rec["commit"] = args.sha

        targets = []
        if rec.get("worktree"):
            targets.append((rec.get("branch", ""), rec["worktree"], "worktree"))
        if rec.get("accWorktree"):
            targets.append((rec.get("accBranch", ""), rec["accWorktree"], "accWorktree"))

        if args.reclaim:
            for branch, wt, key in targets:
                if wt and Path(wt).exists():
                    r = subprocess.run(["git", "worktree", "remove", wt],
                                       cwd=str(root), capture_output=True, text=True)
                    if r.returncode != 0:
                        warnings.append(f"工作树回收失败（可能有未提交改动）：{wt}")
                    else:
                        removed.append(wt)
                        rec[key] = ""
        _transition(rec, "INTEGRATED", args.id)
        rec["updatedAt"] = now_iso()
        rec["rev"] = int(rec.get("rev", 0)) + 1
        save_state(root, data)

    return {"result": "integrated", "id": args.id, "status": "INTEGRATED",
            "reclaimed": removed, "warnings": warnings,
            "branches_kept": [rec.get("branch"), rec.get("accBranch")],
            "note": "归档不等于删除分支；分支保留由用户决定"}


def cmd_round(args) -> dict:
    """通用轮次留痕（用于临时补记，主流程优先用 handoff/verdict/integrate）。"""
    root = repo_root(args.repo)
    if args.role not in ROLES:
        raise BindingError(f"role 必须是 {'/'.join(ROLES)}")
    with StateLock(root):
        data = load_state(root)
        rec = _get(root, data, args.id)
        entry = {
            "role": args.role,
            "no": args.no or next_round_no(rec, args.role),
            "at": now_iso(),
            "sha": _require_sha(args.sha) if args.sha else "",
            "tree": args.tree or "",
            "gates": args.gates or "",
            "result": args.result or "",
            "note": args.note or "",
        }
        op = upsert_round(rec, entry)
        if args.status:
            rec["status"] = args.status
        rec["updatedAt"] = now_iso()
        rec["rev"] = int(rec.get("rev", 0)) + 1
        save_state(root, data)
    return {"result": op, "id": args.id, "round": round_key(entry), "status": rec["status"]}


def _compliance(rec: dict, root: Path) -> list[str]:
    """单个包的绑定合规问题清单（空列表表示合规）。"""
    issues: list[str] = []
    status = rec.get("status", "")
    if not rec.get("branch"):
        issues.append("分支字段为空")
    if not rec.get("session"):
        issues.append("开发会话字段为空")

    strict = rec.get("mode", "strict") == "strict"
    if strict:
        need_acc = status in ("ACCEPTING", "ACCEPTED", "INTEGRATING", "INTEGRATED")
        if need_acc and not rec.get("accSession"):
            issues.append(f"状态 {status} 但缺验收会话")
        if rec.get("accSession") and rec["accSession"] == rec.get("session"):
            issues.append("验收会话与开发会话相同（独立性失效）")

    # 工作树真实性：路径存在则必须在 git worktree list 中注册
    if rec.get("worktree"):
        wt = Path(rec["worktree"])
        if not wt.exists():
            issues.append(f"工作树路径不存在：{wt}")
        else:
            reg = worktree_map(root)
            if str(wt.resolve()) not in reg:
                issues.append(f"工作树未在 git worktree list 注册：{wt}")
            elif rec.get("branch") and reg.get(str(wt.resolve())) != rec["branch"]:
                issues.append(
                    f"工作树所在分支({reg.get(str(wt.resolve()))})与记录分支({rec['branch']})不一致")

    # 轮次连续性：dev 有 handoff 但无 acc 轮次时，只能停在校验前状态
    roles_seen = {r.get("role") for r in rec.get("rounds", [])}
    if status in ("ACCEPTED", "INTEGRATING", "INTEGRATED") and "acc" not in roles_seen:
        issues.append(f"状态 {status} 但无 acc 轮次留痕")
    if status in ("INTEGRATING", "INTEGRATED") and "integ" not in roles_seen:
        issues.append(f"状态 {status} 但无 integ 轮次留痕")
    return issues


def cmd_status(args) -> dict:
    root = repo_root(args.repo)
    data = load_state(root)
    pkgs = data["packages"]
    if args.id:
        rec = _get(root, data, args.id)
        return {"result": "ok", "mode": data.get("mode"), "state": str(state_path(root)),
                "package": rec, "issues": _compliance(rec, root)}
    rows = []
    for pid, rec in sorted(pkgs.items()):
        rounds = rec.get("rounds", [])
        rows.append({
            "id": pid,
            "title": rec.get("title"),
            "status": rec.get("status"),
            "branch": rec.get("branch"),
            "worktree": rec.get("worktree") or "—",
            "dev_session": rec.get("session"),
            "acc_session": rec.get("accSession") or "—",
            "rounds": " ".join(round_key(r) for r in rounds) or "—",
            "issues": len(_compliance(rec, root)),
        })
    return {"result": "ok", "mode": data.get("mode"), "count": len(rows), "packages": rows}


def cmd_check(args) -> dict:
    root = repo_root(args.repo)
    data = load_state(root)
    issues: dict[str, list[str]] = {}
    for pid, rec in data["packages"].items():
        got = _compliance(rec, root)
        if got:
            issues[pid] = got
    drift = ledger_drift(root, data)
    return {"ok": not issues and not drift, "repo": str(root),
            "state": str(state_path(root)), "ledger": str(ledger_dir(root)),
            "packages": len(data["packages"]),
            "problem_packages": len(issues), "issues": issues,
            "ledger_drift": drift,
            "hint": "台账漂移可运行 binding.py ledger --rebuild 修复" if drift else None}


def cmd_ledger(args) -> dict:
    """查看或重建开发台账。"""
    root = repo_root(args.repo)
    data = load_state(root)
    d = ledger_dir(root)
    if args.rebuild:
        written = sync_ledger(root, data)
        return {"result": "rebuilt", "ledger": str(d),
                "packages": len(data["packages"]), "files": written}
    drift = ledger_drift(root, data)
    if not d.exists():
        return {"ok": False, "ledger": str(d), "error": "台账尚未生成",
                "hint": "运行 binding.py ledger --rebuild"}
    return {"result": "ok", "ledger": str(d),
            "packages": len(data["packages"]),
            "index": str(d / "INDEX.md"),
            "drift": drift,
            "in_sync": not drift}


def cmd_export(args) -> dict:
    """导出为通用 workboard 兼容结构，便于迁移。"""
    root = repo_root(args.repo)
    data = load_state(root)
    out = {"version": data.get("version"), "packages": copy.deepcopy(data["packages"])}
    if args.out:
        Path(args.out).expanduser().write_text(
            json.dumps(out, ensure_ascii=False, indent=2), encoding="utf-8")
        return {"result": "exported", "path": str(Path(args.out).expanduser()), "packages": len(out["packages"])}
    return out


# ---------------- CLI ----------------

def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="binding.py", description="工作包五元组绑定与生命周期管理")
    ap.add_argument("--repo", default=None, help="仓库路径，默认取 cwd")
    sub = ap.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("init", help="初始化绑定仓库")
    s.add_argument("--mode", default="strict", choices=["strict", "simple"])
    s.add_argument("--force", action="store_true", help="覆盖已有状态（危险）")
    s.set_defaults(fn=cmd_init)

    s = sub.add_parser("open", help="建包并创建工作树")
    s.add_argument("id")
    s.add_argument("--title", default=None)
    s.add_argument("--need", default=None)
    s.add_argument("--owner", default=None)
    s.add_argument("--branch", default=None)
    s.add_argument("--branch-prefix", default="feat")
    s.add_argument("--worktree", default=None)
    s.add_argument("--base", default=None, help="从哪个分支切出，默认当前分支")
    s.add_argument("--session", default=None, help="开发会话标识")
    s.add_argument("--domain", default="formal", choices=["formal", "process"])
    s.add_argument("--no-worktree", action="store_true", help="只登记不创建")
    s.add_argument("--inside-repo", action="store_true",
                   help="工作树建在仓内 worktrees/（自动写 .git/info/exclude）")
    s.add_argument("--no-start", action="store_true", help="保持待开始，不自动进入开发中")
    s.set_defaults(fn=cmd_open)

    s = sub.add_parser("handoff", help="开发交棒（登记 DEV_DONE）")
    s.add_argument("id")
    s.add_argument("--sha", required=True)
    s.add_argument("--tree", default=None)
    s.add_argument("--gates", default=None)
    s.add_argument("--tests", default=None,
                   help="已执行的单元测试证据，如 \"unit 42/42 pass｜tsc 0\"")
    s.add_argument("--allow-no-test", dest="allow_no_test", action="store_true",
                   help="豁免单元测试登记（纯文档/配置改动），记入台账审计")
    s.add_argument("--note", default=None)
    s.add_argument("--no", default=None)
    s.add_argument("--session", default=None, help="交出方会话，用于断言与开发会话一致")
    s.add_argument("--next", dest="next", default=None)
    s.set_defaults(fn=cmd_handoff)

    s = sub.add_parser("accept", help="登记独立验收会话并创建验收工作树")
    s.add_argument("id")
    s.add_argument("--session", required=True)
    s.add_argument("--worktree", default=None)
    s.add_argument("--no-worktree", action="store_true")
    s.add_argument("--inside-repo", action="store_true",
                   help="验收工作树建在仓内 worktrees/（自动写 .git/info/exclude）")
    s.add_argument("--replace", action="store_true", help="替换已有验收会话")
    s.set_defaults(fn=cmd_accept)

    s = sub.add_parser("verdict", help="验收结论 PASS / FAIL")
    s.add_argument("id")
    s.add_argument("--result", required=True, choices=["PASS", "FAIL", "pass", "fail"])
    s.add_argument("--sha", default=None)
    s.add_argument("--tree", default=None)
    s.add_argument("--gates", default=None)
    s.add_argument("--modules", default=None,
                   help="受影响模块清单（逗号分隔），如 \"order,pricing,api-contract\"")
    s.add_argument("--tests", default=None,
                   help="实际执行的测试证据，如 \"affected 38/38 pass｜regression 156/156\"")
    s.add_argument("--allow-no-module", dest="allow_no_module", action="store_true",
                   help="豁免受影响模块登记（确无下游影响），记入台账")
    s.add_argument("--allow-no-test", dest="allow_no_test", action="store_true",
                   help="豁免验收测试登记，记入台账")
    s.add_argument("--note", default=None)
    s.add_argument("--no", default=None)
    s.set_defaults(fn=cmd_verdict)

    s = sub.add_parser("integrate", help="正式集成（需 --authorize）")
    s.add_argument("id")
    s.add_argument("--authorize", action="store_true")
    s.add_argument("--sha", default=None)
    s.add_argument("--tree", default=None)
    s.add_argument("--gates", default=None)
    s.add_argument("--regression", default=None,
                   help="基线全量回归结果，如 \"full 412/412 pass｜smoke 8/8\"")
    s.add_argument("--allow-no-regression", dest="allow_no_regression",
                   action="store_true",
                   help="豁免回归登记（纯文档/配置包），记入台账")
    s.add_argument("--note", default=None)
    s.add_argument("--no", default=None)
    s.set_defaults(fn=cmd_integrate)

    s = sub.add_parser("close", help="集成完成收口")
    s.add_argument("id")
    s.add_argument("--sha", default=None, help="merge 提交 SHA")
    s.add_argument("--tree", default=None)
    s.add_argument("--gates", default=None)
    s.add_argument("--no", default=None)
    s.add_argument("--reclaim", action="store_true", help="回收工作树（分支保留）")
    s.add_argument("--force", action="store_true")
    s.set_defaults(fn=cmd_close)

    s = sub.add_parser("round", help="通用轮次留痕")
    s.add_argument("id")
    s.add_argument("--role", required=True)
    s.add_argument("--no", default=None)
    s.add_argument("--sha", default=None)
    s.add_argument("--tree", default=None)
    s.add_argument("--gates", default=None)
    s.add_argument("--result", default=None)
    s.add_argument("--note", default=None)
    s.add_argument("--status", default=None)
    s.set_defaults(fn=cmd_round)

    s = sub.add_parser("status", help="查看绑定状态")
    s.add_argument("id", nargs="?")
    s.set_defaults(fn=cmd_status)

    s = sub.add_parser("check", help="一致性校验（含台账漂移）")
    s.set_defaults(fn=cmd_check)

    s = sub.add_parser("ledger", help="查看/重建开发台账")
    s.add_argument("--rebuild", action="store_true", help="按 state 重建全部台账文件")
    s.set_defaults(fn=cmd_ledger)

    s = sub.add_parser("export", help="导出为 workboard 兼容格式")
    s.add_argument("--out", default=None)
    s.set_defaults(fn=cmd_export)
    return ap


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    try:
        payload = args.fn(args)
    except BindingError as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2))
        return 2
    payload.setdefault("ok", True)
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0 if payload.get("ok", True) else 1


if __name__ == "__main__":
    sys.exit(main())
