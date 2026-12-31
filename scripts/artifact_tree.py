"""对账 `artifacts` 分支 tree 与本轮产物文件。

`.product-sha256` 标记只是声明，跳过产物推送前必须逐字节对账；
TXT 根目录的 `products.manifest` 仅用于发布校验，残留在分支里视为多余文件。

退出码：0 = 完全一致；10 = 内容不一致（调用方应重推）；2 = 无法完成对账
（调用方必须 fail-closed，不能当作一致或跳过）。
"""

import argparse
import hashlib
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from utils import (
    ARTIFACTS_GITIGNORE_NAME,
    ARTIFACTS_HASH_MARKER_NAME,
    DISTRIBUTION_FILES,
    anchor_cwd_to_repo_root,
)

MISMATCH_EXIT = 10
ERROR_EXIT = 2
REGULAR_BLOB_MODES = frozenset({"100644", "100755"})
DEFAULT_MARKER = ARTIFACTS_HASH_MARKER_NAME
GITIGNORE = ARTIFACTS_GITIGNORE_NAME
# 必须与 scripts/manifest.MANIFEST_NAME 一致；仅 TXT 根目录的清单豁免，嵌套同名文件仍对账。
MANIFEST_NAME = "products.manifest"


class TreeError(Exception):
    """无法完成对账；不代表内容一致，调用方必须 fail-closed。"""


@dataclass(frozen=True)
class TreeEntry:
    mode: str
    otype: str
    oid: str
    size: int | None
    path: str


def _git(*args):
    try:
        result = subprocess.run(["git", *args], capture_output=True, check=False)
    except OSError as exc:
        raise TreeError(f"无法执行 git {' '.join(args)}: {exc}") from exc
    if result.returncode != 0:
        detail = result.stderr.decode("utf-8", "replace").strip()
        raise TreeError(f"git {' '.join(args)} 失败（退出码 {result.returncode}）: {detail}")
    return result.stdout.decode("utf-8", "surrogateescape")


def repository_root():
    root = _git("rev-parse", "--show-toplevel").strip()
    if not root:
        raise TreeError("无法定位 git 工作区根目录")
    return Path(root).resolve()


def object_format():
    """按字节复算 blob 对象 ID 需要仓库实际对象格式（sha1/sha256）。"""
    name = _git("rev-parse", "--show-object-format").strip()
    if name not in ("sha1", "sha256"):
        raise TreeError(f"不支持的对象格式: {name!r}")
    return name


def list_tree(ref):
    output = _git("ls-tree", "-r", "-l", "-z", "--full-tree", ref)
    entries = []
    for record in output.split("\0"):
        if not record:
            continue
        meta, separator, path = record.partition("\t")
        if not separator or not path:
            raise TreeError(f"无法解析 tree 记录: {record!r}")
        parts = meta.split()
        if len(parts) != 4:
            raise TreeError(f"无法解析 tree 元数据: {meta!r}")
        mode, otype, oid, size = parts
        if size == "-":
            size_bytes = None
        else:
            try:
                size_bytes = int(size)
            except ValueError as exc:
                raise TreeError(f"无法解析 tree 条目大小: {meta!r}") from exc
        entries.append(TreeEntry(mode, otype, oid, size_bytes, path))
    return entries


def _root_key(path, root):
    try:
        return Path(path).resolve().relative_to(Path(root).resolve()).as_posix()
    except ValueError as exc:
        raise TreeError(f"本地产物不在工作区内: {path}") from exc


def collect_local_files(dirs, root):
    files = {}
    root = Path(root).resolve()
    for name in dirs:
        directory = Path(name)
        if directory.is_symlink():
            raise TreeError(f"本地产物目录是符号链接: {name}")
        if not directory.is_dir():
            raise TreeError(f"本地产物目录不存在: {name}")
        for path in sorted(directory.rglob("*")):
            if path.is_symlink():
                raise TreeError(f"本地产物是符号链接: {path}")
            if not path.is_file():
                continue
            files[_root_key(path, root)] = path
    return files


