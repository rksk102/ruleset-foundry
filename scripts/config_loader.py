import contextlib
import re
from pathlib import Path
from urllib.parse import urlsplit

import utils
from utils import (
    DISTRIBUTION_FILES,
    DISTRIBUTION_MANIFEST_KEY,
    PROTECTED_TOP_LEVEL,
    PUBLISH_CONTROL_FILES,
    RULE_TYPES,
    WINDOWS_RESERVED_NAMES,
    is_safe_component,
)

try:
    import yaml

    _HAS_YAML = True
except ImportError:
    _HAS_YAML = False


_CONFIG = None
_CONFIG_FILE = Path("config.yaml")
_REPO_CONFIG_FILE = Path(__file__).resolve().parent.parent / "config.yaml"


def resolve_config_file():
    """默认的 config.yaml 优先取运行目录，缺失时回落到仓库根。"""
    if _CONFIG_FILE.exists():
        return _CONFIG_FILE
    if str(_CONFIG_FILE) == "config.yaml" and _REPO_CONFIG_FILE.exists():
        return _REPO_CONFIG_FILE
    return _CONFIG_FILE


_TYPES = {
    ("network", "timeout_seconds"): int,
    ("network", "max_retries"): int,
    ("network", "max_source_bytes"): int,
    ("network", "max_concurrency"): int,
    ("network", "max_per_host"): int,
    ("network", "max_retry_after_seconds"): int,
    ("paths", "sources_file"): str,
    ("paths", "rulesets_dir"): str,
    ("paths", "merged_output_dir"): str,
    ("paths", "mrs_output_dir"): str,
    ("paths", "log_dir"): str,
    ("quickstart", "block"): str,
    ("quickstart", "direct"): str,
    ("quickstart", "policy"): str,
    ("behavior", "release_change_detection"): bool,
    ("behavior", "release_keep_days"): int,
    ("behavior", "conflict_policy"): str,
    ("behavior", "unrecognized_warn_ratio"): float,
    ("behavior", "min_source_success_ratio"): float,
    ("behavior", "allow_partial"): bool,
    ("mihomo", "kernel_cache_path"): str,
    ("mihomo", "repo_api"): str,
    ("mihomo", "pinned_version"): str,
    ("mihomo", "kernel_asset_digest"): str,
}

_POSITIVE_INTS = {
    ("network", "timeout_seconds"),
    ("network", "max_retries"),
    ("network", "max_source_bytes"),
    ("network", "max_concurrency"),
    ("network", "max_per_host"),
    ("network", "max_retry_after_seconds"),
    ("behavior", "release_keep_days"),
}

_RATIOS = {
    ("behavior", "unrecognized_warn_ratio"),
    ("behavior", "min_source_success_ratio"),
}

CONFLICT_POLICIES = ("ignore", "warn", "fail")
QUICKSTART_STRATEGIES = ("block", "direct", "policy")
KERNEL_DIGEST_RE = re.compile(r"sha256:[0-9a-f]{64}")

_PATH_KEYS = {
    ("paths", "sources_file"),
    ("paths", "rulesets_dir"),
    ("paths", "merged_output_dir"),
    ("paths", "mrs_output_dir"),
    ("paths", "log_dir"),
    ("mihomo", "kernel_cache_path"),
}

_PATH_DIR_KEYS = (
    ("paths", "rulesets_dir"),
    ("paths", "merged_output_dir"),
    ("paths", "mrs_output_dir"),
    ("paths", "log_dir"),
    ("mihomo", "kernel_cache_path"),
)

_MERGE_OUTPUT_FIELDS = ("strategy", "type", "owner", "filename")
_MERGE_REQUIRED = (*_MERGE_OUTPUT_FIELDS, "inputs")

_MERGE_ALLOWED = frozenset({"strategy", "type", "owner", "filename", "description", "inputs"})

_KNOWN_SECTIONS = ("network", "paths", "merges", "quickstart", "behavior", "mihomo")


class ConfigError(Exception):
    pass


