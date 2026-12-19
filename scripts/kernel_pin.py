import argparse
import copy
import os
import sys
from pathlib import Path

import yaml
from config_loader import KERNEL_DIGEST_RE, ConfigError, load_config
from logger import gh_error
from utils import anchor_cwd_to_repo_root, is_safe_component

_PIN_KEYS = ("pinned_version", "kernel_asset_digest")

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



def main(argv=None):
    parser = argparse.ArgumentParser(description="传递或重建 Mihomo 内核钉扎元数据")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--emit", action="store_true")
    mode.add_argument("--apply", action="store_true")
    parser.add_argument("--tag")
    parser.add_argument("--kernel-asset-digest")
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

        if not all((args.tag, args.kernel_asset_digest)):
            raise ValueError("--apply 需要 tag 与资产 digest")
        apply_pin("config.yaml", args.tag, args.kernel_asset_digest)
        load_config()
    except (
        ConfigError,
        OSError,
        ValueError,
        yaml.YAMLError,
    ) as e:
        gh_error(f"内核钉扎元数据处理失败: {e}")
        sys.exit(1)


if __name__ == "__main__":
    anchor_cwd_to_repo_root()
    main()
