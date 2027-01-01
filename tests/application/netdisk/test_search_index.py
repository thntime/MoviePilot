"""
验证网盘搜索持久索引的跨重启、过期、规则版本、标题变化和单飞语义。
"""

from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from app.application.netdisk.search_index import NetdiskSearchIndex


def _put(
    index: NetdiskSearchIndex,
    *,
    share_key: str = "quark:share1",
    media_key: str = "电视剧:测试剧",
    rule_version: str = "rules-v1",
    title: str = "测试剧 4K",
    state: str = "verified",
    detail: dict | None = None,
    ttl: float = 60,
) -> None:
    """
    写入一条测试索引记录。
    """
    index.put(
        site_id="site-1",
        share_key=share_key,
        media_key=media_key,
        rule_version=rule_version,
        state=state,
        detail=detail or {"alive": True, "_files": [{"name": "S01E01.mkv", "size": 1024}]},
        title=title,
        ttl_seconds=ttl,
    )


def test_index_persists_across_reopen_without_credentials(tmp_path: Path) -> None:
    """
    进程重建后仍能读取结论，且落盘详情不包含分享令牌。
    """
    path = tmp_path / "index.sqlite3"
    first = NetdiskSearchIndex(path)
    _put(
        first,
        detail={
            "alive": True,
            "stoken": "must-not-persist",
            "file_size": 2048,
            "file_names": ["S01E01.mkv"],
            "_files": [{"name": "S01E01.mkv", "size": 2048}],
        },
    )

    second = NetdiskSearchIndex(path)
    entry = second.get(
        site_id="site-1",
        share_key="quark:share1",
        media_key="电视剧:测试剧",
        rule_version="rules-v1",
        title="测试剧 4K",
    )

    assert entry is not None
    assert entry.state == "verified"
    assert entry.detail is not None
    assert "stoken" not in entry.detail
    assert "must-not-persist" not in path.read_bytes().decode("utf-8", errors="ignore")


def test_expired_entry_is_miss(tmp_path: Path) -> None:
    """
    TTL 到期后索引必须回到未命中，不能继续当作可用结果。
    """
    index = NetdiskSearchIndex(tmp_path / "index.sqlite3")
    _put(index, ttl=-1)

    assert index.get(
        site_id="site-1",
        share_key="quark:share1",
        media_key="电视剧:测试剧",
        rule_version="rules-v1",
        title="测试剧 4K",
    ) is None


def test_rule_version_and_title_change_miss(tmp_path: Path) -> None:
    """
    规则版本或候选标题变化时不复用旧结论。
    """
    index = NetdiskSearchIndex(tmp_path / "index.sqlite3")
    _put(index)

    assert index.get(
        site_id="site-1",
        share_key="quark:share1",
        media_key="电视剧:测试剧",
        rule_version="rules-v2",
        title="测试剧 4K",
    ) is None
    assert index.get(
        site_id="site-1",
        share_key="quark:share1",
        media_key="电视剧:测试剧",
        rule_version="rules-v1",
        title="测试剧 1080P",
    ) is None


def test_singleflight_runs_loader_once(tmp_path: Path) -> None:
    """
    同一键的并发调用只执行一次 loader，其余拿到同一结果。
    """
    index = NetdiskSearchIndex(tmp_path / "index.sqlite3")
    calls = 0

    def loader() -> str:
        """
        模拟一次真实取链并故意停留，让并发请求进入等待。
        """
        nonlocal calls
        calls += 1
        time.sleep(0.1)
        return "verified"

    with ThreadPoolExecutor(max_workers=8) as executor:
        results = list(executor.map(lambda _: index.singleflight("same-share", loader), range(8)))

    assert results == ["verified"] * 8
    assert calls == 1


def test_missing_and_unknown_state_are_not_verified(tmp_path: Path) -> None:
    """
    索引不会把失效、无法确认或质量不符的记录返回成已验证。
    """
    index = NetdiskSearchIndex(tmp_path / "index.sqlite3")
    for state in ("invalid", "undecidable", "quality"):
        _put(index, share_key=f"quark:{state}", state=state, ttl=60)
        entry = index.get(
            site_id="site-1",
            share_key=f"quark:{state}",
            media_key="电视剧:测试剧",
            rule_version="rules-v1",
            title="测试剧 4K",
        )
        assert entry is not None
        assert entry.state != "verified"