def _defaults():
    return {
        "network": {
            "timeout_seconds": 15,
            "max_retries": 2,
            "max_source_bytes": 64 * 1024 * 1024,
            "max_concurrency": 6,
            "max_per_host": 2,
            "max_retry_after_seconds": 60,
        },
        "paths": {
            "sources_file": "sources.urls",
            "rulesets_dir": "rulesets",
            "merged_output_dir": "merged-rules",
            "mrs_output_dir": "merged-rules-mrs",
            "log_dir": "logs",
        },
        "merges": [],
        "behavior": {
            "release_change_detection": True,
            "release_keep_days": 3,
            "conflict_policy": "warn",
            "unrecognized_warn_ratio": 0.10,
            "min_source_success_ratio": 0.0,
            "allow_partial": False,
        },
        "mihomo": {
            "kernel_cache_path": ".cache/mihomo-kernel",
            "repo_api": "https://api.github.com/repos/MetaCubeX/mihomo/releases/latest",
            "pinned_version": "",
            "kernel_asset_digest": "",
        },
    }


def _merge_dict(base, override):
    for key, value in override.items():
        if key in base and isinstance(base[key], dict) and isinstance(value, dict):
            _merge_dict(base[key], value)
        else:
            base[key] = value


def _validate_path_value(label, value):
    text = value.strip()
    if not text:
        raise ConfigError(f"{label} 不能为空字符串")
    if "\0" in value:
        raise ConfigError(f"{label} 不能包含 NUL 字符")
    if text.startswith(("/", "\\")):
        raise ConfigError(f"{label} 必须是相对路径，不能是绝对路径（{value!r}）")
    if len(text) > 1 and text[1] == ":":
        raise ConfigError(f"{label} 不能是盘符路径（{value!r}）")
    normalized = text.replace("\\", "/")
    parts = [part for part in normalized.split("/") if part]
    if not parts or any(part in (".", "..") for part in parts):
        raise ConfigError(
            f"{label} 必须是指向仓库内的子目录/文件，不能是 {value!r}"
            "（'.'、'..'、绝对路径与盘符会让他处的清理逻辑波及仓库或系统）"
        )
    if parts[0].casefold() in PROTECTED_TOP_LEVEL:
        raise ConfigError(f"{label} 不能指向仓库受保护目录: {parts[0]!r}")
    if ":" in normalized:
        raise ConfigError(f"{label} 不能包含 ':'（Windows ADS/设备路径）")
    for part in parts:
        if part != part.rstrip(" ."):
            raise ConfigError(f"{label} 的路径段不能以点或空格结尾（Windows 会视为同名目录）: {value!r}")
        if part.startswith("-"):
            raise ConfigError(f"{label} 的路径段不能以 '-' 开头（会被 shell 与 argparse 当作选项）: {value!r}")
        stem = part.rstrip(" .").split(".", 1)[0].upper()
        if stem in WINDOWS_RESERVED_NAMES:
            raise ConfigError(f"{label} 不能使用 Windows 保留设备名: {value!r}")
    return "/".join(parts)


