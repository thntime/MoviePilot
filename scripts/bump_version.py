#!/usr/bin/env python3
"""
按上游发布版本递增本地小版本号。

规则：上游前三段与当前不同时取上游前三段并从小版本 0 开始；前三段相同且当前没有小版本
时写 0；前三段相同且已有小版本时小版本加一。APP_VERSION 与 FRONTEND_VERSION 始终写同一
个值，保证后端镜像与前端发布使用同一版本。
"""

import argparse
import re
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
VERSION_FILE = PROJECT_ROOT / "version.py"
VERSION_PATTERN = re.compile(
    r"^(?P<name>APP_VERSION|FRONTEND_VERSION)\s*=\s*'v?(?P<version>[^']+)'",
    re.MULTILINE,
)
SEMVER_PATTERN = re.compile(r"^(?P<major>\d+)\.(?P<minor>\d+)\.(?P<patch>\d+)(?:\.(?P<sub>\d+))?$")


def parse_version(text: str) -> tuple[int, int, int, int | None]:
    """
    把版本文本解析为前三段与小版本。

    :param text: 版本号文本，允许 v 前缀与三段或四段格式
    :return: 主版本、次版本、补丁版本与小版本；缺少小版本时为 None
    """
    match = SEMVER_PATTERN.match(text.strip().lstrip("vV"))
    if not match:
        raise ValueError(f"无法解析版本号：{text}")
    sub = match.group("sub")
    return (
        int(match.group("major")),
        int(match.group("minor")),
        int(match.group("patch")),
        int(sub) if sub is not None else None,
    )


def next_version(current: str, upstream: str) -> str:
    """
    按上游发布版本计算下一个本地发布版本。

    :param current: 当前 version.py 声明的版本
    :param upstream: 上游最新发布版本
    :return: 三段加小版本的新版本号，不含 v 前缀
    """
    current_major, current_minor, current_patch, current_sub = parse_version(current)
    upstream_major, upstream_minor, upstream_patch, _ = parse_version(upstream)
    upstream_base = (upstream_major, upstream_minor, upstream_patch)
    if upstream_base != (current_major, current_minor, current_patch):
        return f"{upstream_major}.{upstream_minor}.{upstream_patch}.0"
    if current_sub is None:
        return f"{upstream_major}.{upstream_minor}.{upstream_patch}.0"
    return f"{upstream_major}.{upstream_minor}.{upstream_patch}.{current_sub + 1}"


def read_current_version(path: Path) -> str:
    """
    读取 version.py 里 APP_VERSION 的版本文本。

    :param path: version.py 路径
    :return: 当前版本号，不含 v 前缀
    """
    text = path.read_text(encoding="utf-8")
    match = VERSION_PATTERN.search(text)
    if not match:
        raise ValueError(f"{path} 中未找到 APP_VERSION")
    return match.group("version")


def write_version(path: Path, version: str) -> None:
    """
    把 APP_VERSION 与 FRONTEND_VERSION 写成同一版本，保留其余内容。

    :param path: version.py 路径
    :param version: 新版本号，不含 v 前缀
    """
    text = path.read_text(encoding="utf-8")

    def replace(match: re.Match[str]) -> str:
        return f"{match.group('name')} = 'v{version}'"

    updated, count = VERSION_PATTERN.subn(replace, text)
    if count < 2:
        raise ValueError(f"{path} 中未同时找到 APP_VERSION 与 FRONTEND_VERSION")
    path.write_text(updated, encoding="utf-8")


def main() -> int:
    """
    命令行入口：按上游版本递增并写回 version.py。

    :return: 进程退出码
    """
    parser = argparse.ArgumentParser(description="按上游发布版本递增本地小版本号")
    parser.add_argument("--upstream", required=True, help="上游最新发布版本，例如 3.2.17")
    parser.add_argument("--version-file", default=str(VERSION_FILE), help="version.py 路径")
    parser.add_argument("--dry-run", action="store_true", help="只打印新版本，不写文件")
    args = parser.parse_args()

    path = Path(args.version_file)
    current = read_current_version(path)
    version = next_version(current, args.upstream)
    if not args.dry_run:
        write_version(path, version)
    print(version)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
