"""
CD 站点网盘搜索的路由、投影与过滤中性化测试。
"""

import asyncio
from types import SimpleNamespace
from typing import Optional

from app.chain import site as site_module
from app.chain.search import provider as provider_module
from app.domain.context import TorrentInfo
from app.modules.filter import FilterModule


class _RuleHelper:
    """
    过滤模块测试用的轻量规则仓库，避免依赖真实系统配置。
    """

    def __init__(self, groups) -> None:
        """
        保存测试规则组。

        :param groups: 规则组替身列表
        """
        self._groups = groups

    def get_rule_group_by_media(self, media=None, group_names=None):  # noqa: ARG002
        """
        按名称返回测试规则组。

        :param media: 未使用的媒体信息
        :param group_names: 需要保留的规则组名称
        :return: 规则组列表
        """
        if not group_names:
            return self._groups
        return [group for group in self._groups if group.name in group_names]


def _snapshot(site_id: int, kind: str, name: str, token: Optional[str] = None) -> SimpleNamespace:
    """
    构造站点配置快照替身。

    :param site_id: 站点主键
    :param kind: 站点类型
    :param name: 站点名称
    :param token: 站点认证令牌，PS 站点使用
    :return: 具备搜索链所需字段的快照替身
    """
    return SimpleNamespace(
        id=site_id,
        name=name,
        domain=f"site{site_id}.example.com",
        url=f"http://site{site_id}.example.com/",
        pri=1,
        kind=kind,
        auth_type="auth" if kind == "cd" else ("api" if kind == "ps" else "cookie"),
        username="user" if kind == "cd" else None,
        password="secret" if kind == "cd" else None,
        token=token,
        auth_refresh_interval=300 if kind == "cd" else None,
        timeout=90 if kind == "cd" else (30 if kind == "ps" else 15),
        downloader=None,
        proxy=0,
        limit_interval=0,
        limit_count=0,
        limit_seconds=0,
        is_active=True,
    )


def test_netdisk_indexers_only_include_cd_sites() -> None:
    """
    CD 站点投影只保留类型为 cd 的启用站点。
    """
    snapshots = [
        _snapshot(1, "pt", "PT 站点"),
        _snapshot(2, "cd", "网盘站点"),
    ]

    projected = provider_module._netdisk_indexers(snapshots, [], set())

    assert [site["id"] for site in projected] == [2]
    assert projected[0]["kind"] == "cd"
    assert projected[0]["username"] == "user"
    assert projected[0]["timeout"] == 90


def test_netdisk_indexers_respect_selected_sites() -> None:
    """
    调用方指定站点 ID 时，未选中的 CD 站点不参与本次搜索。
    """
    snapshots = [
        _snapshot(2, "cd", "网盘站点一"),
        _snapshot(3, "cd", "网盘站点二"),
    ]

    projected = provider_module._netdisk_indexers(snapshots, [3], set())

    assert [site["id"] for site in projected] == [3]


def test_netdisk_indexers_include_ps_sites_with_token() -> None:
    """
    PS 站点与 CD 站点一样进入网盘站点集合，并把 Bearer token 带进搜索配置。
    """
    snapshots = [
        _snapshot(1, "pt", "PT 站点"),
        _snapshot(4, "ps", "PanSou 站点", token="secret-token"),
    ]

    projected = provider_module._netdisk_indexers(snapshots, [], set())

    assert [site["id"] for site in projected] == [4]
    assert projected[0]["kind"] == "ps"
    assert projected[0]["token"] == "secret-token"


def test_search_site_page_routes_ps_site_to_netdisk_search() -> None:
    """
    PS 站点的一页搜索同样走网盘搜索入口。
    """
    calls = []

    class _Owner:
        """
        记录搜索入口调用的站点所有者替身。
        """

        def search_netdisk_torrents(self, **kwargs):
            """
            记录网盘搜索调用。

            :param kwargs: 搜索参数
            :return: 固定候选列表
            """
            calls.append(("netdisk", kwargs))
            return [TorrentInfo(title="网盘候选", download_type="netdisk")]

        def search_site_torrents(self, **kwargs):  # noqa: ARG002
            """
            记录不应发生的 PT 站点搜索调用。

            :param kwargs: 搜索参数
            :return: 空列表
            """
            calls.append(("torrent", kwargs))
            return []

    result = provider_module._search_site_page(
        _Owner(),
        site={"id": 4, "name": "PanSou 站点", "kind": "ps"},
        keyword="测试",
        media_type=None,
        page=0,
    )

    assert calls and calls[0][0] == "netdisk"
    assert result and result[0].download_type == "netdisk"