def _validate_scalar(section, key, value):
    expected = _TYPES.get((section, key))
    if expected is None:
        return
    if isinstance(value, bool) and expected is not bool:
        raise ConfigError(f"{section}.{key} 期望 {expected.__name__}，实际 bool（{value!r}）")
    if expected is float and isinstance(value, int):
        try:
            value = float(value)
        except OverflowError as e:
            raise ConfigError(f"{section}.{key} 数值超出 float 范围（{value!r}）") from e
    if not isinstance(value, expected):
        raise ConfigError(f"{section}.{key} 期望 {expected.__name__}，实际 {type(value).__name__}（{value!r}）")
    if expected is str and ((section, key) in _PATH_KEYS or section == "quickstart"):
        value = _validate_path_value(f"{section}.{key}", value)
    # 来源快照必须原样写入工作流单行输出；log_dir 由工作流跳过多行值，来源路径没有该回退。
    if (section, key) == ("paths", "sources_file") and ("\n" in value or "\r" in value):
        raise ConfigError(f"{section}.{key} 不能包含换行（工作流单行输出无法原样编码）: {value!r}")
    if (section, key) == ("mihomo", "repo_api"):
        try:
            parts = urlsplit(value)
        except ValueError as e:
            raise ConfigError(f"mihomo.repo_api 不是有效 URL: {value!r}") from e
        if parts.scheme != "https" or not parts.hostname:
            raise ConfigError(f"mihomo.repo_api 必须为 https:// 且包含有效主机名: {value!r}")
    if (
        (section, key) == ("mihomo", "kernel_asset_digest")
        and value
        and not KERNEL_DIGEST_RE.fullmatch(value)
    ):
        raise ConfigError(f"{section}.{key} 必须为 sha256: 加 64 位小写十六进制字符，实际 {value!r}")
    if (section, key) == ("mihomo", "pinned_version") and value and not is_safe_component(value):
        raise ConfigError(
            f"mihomo.pinned_version 必须为安全版本标识（[A-Za-z0-9._-]，不得含 '..' 或路径分隔符）: {value!r}"
        )
    if (section, key) in _POSITIVE_INTS and value <= 0:
        raise ConfigError(f"{section}.{key} 必须为正整数，实际 {value!r}")
    if (section, key) == ("behavior", "release_keep_days") and value > 90:
        raise ConfigError(f"{section}.{key} 不能超过 90，实际 {value!r}（发布清理每次最多读取 200 条 release）")
    if (section, key) in _RATIOS and not 0.0 <= value <= 1.0:
        raise ConfigError(f"{section}.{key} 必须在 0..1 之间，实际 {value!r}")
    if (section, key) == ("behavior", "conflict_policy") and value not in CONFLICT_POLICIES:
        raise ConfigError(f"behavior.conflict_policy 取值非法: {value!r}（允许 {'/'.join(CONFLICT_POLICIES)}）")
    return value


def _casefold_path_parts(path):
    return tuple(part.casefold() for part in path.parts)


def _paths_overlap(parts_a, parts_b):
    return parts_a[: len(parts_b)] == parts_b or parts_b[: len(parts_a)] == parts_a


def _resolved_path_parts(label, value):
    try:
        target = (utils.REPO_ROOT / value).resolve()
        with contextlib.suppress(FileNotFoundError):
            target.stat()
    except (OSError, RuntimeError) as exc:
        raise ConfigError(f"{label} 真实路径解析失败: {value!r}（{exc}）") from exc
    if not utils.is_repo_subdir(target):
        raise ConfigError(f"{label} 真实目标必须位于仓库内且不能指向受保护目录: {value!r} -> {target}")
    return _casefold_path_parts(target.relative_to(utils.REPO_ROOT))


def _validate_distribution_paths(cfg, entries):
    """分发文件与其父目录必须保持可用：清空产物会 rm -rf 输出目录，打包会按固定路径写入。"""
    reserved = [
        (rel, _casefold_path_parts(Path(rel)))
        for rel in (*DISTRIBUTION_FILES, *PUBLISH_CONTROL_FILES)
    ]
    for label, value, parts, real in entries:
        for rel, reserved_parts in reserved:
            if _paths_overlap(parts, reserved_parts) or _paths_overlap(real, reserved_parts):
                raise ConfigError(
                    f"{label}={value!r} 与分发文件 {rel!r} 路径冲突："
                    "输出目录不得等于或包含分发文件（含符号链接真实路径、大小写不敏感比较）"
                )
        if parts == (DISTRIBUTION_MANIFEST_KEY,) or real == (DISTRIBUTION_MANIFEST_KEY,):
            raise ConfigError(
                f"{label}={value!r} 与分发文件清单键 {DISTRIBUTION_MANIFEST_KEY!r} 冲突："
                "同名输出目录会顶掉产物哈希"
            )
    sources_value = cfg["paths"]["sources_file"]
    sources_parts = _casefold_path_parts(Path(sources_value))
    sources_real = _resolved_path_parts("paths.sources_file", sources_value)
    for rel, reserved_parts in reserved:
        if sources_parts == reserved_parts or sources_real == reserved_parts:
            raise ConfigError(
                f"paths.sources_file={sources_value!r} 与分发文件 {rel!r} 路径冲突："
                "来源快照不得覆盖许可证或发布控制文件"
            )