def published_local_files(txt_dir, mrs_dir, root, sources_file=None):
    files = collect_local_files((txt_dir, mrs_dir), root)
    files.pop(_root_key(Path(txt_dir) / MANIFEST_NAME, root), None)
    root_path = Path(root).resolve()
    extra = (sources_file,) if sources_file else ()
    for rel in (*DISTRIBUTION_FILES, *extra):
        path = root_path / rel
        if path.is_symlink():
            raise TreeError(f"本地分发文件是符号链接: {rel}")
        if path.is_file():
            files[_root_key(path, root_path)] = path
    return files


def _blob_oid(path, algo):
    try:
        data = path.read_bytes()
    except OSError as exc:
        raise TreeError(f"无法读取本地产物 {path}: {exc}") from exc
    digest = hashlib.new(algo)
    digest.update(b"blob %d\0" % len(data))
    digest.update(data)
    return digest.hexdigest(), len(data)


def compare_tree(entries, local, algo, controls):
    """返回不一致说明列表；空列表表示分支内容与本地产物逐字节一致。"""
    if not local:
        return ["本地没有任何产物文件，拒绝据此跳过发布"]
    problems = []
    seen = set()
    for entry in entries:
        is_blob = entry.otype == "blob" and entry.mode in REGULAR_BLOB_MODES
        if entry.path in controls:
            if not is_blob:
                problems.append(f"控制文件不是普通 blob: {entry.path}（mode={entry.mode} type={entry.otype}）")
            continue
        if not is_blob:
            problems.append(f"分支条目不是普通 blob: {entry.path}（mode={entry.mode} type={entry.otype}）")
            if entry.path in local:
                seen.add(entry.path)
            continue
        path = local.get(entry.path)
        if path is None:
            problems.append(f"分支多出本地产物不存在的文件: {entry.path}")
            continue
        seen.add(entry.path)
        oid, size = _blob_oid(path, algo)
        if entry.size is not None and entry.size != size:
            problems.append(f"内容大小不一致（分支 {entry.size} != 本地 {size}）: {entry.path}")
        elif oid != entry.oid:
            problems.append(f"内容字节不一致: {entry.path}")
    for path in sorted(set(local) - seen):
        problems.append(f"分支缺少本地产物: {path}")
    return problems


def _allowed_controls(marker):
    if not marker or "/" in marker or "\\" in marker or marker in (".", ".."):
        raise TreeError(f"非法控制文件路径: {marker!r}")
    return {GITIGNORE, marker}


def main(argv=None):
    parser = argparse.ArgumentParser(description="对账 artifacts 分支 tree 与本轮产物")
    parser.add_argument("--ref", required=True, help="要比较的 git 引用，例如 FETCH_HEAD")
    parser.add_argument("--txt-dir", required=True, help="merged TXT 产物目录（相对工作区根目录）")
    parser.add_argument("--mrs-dir", required=True, help="MRS 产物目录（相对工作区根目录）")
    parser.add_argument("--marker", default=DEFAULT_MARKER, help="分支根目录的产品哈希标记文件")
    parser.add_argument("--sources-file", help="随产物分发的来源快照路径（相对工作区根目录）")
    parser.add_argument("--readme", type=Path, help="对账本轮生成的产物清单")
    args = parser.parse_args(argv)

    try:
        root = repository_root()
        local = published_local_files(args.txt_dir, args.mrs_dir, root, args.sources_file)
        if args.readme is not None:
            if not local:
                raise TreeError("本地没有可对账的产物")
            local["README.md"] = args.readme
        entries = list_tree(args.ref)
        problems = compare_tree(entries, local, object_format(), _allowed_controls(args.marker))
    except TreeError as exc:
        print(f"::error::artifacts tree 对账失败: {exc}", file=sys.stderr)
        return ERROR_EXIT

    if problems:
        print("artifacts 分支内容与本轮产物不一致:")
        for problem in problems[:20]:
            print(f"  - {problem}")
        if len(problems) > 20:
            print(f"  - ……共 {len(problems)} 项")
        return MISMATCH_EXIT
    print(f"artifacts 分支内容与本轮产物一致（{len(local)} 个文件）")
    return 0


if __name__ == "__main__":
    anchor_cwd_to_repo_root()
    sys.exit(main())
