import argparse
import copy
import os
import re
import subprocess
import sys
import urllib.error
from datetime import datetime
from pathlib import Path

import yaml
from config_loader import KERNEL_DIGEST_RE, ConfigError, load_config
from logger import gh_error, info
from utils import anchor_cwd_to_repo_root, is_safe_component

_PIN_KEYS = ("pinned_version", "kernel_asset_digest")
_SHA_RE = re.compile(r"[0-9a-f]{40}")
_VERSION_RE = re.compile(r"v(\d+)\.(\d+)\.(\d+)")
_KERNEL_BRANCH_PREFIX = "renovate/mihomo-kernel"
_CONFIG_PATH = "config.yaml"
# 自动升级仅信任当前公开 Mihomo 仓库的 HTTPS Release API；固定 tag 的同 tag 摘要漂移由人工 PR 处理。
_EXPECTED_REPO_API = "https://api.github.com/repos/MetaCubeX/mihomo/releases/latest"


def validate_metadata(tag, kernel_asset_digest):
    if not is_safe_component(tag):
        raise ValueError(f"非法内核 tag: {tag!r}")
    if not isinstance(kernel_asset_digest, str) or not KERNEL_DIGEST_RE.fullmatch(kernel_asset_digest):
        raise ValueError("kernel_asset_digest 必须为 sha256: 加 64 位小写十六进制字符")
    return {
        "pinned_version": tag,
        "kernel_asset_digest": kernel_asset_digest,
    }


def _read_yaml(path):
    try:
        return _read_yaml_text(Path(path).read_text(encoding="utf-8"))
    except ValueError as exc:
        raise ValueError(f"{exc}: {path}") from exc


def _read_yaml_text(text):
    data = yaml.load(text, Loader=getattr(yaml, "CSafeLoader", yaml.SafeLoader))
    if not isinstance(data, dict) or not isinstance(data.get("mihomo"), dict):
        raise ValueError("配置缺少 mihomo 映射")
    return data


def read_metadata(path="config.yaml"):
    mihomo = _read_yaml(path)["mihomo"]
    return validate_metadata(*(mihomo.get(key) for key in _PIN_KEYS))


def apply_pin(path, tag, kernel_asset_digest):
    from convert_mrs import _atomic_write_text, _set_config_field

    metadata = validate_metadata(tag, kernel_asset_digest)
    path = Path(path)
    original_text = path.read_text(encoding="utf-8")
    original = _read_yaml(path)
    updated_text = original_text
    for key in _PIN_KEYS:
        updated_text = _set_config_field(updated_text, key, metadata[key])

    updated = yaml.load(updated_text, Loader=getattr(yaml, "CSafeLoader", yaml.SafeLoader))
    expected = copy.deepcopy(original)
    expected["mihomo"].update(metadata)
    if updated != expected:
        raise ValueError("内核钉扎更新产生了两个 pin 字段以外的配置变化")
    _atomic_write_text(path, updated_text, mode=path.stat().st_mode & 0o777)


def _git(*args):
    return subprocess.run(
        ["git", *args], check=True, capture_output=True, timeout=60, stdin=subprocess.DEVNULL
    ).stdout


def _git_show_text(sha, path):
    data = _git("show", f"{sha}:{path}")
    if b"\0" in data:
        raise ValueError(f"{sha}:{path} 含 NUL 字节，不是有效 UTF-8 配置")
    return data.decode("utf-8")


def _pin_field_spans(text):
    """pin 两字段必须恰好各出现一次，否则拒绝；重复键或注释伪装不能进入白名单。"""
    spans = {}
    for key in _PIN_KEYS:
        matches = list(re.finditer(rf'^[ \t]*{key}:[^\n]*$', text, flags=re.M))
        if len(matches) != 1:
            raise ValueError(f"config.yaml 中 {key} 行命中 {len(matches)} 次，拒绝自动升级")
        spans[key] = matches[0].span()
    return spans


def _require_only_pin_text_changed(base_text, head_text):
    # YAML 语义比较无法区分锚点/别名与重复键的取值歧义，这里要求 pin 行以外的字节逐字保留，
    # pin 行本身只允许字段值变化（键名、位置、缩进与行尾注释必须原样）。
    base_spans = _pin_field_spans(base_text)
    head_spans = _pin_field_spans(head_text)
    if _mask_pin_values(base_text, base_spans) != _mask_pin_values(head_text, head_spans):
        raise ValueError("config.yaml 在两个 pin 字段行以外发生了文本变化（含注释与格式），拒绝自动升级")


def _pin_line_parts(text, span, key):
    start, _end = span
    line_start = text.rfind("\n", 0, start) + 1
    line_end = text.find("\n", start)
    line = text[line_start:] if line_end == -1 else text[line_start:line_end]
    prefix_match = re.match(rf'[ \t]*{key}:[ \t]*', line)
    prefix = prefix_match.group(0)
    value = line[len(prefix):]
    suffix_match = re.search(r'[ \t]+#.*$', value)
    suffix = suffix_match.group(0) if suffix_match else ""
    return prefix, suffix