def test_search_site_page_routes_netdisk_site_to_netdisk_search() -> None:
    """
    CD 站点的一页搜索必须走网盘搜索入口，而不是 PT 索引器搜索。
    """
    calls = []

    class _Owner:
        """
        记录搜索入口调用的站点所有者替身。
        """

        def search_netdisk_torrents(self, **kwargs):
            """
            记录网盘搜索调用。

            :param kwargs: 搜索参数
            :return: 固定候选列表
            """
            calls.append(("netdisk", kwargs))
            return [TorrentInfo(title="网盘候选", download_type="netdisk")]

        def search_site_torrents(self, **kwargs):
            """
            记录 PT 站点搜索调用。

            :param kwargs: 搜索参数
            :return: 固定候选列表
            """
            calls.append(("torrent", kwargs))
            return [TorrentInfo(title="种子候选")]

    result = provider_module._search_site_page(
        _Owner(),
        site={"id": 2, "name": "网盘站点", "kind": "cd"},
        keyword="测试",
        media_type=None,
        page=0,
    )

    assert calls and calls[0][0] == "netdisk"
    assert result and result[0].download_type == "netdisk"


def test_search_site_page_keeps_pt_site_on_torrent_search() -> None:
    """
    PT 站点的一页搜索保持原有索引器搜索入口。
    """
    calls = []

    class _Owner:
        """
        记录搜索入口调用的站点所有者替身。
        """

        def search_netdisk_torrents(self, **kwargs):  # noqa: ARG002
            """
            记录不应发生的网盘搜索调用。

            :param kwargs: 搜索参数
            :return: 空列表
            """
            calls.append("netdisk")
            return []

        def search_site_torrents(self, **kwargs):  # noqa: ARG002
            """
            记录 PT 站点搜索调用。

            :param kwargs: 搜索参数
            :return: 固定候选列表
            """
            calls.append("torrent")
            return [TorrentInfo(title="种子候选")]

    provider_module._search_site_page(
        _Owner(),
        site={"id": 1, "name": "PT 站点", "kind": "pt"},
        keyword="测试",
        media_type=None,
        page=0,
    )

    assert calls == ["torrent"]


def test_filter_skips_pt_only_conditions_for_netdisk_candidates() -> None:
    """
    网盘候选没有做种与促销语义，不应被 PT 专属规则淘汰。
    """
    module = FilterModule()
    module.rulehelper = _RuleHelper([SimpleNamespace(name="test", rule_string="SEED")])
    module.rule_set = {"SEED": {"seeders": 5}}

    torrent_candidate = TorrentInfo(title="Movie 2024 1080p", seeders=0)
    netdisk_candidate = TorrentInfo(
        title="Movie 2024 1080p",
        seeders=0,
        download_type="netdisk",
        netdisk_platform="quark",
    )

    filtered = module.filter_torrents(
        rule_groups=["test"],
        torrent_list=[torrent_candidate, netdisk_candidate],
    )

    assert torrent_candidate not in filtered
    assert netdisk_candidate in filtered


