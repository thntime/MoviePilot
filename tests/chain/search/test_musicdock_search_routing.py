"""
验证 MusicDock 站点只进入音乐搜索，并把目标 MusicInfo 传到专用搜索入口。
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from app.chain.search import provider as provider_module
from app.chain.search.provider import SearchProviderOwner, _search_site_page, _SearchProviderSyncOwner
from app.domain.context import MusicInfo, TorrentInfo
from app.schemas.types import MediaType


def _snapshot() -> SimpleNamespace:
    """
    构造 MusicDock 站点快照，字段覆盖站点索引 payload 的读取项。
    """
    return SimpleNamespace(
        id=42,
        name="MusicDock",
        domain="musicdock.example",
        url="http://musicdock.example:3400",
        pri=1,
        kind="musicdock",
        auth_type="auth",
        username="admin",
        password="secret",
        token=None,
        auth_refresh_interval=300,
        timeout=90,
        downloader="",
        proxy=0,
        limit_interval=0,
        limit_count=0,
        limit_seconds=0,
        is_active=True,
    )


def test_sync_indexers_include_musicdock_only_for_music(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    MusicDock 不出现在影视搜索，只进入音乐搜索的站点集合。
    """
    snapshot = _snapshot()
    owner = object.__new__(_SearchProviderSyncOwner)
    owner.site_repository = SimpleNamespace(list_active=lambda: [snapshot])
    monkeypatch.setattr(provider_module, "SitesHelper", lambda: SimpleNamespace(get_indexers=lambda: []))
    monkeypatch.setattr(
        provider_module,
        "get_configured_system_config",
        lambda: SimpleNamespace(get=lambda key: []),
    )

    music_sites = owner._sync_indexers(None, media_type=MediaType.MUSIC)
    movie_sites = owner._sync_indexers(None, media_type=MediaType.MOVIE)

    assert [site["id"] for site in music_sites] == [42]
    assert music_sites[0]["kind"] == "musicdock"
    assert music_sites[0]["username"] == "admin"
    assert movie_sites == []


def test_async_indexers_include_musicdock_only_for_music(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    异步详情页搜索也必须补上 MusicDock 站点，不能只在同步搜索路径出现。
    """
    snapshot = _snapshot()
    owner = object.__new__(_SearchProviderSyncOwner)

    async def list_active() -> list[SimpleNamespace]:
        """
        返回启用中的 MusicDock 快照。
        """
        return [snapshot]

    async def async_get_indexers() -> list[Any]:
        """
        模拟官方索引器目录为空。
        """
        return []

    owner.site_repository = SimpleNamespace(
        list_active=lambda: [snapshot],
        async_list_active=list_active,
    )
    monkeypatch.setattr(
        provider_module,
        "SitesHelper",
        lambda: SimpleNamespace(get_indexers=lambda: [], async_get_indexers=async_get_indexers),
    )
    monkeypatch.setattr(
        provider_module,
        "get_configured_system_config",
        lambda: SimpleNamespace(get=lambda key: []),
    )

    music_sites = asyncio.run(owner._async_indexers(None, media_type=MediaType.MUSIC))
    movie_sites = asyncio.run(owner._async_indexers(None, media_type=MediaType.MOVIE))

    assert [site["id"] for site in music_sites] == [42]
    assert music_sites[0]["kind"] == "musicdock"
    assert movie_sites == []


def test_search_site_page_routes_musicdock_with_target_mediainfo() -> None:
    """
    MusicDock 必须走带目标 MusicInfo 的专用入口，不能落入普通索引器。
    """
    seen: dict[str, Any] = {}

    class Owner:
        """
        记录 MusicDock 路由调用的同步 owner。
        """

        @staticmethod
        def search_musicdock_torrents(**kwargs: Any) -> list[Any]:
            """
            保存调用参数并返回空候选。
            """
            seen.update(kwargs)
            return []

        @staticmethod
        def search_site_torrents(**kwargs: Any) -> list[Any]:
            """
            普通索引器入口不应被 MusicDock 使用。
            """
            raise AssertionError("MusicDock 不应走普通索引器")

    music = MusicInfo(title="晴天", artists=["周杰伦"])
    site = {"id": 42, "kind": "musicdock", "name": "MusicDock"}

    assert _search_site_page(
        Owner(), site=site, keyword="周杰伦 晴天", media_type=MediaType.MUSIC, page=0, mediainfo=music
    ) == []
    assert seen["mediainfo"] is music
    assert seen["page"] == 0
    assert seen["mtype"] == MediaType.MUSIC


def test_async_search_routes_musicdock_with_target_mediainfo() -> None:
    """
    异步详情页搜索必须把 MusicInfo 交给 MusicDock 专用入口，而不能落入普通索引器。
    """
    seen: dict[str, Any] = {}
    owner = object.__new__(SearchProviderOwner)

    async def indexers(sites, *, subtitles=False, media_type=None):  # noqa: ARG001
        """
        返回固定的 MusicDock 站点索引配置。
        """
        return [{"id": 42, "name": "MusicDock", "kind": "musicdock"}]

    async def plugin_results(**kwargs):  # noqa: ARG001
        """
        不返回插件资源。
        """
        return []

    async def musicdock_results(**kwargs):  # noqa: ARG001
        """
        记录 MusicDock 异步搜索调用并返回一条整曲候选。
        """
        seen.update(kwargs)
        return [TorrentInfo(title="周杰伦 - 夜曲 [320K]", download_type="musicdock")]

    async def torrent_results(**kwargs):  # noqa: ARG001
        """
        普通索引器入口不应被 MusicDock 使用。
        """
        raise AssertionError("MusicDock 不应走普通索引器")

    async def provider_events(*, indexer_sites, search_page, **kwargs):  # noqa: ARG001
        """
        只驱动单页搜索并发布追加事件，替代真实并发调度。
        """
        for site in indexer_sites:
            yield {"type": "append", "items": await search_page(site, 0)}

    owner._async_indexers = indexers
    owner.async_search_plugin_torrents = plugin_results
    owner.async_search_musicdock_torrents = musicdock_results
    owner.async_search_site_torrents = torrent_results
    owner._iter_provider_events = provider_events
    owner._build_search_pages = lambda page=0: [0]

    music = MusicInfo(title="夜曲", artists=["周杰伦"])
    results = asyncio.run(
        owner._async_search_all_sites(
            keyword="夜曲",
            mediainfo=music,
            mtype=MediaType.MUSIC,
        )
    )

    assert [item.title for item in results] == ["周杰伦 - 夜曲 [320K]"]
    assert seen["mediainfo"] is music
    assert seen["mtype"] == MediaType.MUSIC
