"""
本地发布版本递增规则的单元测试。
"""

from pathlib import Path

import pytest

from scripts import bump_version


@pytest.mark.parametrize(
    ("current", "upstream", "expected"),
    [
        ("3.2.15.8", "3.2.17", "3.2.17.0"),
        ("3.2.17", "3.2.17", "3.2.17.0"),
        ("3.2.17.0", "3.2.17", "3.2.17.1"),
        ("3.2.17.3", "3.2.18", "3.2.18.0"),
        # 合上游把 version.py 换成上游三段后再次发布，版本号不能倒退。
        ("3.3.0.7", "3.3.0", "3.3.0.8"),
        ("3.3.0.7", "3.3.0.0", "3.3.0.8"),
        ("3.3.0.7", "3.2.17", "3.3.0.8"),
        ("3.3.0.7", "3.4.0", "3.4.0.0"),
    ],
)
def test_next_version_follows_upstream_rules(current: str, upstream: str, expected: str) -> None:
    """
    上游更高时采用上游前三段并归零，否则沿用较大段递增小版本，永不倒退。
    """
    assert bump_version.next_version(current, upstream) == expected


@pytest.mark.parametrize(
    ("current", "upstream", "floor", "expected"),
    [
        # 合上游把 version.py 换成上游三段后，从已发布 tag 取回小版本历史继续递增。
        ("3.3.0", "3.3.0", "3.3.0.11", "3.3.0.12"),
        ("3.3.0", "3.3.0", "3.3.0.3", "3.3.0.4"),
        # 上游段更高时仍归零，不受旧段下限影响。
        ("3.3.0", "3.4.0", "3.3.0.11", "3.4.0.0"),
        ("3.3.0.7", "3.4.0", "3.3.0.11", "3.4.0.0"),
    ],
)
def test_next_version_respects_published_floor(
    current: str, upstream: str, floor: str, expected: str,
) -> None:
    """
    已发布 tag 作为下限参与计算，合上游后版本号不会低于历史发布。
    """
    assert bump_version.next_version(current, upstream, floor) == expected


def test_write_version_keeps_both_fields_in_sync(tmp_path: Path) -> None:
    """
    写回时 APP_VERSION 与 FRONTEND_VERSION 使用同一版本，其余内容不变。
    """
    version_file = tmp_path / "version.py"
    version_file.write_text(
        '"""\n声明发布版本。\n"""\n\nAPP_VERSION = \'v3.2.17\'\nFRONTEND_VERSION = \'v3.2.17\'\n',
        encoding="utf-8",
    )

    bump_version.write_version(version_file, "3.2.17.0")

    text = version_file.read_text(encoding="utf-8")
    assert "APP_VERSION = 'v3.2.17.0'" in text
    assert "FRONTEND_VERSION = 'v3.2.17.0'" in text
    assert '"""' in text