def test_refresh_netdisk_tokens_respects_interval_and_isolates_failures(monkeypatch) -> None:
    """
    CD 站点令牌刷新按各自间隔执行，单站点失败不影响其他站点，PT 站点不参与。
    """
    from app.chain.site import SiteChain

    chain = object.__new__(SiteChain)
    snapshots = [
        _snapshot(1, "pt", "PT 站点"),
        _snapshot(2, "cd", "网盘站点一"),
        _snapshot(3, "cd", "网盘站点二"),
    ]
    chain.site_repository = SimpleNamespace(list_active=lambda: snapshots)
    calls: list[int] = []

    def fake_refresh(site):
        """
        记录刷新调用，并让站点 3 失败。

        :param site: CD 站点配置
        :return: 站点 2 成功，站点 3 失败
        """
        calls.append(site["id"])
        return site["id"] != 3

    monkeypatch.setattr(SiteChain, "refresh_netdisk_token", lambda self, site: fake_refresh(site))
    site_module._netdisk_token_refreshed_at.clear()

    chain.refresh_netdisk_tokens()

    assert calls == [2, 3]
    assert set(site_module._netdisk_token_refreshed_at) == {2}

    chain.refresh_netdisk_tokens()

    # 站点 2 已到间隔不再登录；站点 3 上轮失败，下个节拍继续重试。
    assert calls == [2, 3, 3]


def test_apply_site_kinds_tags_indexer_from_snapshot() -> None:
    """
    资源包未携带类型时，用站点快照把 CD 站点标注为网盘站点，避免走 PT 索引器路径。
    """
    indexers = [{"id": 1, "name": "th"}]
    snapshots = [_snapshot(1, "cd", "th")]

    tagged = provider_module._apply_site_kinds(indexers, snapshots)

    assert tagged[0]["kind"] == "cd"
    assert provider_module._is_netdisk_site(tagged[0]) is True


def test_apply_site_kinds_defaults_unknown_site_to_pt() -> None:
    """
    快照中不存在的站点保持 PT 语义，避免误走网盘搜索。
    """
    indexers = [{"id": 9, "name": "未知站点"}]

    tagged = provider_module._apply_site_kinds(indexers, [])

    assert tagged[0]["kind"] == "pt"


class _Sites:
    """
    站点目录替身：只返回一个 PT 索引器，避免依赖真实资源包。
    """

    @staticmethod
    def get_indexers():
        """
        返回同步站点索引配置。

        :return: 单条 PT 站点索引配置
        """
        return [{"id": 1, "name": "PT 站点"}]

    @staticmethod
    async def async_get_indexers():
        """
        返回异步站点索引配置。

        :return: 单条 PT 站点索引配置
        """
        return [{"id": 1, "name": "PT 站点"}]


def test_sync_indexers_merges_cd_sites_from_repository(monkeypatch) -> None:
    """
    同步站点目录补上仓库中的 CD 站点，并用快照类型标注已有索引器。
    """
    monkeypatch.setattr(provider_module, "SitesHelper", _Sites)
    owner = object.__new__(provider_module._SearchProviderSyncOwner)
    owner.site_repository = SimpleNamespace(
        list_active=lambda: [_snapshot(1, "pt", "PT 站点"), _snapshot(2, "cd", "网盘站点")]
    )

    indexers = owner._sync_indexers([1, 2])

    assert [site["id"] for site in indexers] == [1, 2]
    assert [site["kind"] for site in indexers] == ["pt", "cd"]


def test_sync_indexers_without_repository_keeps_catalog(monkeypatch) -> None:
    """
    未装配站点仓库时保持原有资源包目录，不追加网盘站点。
    """
    monkeypatch.setattr(provider_module, "SitesHelper", _Sites)
    owner = object.__new__(provider_module._SearchProviderSyncOwner)

    indexers = owner._sync_indexers([1])

    assert [site["id"] for site in indexers] == [1]
    assert "kind" not in indexers[0]


def test_async_indexers_merges_cd_sites_from_repository(monkeypatch) -> None:
    """
    异步站点目录同样补上仓库中的 CD 站点。
    """
    monkeypatch.setattr(provider_module, "SitesHelper", _Sites)
    owner = object.__new__(provider_module._SearchProviderSyncOwner)

    async def list_active():
        """
        返回启用中的站点快照。

        :return: PT 与 CD 站点快照
        """
        return [_snapshot(1, "pt", "PT 站点"), _snapshot(2, "cd", "网盘站点")]

    owner.site_repository = SimpleNamespace(async_list_active=list_active)

    indexers = asyncio.run(owner._async_indexers([1, 2]))

    assert [site["id"] for site in indexers] == [1, 2]
    assert [site["kind"] for site in indexers] == ["pt", "cd"]


