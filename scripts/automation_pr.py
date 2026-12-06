#!/usr/bin/env python3
"""把已重放到实时默认分支的受控提交发布为自动化 PR。"""

import argparse
import json
import os
import re
import subprocess
import sys

if __name__ == "__main__":
    from utils import anchor_cwd_to_repo_root

    anchor_cwd_to_repo_root()


SHA_RE = re.compile(r"^[0-9a-f]{40,64}$")
BRANCH_RE = re.compile(r"^automation/[a-z0-9][a-z0-9/-]{0,200}$")
GIT_AUTH = ("-c", "credential.helper=", "-c", "credential.helper=!gh auth git-credential")
PR_FIELDS = "number,state,headRefOid,url"


class AutomationPrError(RuntimeError):
    pass


def subprocess_runner(command):
    try:
        result = subprocess.run(command, capture_output=True, text=True, check=True, timeout=120)
    except subprocess.TimeoutExpired as exc:
        raise AutomationPrError(f"命令超时: {command[0]} {command[1]}") from exc
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or "").strip()
        raise AutomationPrError(f"命令失败: {command[0]} {command[1]}: {detail}") from exc
    except (OSError, UnicodeError) as exc:
        raise AutomationPrError(f"无法执行 {command[0]}: {exc}") from exc
    return result.stdout.strip()


def _json(raw, description):
    try:
        return json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise AutomationPrError(f"{description} 不是合法 JSON") from exc


def ensure_no_open_pr(repository, base_branch, head_branch, *, runner=None):
    run = runner or subprocess_runner
    raw = run([
        "gh", "pr", "list", "--repo", repository, "--state", "open", "--base", base_branch,
        "--head", head_branch, "--json", "number,url", "--limit", "2",
    ])
    entries = _json(raw, "开放 PR 查询")
    if not isinstance(entries, list) or any(not isinstance(entry, dict) for entry in entries):
        raise AutomationPrError("开放 PR 查询结果不是对象列表")
    if entries:
        raise AutomationPrError(f"自动化分支 {head_branch} 仍有开放 PR: {entries[0].get('url', '未知 URL')}")


def _view_pr(run, repository, locator):
    return _json(run([
        "gh", "pr", "view", str(locator), "--repo", repository, "--json", PR_FIELDS,
    ]), "PR 查询")


def publish_pr(repository, base_branch, head_branch, expected_base, allowed_paths, title, body, *, runner=None):
    if not SHA_RE.fullmatch(expected_base):
        raise AutomationPrError("expected_base 必须是完整提交 SHA")
    if not BRANCH_RE.fullmatch(head_branch) or ".." in head_branch or "//" in head_branch:
        raise AutomationPrError("自动化 head 分支格式无效")
    allowed = frozenset(allowed_paths)
    if not allowed:
        raise AutomationPrError("至少需要一个允许提交的路径")
    run = runner or subprocess_runner
    head_sha = run(["git", "rev-parse", "HEAD"]).strip()
    if not SHA_RE.fullmatch(head_sha):
        raise AutomationPrError("当前 HEAD 不是完整提交 SHA")
    merge_base = run(["git", "merge-base", expected_base, head_sha]).strip()
    if merge_base != expected_base:
        raise AutomationPrError("待发布提交没有重放到已核验的默认分支提交上")
    changed = run(["git", "diff", "--name-only", expected_base, head_sha, "--"]).splitlines()
    if not changed or any(path not in allowed for path in changed):
        raise AutomationPrError(f"待发布提交超出文件白名单: {sorted(set(changed) - allowed)}")

    ensure_no_open_pr(repository, base_branch, head_branch, runner=run)
    ref = f"refs/heads/{head_branch}"
    remote_raw = run(["git", *GIT_AUTH, "ls-remote", "--heads", "origin", ref])
    remote_entries = remote_raw.splitlines()
    if len(remote_entries) > 1:
        raise AutomationPrError("自动化分支的远端查询返回多个结果")
    remote_oid = None
    if remote_entries:
        fields = remote_entries[0].split("\t")
        if len(fields) != 2 or fields[1] != ref or not SHA_RE.fullmatch(fields[0]):
            raise AutomationPrError("自动化分支的远端查询结果无效")
        remote_oid = fields[0]
    push = ["git", *GIT_AUTH, "push"]
    if remote_oid:
        push.append(f"--force-with-lease={ref}:{remote_oid}")
    push.extend(["origin", f"{head_sha}:{ref}"])
    run(push)

    url = run([
        "gh", "pr", "create", "--repo", repository, "--base", base_branch, "--head", head_branch,
        "--title", title, "--body", body,
    ]).strip()
    created = _view_pr(run, repository, head_branch)
    number = created.get("number") if isinstance(created, dict) else None
    if (
        type(number) is not int or number <= 0 or created.get("headRefOid") != head_sha
        or created.get("state") != "OPEN"
    ):
        raise AutomationPrError("新建 PR 的编号或 HEAD 无法确认")
    return created.get("url") or url


def _parse_args(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repository", required=True)
    parser.add_argument("--base-branch", required=True)
    parser.add_argument("--head-branch", required=True)
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument("--check-only", action="store_true")
    modes.add_argument("--publish", action="store_true")
    parser.add_argument("--expected-base")
    parser.add_argument("--path", action="append", default=[])
    parser.add_argument("--title", default="chore: 更新自动化状态")
    parser.add_argument("--body", default="由默认分支可信工作流生成。")
    args = parser.parse_args(argv)
    if args.publish and not args.expected_base:
        parser.error("--publish 必须提供 --expected-base")
    if args.publish and not args.path:
        parser.error("--publish 至少提供一个 --path")
    return args


def main(argv=None):
    args = _parse_args(argv)
    if not os.environ.get("GH_TOKEN", "").strip():
        print("::error::GH_TOKEN 未设置", file=sys.stderr)
        return 1
    try:
        if args.check_only:
            ensure_no_open_pr(args.repository, args.base_branch, args.head_branch)
            print(f"自动化分支 {args.head_branch} 没有开放 PR")
        else:
            url = publish_pr(
                args.repository, args.base_branch, args.head_branch, args.expected_base,
                tuple(args.path), args.title, args.body,
            )
            print(url)
    except AutomationPrError as exc:
        print(f"::error::{exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