def _validate_path_relationships(cfg):
    entries = []
    for section, key in _PATH_DIR_KEYS:
        value = cfg[section][key]
        label = f"{section}.{key}"
        entries.append((label, value, _casefold_path_parts(Path(value)), _resolved_path_parts(label, value)))
    _validate_distribution_paths(cfg, entries)
    for pos, (label_a, value_a, parts_a, real_a) in enumerate(entries):
        for label_b, value_b, parts_b, real_b in entries[pos + 1 :]:
            if _paths_overlap(parts_a, parts_b) or _paths_overlap(real_a, real_b):
                raise ConfigError(
                    f"{label_a}={value_a!r} 与 {label_b}={value_b!r} 路径冲突："
                    "目录之间不能相等或互相嵌套（含符号链接真实路径、大小写不敏感比较）"
                )
    sources_value = cfg["paths"]["sources_file"]
    sources_parts = _casefold_path_parts(Path(sources_value))
    sources_real = _resolved_path_parts("paths.sources_file", sources_value)
    for label, value, parts, real in entries:
        if _paths_overlap(sources_parts, parts) or _paths_overlap(sources_real, real):
            raise ConfigError(
                f"paths.sources_file={sources_value!r} 与 {label}={value!r} 路径冲突："
                "sources_file 与该目录不能相等或互相嵌套（含符号链接真实路径、大小写不敏感比较）"
            )


def _validate_merges(merges):
    if merges is None:
        raise ConfigError("merges 不能为 null，需为列表（空列表表示不配置合并任务）")
    if not isinstance(merges, list):
        raise ConfigError(f"merges 期望 list，实际 {type(merges).__name__}")
    seen_outputs = set()
    for idx, task in enumerate(merges):
        if not isinstance(task, dict):
            raise ConfigError(f"merges[{idx}] 期望 dict，实际 {type(task).__name__}")
        unknown = [key for key in task if key not in _MERGE_ALLOWED]
        if unknown:
            raise ConfigError(
                f"merges[{idx}] 包含未知字段: {', '.join(sorted(map(str, unknown)))}"
                f"（允许 {'/'.join(sorted(_MERGE_ALLOWED))}）"
            )
        if "description" in task and not isinstance(task["description"], str):
            raise ConfigError(
                f"merges[{idx}].description 期望 str，实际 {type(task['description']).__name__}"
                f"（{task['description']!r}）"
            )
        if isinstance(task.get("description"), str) and any(
            char in task["description"] for char in ("\r", "\n")
        ):
            raise ConfigError(f"merges[{idx}].description 不能包含 CR/LF 换行")
        missing = [k for k in _MERGE_REQUIRED if k not in task]
        if missing:
            raise ConfigError(f"merges[{idx}] 缺少必需字段: {', '.join(missing)}")
        if not isinstance(task["inputs"], list) or not task["inputs"]:
            raise ConfigError(f"merges[{idx}].inputs 必须为非空列表")
        for field in _MERGE_OUTPUT_FIELDS:
            if not is_safe_component(task[field]):
                raise ConfigError(
                    f"merges[{idx}].{field} 必须是以字母/数字开头的单段名字"
                    f"（允许 [A-Za-z0-9._-]，不得含 '..'、路径分隔符或空白）: {task[field]!r}"
                )
            if task[field].endswith("."):
                raise ConfigError(
                    f"merges[{idx}].{field} 不能以点结尾（Windows 会截断文件名）: {task[field]!r}"
                )
            if task[field].split(".", 1)[0].upper() in WINDOWS_RESERVED_NAMES:
                raise ConfigError(
                    f"merges[{idx}].{field} 不能使用 Windows 保留设备名: {task[field]!r}"
                )
        if not task["filename"].endswith(".txt"):
            raise ConfigError(f"merges[{idx}].filename 必须以 .txt 结尾: {task['filename']!r}")
        output = tuple(task[field].casefold() for field in _MERGE_OUTPUT_FIELDS)
        if output in seen_outputs:
            raise ConfigError(f"merges[{idx}] 与其他任务输出同一路径: {'/'.join(output)}")
        seen_outputs.add(output)
        if task["type"] not in RULE_TYPES:
            raise ConfigError(f"merges[{idx}].type 非法: {task['type']!r}（仅允许 {'/'.join(RULE_TYPES)}）")
        for pos, rel in enumerate(task["inputs"]):
            if not isinstance(rel, str) or not rel.strip():
                raise ConfigError(f"merges[{idx}].inputs[{pos}] 必须为非空字符串")
            task["inputs"][pos] = _validate_path_value(f"merges[{idx}].inputs[{pos}]", rel)
            input_parts = task["inputs"][pos].split("/")
            if len(input_parts) < 2 or input_parts[1] != task["type"]:
                raise ConfigError(
                    f"merges[{idx}].inputs[{pos}] 输入类型与任务 type={task['type']!r} 不一致"
                    f"（按固定路径第二段核对）: {rel!r}"
                )