def test_async_indexers_without_repository_keeps_catalog(monkeypatch) -> None:
    """
    异步路径未装配站点仓库时同样不追加网盘站点。
    """
    monkeypatch.setattr(provider_module, "SitesHelper", _Sites)
    owner = object.__new__(provider_module._SearchProviderSyncOwner)

    indexers = asyncio.run(owner._async_indexers([1]))

    assert [site["id"] for site in indexers] == [1]
    assert "kind" not in indexers[0]


def test_sync_indexers_subtitles_skips_repository_projection(monkeypatch) -> None:
    """
    字幕搜索不投影 CD 站点，保持资源包原始目录。
    """
    monkeypatch.setattr(provider_module, "SitesHelper", _Sites)
    owner = object.__new__(provider_module._SearchProviderSyncOwner)
    owner.site_repository = SimpleNamespace(list_active=lambda: [_snapshot(2, "cd", "网盘站点")])

    assert owner._sync_indexers([1], subtitles=True) == []


def test_async_indexers_subtitles_skips_repository_projection(monkeypatch) -> None:
    """
    异步字幕搜索同样不投影 CD 站点。
    """
    monkeypatch.setattr(provider_module, "SitesHelper", _Sites)
    owner = object.__new__(provider_module._SearchProviderSyncOwner)

    async def list_active():
        """
        返回不应被读取的站点快照。

        :return: CD 站点快照
        """
        return [_snapshot(2, "cd", "网盘站点")]

    owner.site_repository = SimpleNamespace(async_list_active=list_active)

    assert asyncio.run(owner._async_indexers([1], subtitles=True)) == []


def test_async_search_routes_cd_site_to_netdisk_search(monkeypatch) -> None:
    """
    异步搜索流对 CD 站点改走网盘搜索入口，而不是 PT 索引器搜索。
    """
    calls: list[str] = []
    owner = object.__new__(provider_module.SearchProviderOwner)

    async def indexers(sites, *, subtitles=False, media_type=None):  # noqa: ARG001
        """
        返回固定的 CD 站点索引配置。

        :return: 单条 CD 站点配置
        """
        return [{"id": 2, "name": "网盘站点", "kind": "cd"}]

    async def plugin_results(**kwargs):  # noqa: ARG001
        """
        不返回插件资源。

        :return: 空列表
        """
        return []

    async def netdisk_results(**kwargs):  # noqa: ARG001
        """
        记录网盘搜索调用并返回一条候选。

        :return: 网盘候选列表
        """
        calls.append("netdisk")
        return [TorrentInfo(title="网盘候选", download_type="netdisk")]

    async def torrent_results(**kwargs):  # noqa: ARG001
        """
        记录不应发生的索引器搜索调用。

        :return: 空列表
        """
        calls.append("torrent")
        return []

    async def provider_events(*, indexer_sites, search_page, **kwargs):  # noqa: ARG001
        """
        只驱动单页搜索并发布追加事件，替代真实并发调度。

        :param indexer_sites: 站点配置列表
        :param search_page: 单页搜索回调
        """
        for site in indexer_sites:
            items = await search_page(site, 0)
            yield {"type": "append", "items": items}

    owner._async_indexers = indexers
    owner.async_search_plugin_torrents = plugin_results
    owner.async_search_netdisk_torrents = netdisk_results
    owner.async_search_site_torrents = torrent_results
    owner._iter_provider_events = provider_events
    owner._build_search_pages = lambda page=0: [0]

    results = asyncio.run(owner._async_search_all_sites(keyword="测试"))

    assert calls == ["netdisk"]
    assert [item.title for item in results] == ["网盘候选"]