def _mask_pin_values(text, spans):
    masked = text
    for key, (start, end) in sorted(spans.items(), key=lambda item: item[1][0], reverse=True):
        prefix, suffix = _pin_line_parts(text, (start, end), key)
        masked = masked[:start] + prefix + "<pin>" + suffix + masked[end:]
    return masked


def _verify_config_entry(sha):
    out = _git("ls-tree", "-z", sha, "--", _CONFIG_PATH)
    if not out.endswith(b"\0"):
        raise ValueError(f"{sha} 中不存在 {_CONFIG_PATH}")
    meta, path = out[:-1].split(b"\t", 1)
    if path != _CONFIG_PATH.encode():
        raise ValueError(f"git ls-tree 返回了意外路径: {path!r}")
    mode, objtype, _oid = meta.split()
    if mode != b"100644" or objtype != b"blob":
        raise ValueError(f"{_CONFIG_PATH} 必须保持普通文件（100644 blob），实际 {mode!r} {objtype!r}")


def _changed_paths(base_sha, head_sha):
    # 关闭外部 diff 驱动、textconv 与 rename 探测，保证 -z 输出是无损的精确提交路径。
    out = _git(
        "-c", "diff.external=",
        "-c", "diff.renames=false",
        "diff", "--no-ext-diff", "--no-textconv", "--no-renames",
        "--name-only", "-z", base_sha, head_sha, "--",
    )
    if not out:
        return []
    if not out.endswith(b"\0"):
        raise ValueError("git diff 路径输出缺少 NUL 结尾")
    paths = out[:-1].split(b"\0")
    if any(not path for path in paths):
        raise ValueError("git diff 路径输出包含空路径")
    return [path.decode("utf-8") for path in paths]


def _parse_release_time(value, label):
    if not isinstance(value, str) or not value:
        raise ValueError(f"{label}缺少有效 published_at")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"{label} published_at 无法解析: {value!r}") from exc
    if parsed.tzinfo is None:
        raise ValueError(f"{label} published_at 缺少时区: {value!r}")
    return parsed


def _verify_upgrade_candidate(base_config, head_config):
    from convert_mrs import _fetch_latest_release_info, _release_asset

    def fetch(pinned):
        return _fetch_latest_release_info(pinned=pinned, max_retries=1, repo_api=_EXPECTED_REPO_API)

    base_meta = validate_metadata(*(base_config["mihomo"].get(key) for key in _PIN_KEYS))
    head_meta = validate_metadata(*(head_config["mihomo"].get(key) for key in _PIN_KEYS))
    base_version = _VERSION_RE.fullmatch(base_meta["pinned_version"])
    head_version = _VERSION_RE.fullmatch(head_meta["pinned_version"])
    if not base_version or not head_version:
        raise ValueError("pinned_version 必须为 v<major>.<minor>.<patch> 形态")
    if tuple(int(part) for part in head_version.groups()) <= tuple(int(part) for part in base_version.groups()):
        raise ValueError(
            f"内核版本必须严格递增: {base_meta['pinned_version']} -> {head_meta['pinned_version']}"
        )
    for config in (base_config, head_config):
        if config["mihomo"].get("repo_api") != _EXPECTED_REPO_API:
            raise ValueError(f"repo_api 不在自动升级允许范围: {config['mihomo'].get('repo_api')!r}")

    tag = head_meta["pinned_version"]
    latest = fetch("")
    if not isinstance(latest, dict) or latest.get("tag_name") != tag:
        got = latest.get("tag_name") if isinstance(latest, dict) else None
        raise ValueError(f"候选 {tag} 不是实时正式 latest（当前 {got!r}）")
    if latest.get("draft") is not False or latest.get("prerelease") is not False:
        raise ValueError(f"候选 {tag} 不是正式发布（draft/prerelease 状态异常）")
    asset = _release_asset(latest, tag)
    if asset["digest"] != head_meta["kernel_asset_digest"]:
        raise ValueError(
            f"候选 digest 与上游唯一 AMD64 资产不一致：配置 {head_meta['kernel_asset_digest']}，上游 {asset['digest']}"
        )
    base_release = fetch(base_meta["pinned_version"])
    if not isinstance(base_release, dict) or base_release.get("tag_name") != base_meta["pinned_version"]:
        raise ValueError(f"基线 Release 与 {base_meta['pinned_version']} 不一致")
    base_time = _parse_release_time(base_release.get("published_at"), "基线 Release")
    head_time = _parse_release_time(latest.get("published_at"), "候选 Release")
    if head_time < base_time:
        raise ValueError(
            f"候选发布时间倒退: {base_meta['pinned_version']}={base_time.isoformat()} "
            f"-> {tag}={head_time.isoformat()}"
        )
    return head_meta