def select_quickstart_tasks(merges, references):
    """按 quickstart 引用选取各策略的合并任务；引用缺失或与策略不匹配时失败。"""
    missing = [strategy for strategy in QUICKSTART_STRATEGIES if strategy not in references]
    if missing:
        raise ConfigError("quickstart 缺少快速开始所需策略: " + ", ".join(missing))
    by_output = {"/".join(task[field] for field in _MERGE_OUTPUT_FIELDS): task for task in merges}
    selected = []
    for strategy in QUICKSTART_STRATEGIES:
        reference = references[strategy]
        task = by_output.get(reference)
        if task is None or task["strategy"] != strategy:
            raise ConfigError(f"quickstart.{strategy} 未匹配该策略的合并任务: {reference!r}")
        selected.append(task)
    return selected


def load_config():
    global _CONFIG, _CONFIG_FILE
    if _CONFIG is not None:
        return _CONFIG

    cfg = _defaults()
    config_file = resolve_config_file()

    if config_file.exists():
        if not _HAS_YAML:
            raise ConfigError(
                f"检测到 {config_file} 但 PyYAML 未安装，拒绝以默认值继续；请运行 uv sync"
            )
        try:
            with open(config_file, encoding="utf-8") as f:
                user_data = yaml.load(f, Loader=getattr(yaml, "CSafeLoader", yaml.SafeLoader))
        except yaml.YAMLError as e:
            raise ConfigError(f"配置文件 {config_file} YAML 语法错误: {e}") from e
        except OSError as e:
            raise ConfigError(f"配置文件 {config_file} 读取失败: {e}") from e

        if user_data is None:
            user_data = {}
        if not isinstance(user_data, dict):
            raise ConfigError(f"配置文件 {config_file} 顶层必须是映射，实际 {type(user_data).__name__}")

        _merge_dict(cfg, user_data)

    for section, values in cfg.items():
        if section not in _KNOWN_SECTIONS:
            raise ConfigError(f"未知配置节: {section}（请检查拼写）")
        if section == "merges":
            continue
        if not isinstance(values, dict):
            raise ConfigError(f"配置节 {section!r} 必须是映射，实际 {type(values).__name__}")
        for key, value in values.items():
            if (section, key) not in _TYPES:
                raise ConfigError(f"未知配置项: {section}.{key}（请检查拼写）")
            values[key] = _validate_scalar(section, key, value)
    _validate_path_relationships(cfg)
    _validate_merges(cfg.get("merges"))
    if "quickstart" in cfg:
        select_quickstart_tasks(cfg["merges"], cfg["quickstart"])

    _CONFIG = cfg
    return _CONFIG


def get(*keys, default=None):
    cfg = load_config()
    for k in keys:
        if isinstance(cfg, dict):
            cfg = cfg.get(k, default)
        else:
            return default
    return cfg if cfg is not None else default