def test_manual_page_groups_netdisk_keywords_per_round() -> None:
    """
    CD 站点的多个关键词拆成独立分组后同轮并发，PT 站点仍按轮次串行。
    """
    from app.chain.search import manual as manual_module

    class _Owner:
        """
        记录每轮提交的来源分组，替代真实站点分页调度器。
        """

        def __init__(self) -> None:
            """
            初始化来源分组记录。
            """
            self.calls: list[list[str]] = []

        async def _iter_site_page_results(self, indexer_sites, search_pages, search_page,  # noqa: ARG002
                                          should_continue, task_owner):  # noqa: ARG002
            """
            只记录本轮来源，不产出页面结果。

            :param indexer_sites: 本轮提交的来源列表
            """
            self.calls.append([site["key"] for site in indexer_sites])
            if False:
                yield  # pragma: no cover

    class _Manual:
        """
        提供 _read_pages 所需的最小单页搜索上下文。
        """

        def __init__(self, sites, queries, owner) -> None:
            """
            保存来源、查询与调度器替身。
            """
            self.sources = SimpleNamespace(sites=sites, queries=queries)
            self.owner = owner

        async def read(self, key: str, page: int):  # noqa: ARG002
            """
            返回固定的页事实与空候选。

            :param key: 来源标识
            :param page: 页码
            :return: 页事实与候选列表
            """
            return {"key": key, "page": page}, []

    def collect(sites, queries) -> list[list[str]]:
        """
        执行一次单页请求并返回每轮的来源分组。

        :param sites: 站点配置映射
        :param queries: 查询映射
        :return: 每轮提交的来源标识列表
        """
        owner = _Owner()
        manual = _Manual(sites, queries, owner)

        async def run() -> None:
            """
            消费异步生成器，触发分组与提交。
            """
            async for _ in manual_module._read_pages(manual, ["k1", "k2"], 0):
                pass

        asyncio.run(run())
        return owner.calls

    cd_sites = {"1": {"id": 1, "kind": "cd", "name": "CD 站点"}}
    pt_sites = {"2": {"id": 2, "kind": "pt", "name": "PT 站点"}}
    cd_queries = {"k1": {"site": "1", "keyword": "仙逆"}, "k2": {"site": "1", "keyword": "仙逆 4K"}}
    pt_queries = {"k1": {"site": "2", "keyword": "仙逆"}, "k2": {"site": "2", "keyword": "仙逆 4K"}}

    assert collect(cd_sites, cd_queries) == [["k1", "k2"]]
    assert collect(pt_sites, pt_queries) == [["k1"], ["k2"]]


def test_scan_sources_route_netdisk_site_to_netdisk_search() -> None:
    """
    渐进式搜索流对 CD 站点改走网盘搜索，PT 站点仍走索引器搜索。
    """
    from app.chain.search import scan as scan_module
    from app.schemas.types import MediaType

    class _Owner:
        """
        记录搜索入口调用，替代真实搜索链。
        """

        def __init__(self) -> None:
            """
            初始化调用记录。
            """
            self.calls: list[tuple[str, int]] = []

        def search_netdisk_torrents(self, site=None, keyword=None, mtype=None, page=0):  # noqa: ARG002
            """
            记录网盘搜索调用并返回一条网盘候选。

            :param site: 站点配置
            :return: 网盘候选列表
            """
            self.calls.append(("netdisk", site["id"]))
            return [TorrentInfo(title="网盘候选")]

        def search_site_torrents(self, site=None, keyword=None, mtype=None, page=0):  # noqa: ARG002
            """
            记录索引器搜索调用并返回一条 PT 候选。

            :param site: 站点配置
            :return: PT 候选列表
            """
            self.calls.append(("torrent", site["id"]))
            return [TorrentInfo(title="PT 候选")]

    def fetch_for(kind: str):
        """
        构造只含单站点单查询的搜索来源并取一页。

        :param kind: 站点类型
        :return: 调用记录与页面结果
        """
        owner = _Owner()
        sources = object.__new__(scan_module.SearchSources)
        sources.owner = owner
        sources.activity = None
        sources.media = SimpleNamespace(type=MediaType.UNKNOWN)
        sources.sites = {"1": {"id": 1, "kind": kind, "name": "站点"}}
        sources.queries = {"1:k": {"site": "1", "keyword": "k"}}
        return owner, sources.fetch("1:k", 0)

    owner, page = fetch_for("cd")
    assert owner.calls == [("netdisk", 1)]
    assert [item.title for item in page.torrents] == ["网盘候选"]

    owner, page = fetch_for("pt")
    assert owner.calls == [("torrent", 1)]
    assert [item.title for item in page.torrents] == ["PT 候选"]