def verify_pr(base_sha, head_sha, head_branch):
    """只读校验已核实 renovate[bot] PR 的精确提交差异；返回内核 pin 是否变更。"""
    for label, sha in (("base", base_sha), ("head", head_sha)):
        if not isinstance(sha, str) or not _SHA_RE.fullmatch(sha):
            raise ValueError(f"--{label}-sha 必须为 40 位小写十六进制提交 SHA: {sha!r}")
    if base_sha == head_sha:
        raise ValueError("base 与 head 提交相同，无法构成 PR 变更范围")
    if not isinstance(head_branch, str) or not head_branch:
        raise ValueError("--head-branch 不能为空")

    # PR 自身的改动以共同祖先为基线；base 分支上的内核推进不应算作该 PR 的变更。
    merge_base = _git("merge-base", base_sha, head_sha).decode().strip()
    if not _SHA_RE.fullmatch(merge_base):
        raise ValueError("无法确定 base 与 head 的共同祖先")
    paths = _changed_paths(merge_base, head_sha)
    kernel_branch = head_branch == _KERNEL_BRANCH_PREFIX or head_branch.startswith(_KERNEL_BRANCH_PREFIX + "-")
    if _CONFIG_PATH not in paths:
        if kernel_branch:
            raise ValueError(f"内核分组分支 {head_branch!r} 必须修改 {_CONFIG_PATH}")
        return False
    if paths != [_CONFIG_PATH]:
        raise ValueError(f"内核相关 PR 只允许修改 {_CONFIG_PATH}，实际变更: {paths!r}")

    _verify_config_entry(base_sha)
    _verify_config_entry(head_sha)
    ancestor_text = _git_show_text(merge_base, _CONFIG_PATH)
    base_text = _git_show_text(base_sha, _CONFIG_PATH)
    head_text = _git_show_text(head_sha, _CONFIG_PATH)
    _require_only_pin_text_changed(ancestor_text, head_text)
    base_config = _read_yaml_text(base_text)
    head_config = _read_yaml_text(head_text)
    ancestor_config = _read_yaml_text(ancestor_text)
    expected = copy.deepcopy(ancestor_config)
    expected["mihomo"].update({key: head_config["mihomo"].get(key) for key in _PIN_KEYS})
    if head_config != expected:
        raise ValueError(f"内核 PR 只允许修改 {_CONFIG_PATH} 的 {' 与 '.join(_PIN_KEYS)} 字段")
    head_meta = validate_metadata(*(head_config["mihomo"].get(key) for key in _PIN_KEYS))
    if head_meta == validate_metadata(*(ancestor_config["mihomo"].get(key) for key in _PIN_KEYS)):
        raise ValueError("涉及 config.yaml 的 PR 必须构成内核升级（pin 字段无变化）")
    validate_metadata(*(base_config["mihomo"].get(key) for key in _PIN_KEYS))
    _verify_upgrade_candidate(base_config, head_config)
    return True


def main(argv=None):
    parser = argparse.ArgumentParser(description="传递或重建 Mihomo 内核钉扎元数据")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--emit", action="store_true")
    mode.add_argument("--apply", action="store_true")
    mode.add_argument("--verify-pr", action="store_true")
    parser.add_argument("--tag")
    parser.add_argument("--kernel-asset-digest")
    parser.add_argument("--base-sha")
    parser.add_argument("--head-sha")
    parser.add_argument("--head-branch")
    args = parser.parse_args(argv)

    try:
        if args.emit:
            load_config()
            metadata = read_metadata()
            output = os.environ.get("GITHUB_OUTPUT")
            if not output:
                raise ValueError("--emit 需要 GITHUB_OUTPUT")
            with open(output, "a", encoding="utf-8", newline="\n") as f:
                for key, value in metadata.items():
                    output_key = "tag" if key == "pinned_version" else key
                    f.write(f"{output_key}={value}\n")
            return

        if args.verify_pr:
            kernel_changed = verify_pr(args.base_sha, args.head_sha, args.head_branch)
            info(f"内核 PR 准入校验通过: kernel_changed={str(kernel_changed).lower()}")
            output = os.environ.get("GITHUB_OUTPUT")
            if output:
                with open(output, "a", encoding="utf-8", newline="\n") as f:
                    f.write(f"kernel_changed={str(kernel_changed).lower()}\n")
            return

        if not all((args.tag, args.kernel_asset_digest)):
            raise ValueError("--apply 需要 tag 与资产 digest")
        apply_pin("config.yaml", args.tag, args.kernel_asset_digest)
        load_config()
    except (
        ConfigError,
        OSError,
        ValueError,
        UnicodeError,
        yaml.YAMLError,
        subprocess.SubprocessError,
        urllib.error.URLError,
    ) as e:
        gh_error(f"内核钉扎元数据处理失败: {e}")
        sys.exit(1)


if __name__ == "__main__":
    if "--verify-pr" in sys.argv:
        # CI 在 PR 检出目录运行本入口；精确提交查询必须落在该检出仓库，不能锚定到脚本所在仓库。
        main()
    else:
        anchor_cwd_to_repo_root()
        main()
