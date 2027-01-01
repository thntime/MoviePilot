"""
种子标题片段匹配回归，防止带标点的英文单词被当作完整作品名。
"""

from unittest.mock import Mock

import pytest

from app.application.torrent.download import TorrentHelper
from app.chain.search import SearchChain
from app.chain.search import result as search_module
from app.domain.context import MediaInfo, TorrentInfo
from app.domain.metainfo import MetaInfo
from app.schemas.types import MediaSource, MediaType


@pytest.fixture
def target() -> MediaInfo:
    """
    构造与 Issue #7019 相同的待播剧身份及英文别名。
    """
    return MediaInfo(
        media_source=MediaSource.TMDB,
        media_id="279923",
        tmdb_id=279923,
        title="醉梦",
        original_title="醉梦",
        names=["Dream"],
        type=MediaType.TV,
        year="2026",
        season_years={1: "2026"},
        seasons={1: [1]},
    )


@pytest.mark.parametrize("fragment", ["Dream!", "Dream！", "(Dream)", "Dream?", "Dream。", "Dream\u200b"])
@pytest.mark.parametrize("field", ["title", "description"])
def test_english_fragment_cannot_match_alias_after_punctuation(target, fragment, field):
    """
    英文单词附带标点或零宽字符时仍不能成为标题片段证据。
    """
    if field == "title":
        target.original_title = "Dream"
    torrent = TorrentInfo(
        title=f"BanG {fragment} YUME MITA S01 1080p WEB-DL" if field == "title"
        else "BanG Dream YUME MITA S01 1080p WEB-DL",
        description=f"BanG {fragment} It's MyGO!!!!! | 01-13 日语+简繁字幕"
        if field == "description" else None,
        category=MediaType.TV.value,
    )
    meta = MetaInfo(title=torrent.title, subtitle=torrent.description)

    assert not TorrentHelper.match_torrent(target, meta, torrent)


@pytest.mark.parametrize("description", ["BanG Dream! It's MyGO!!!!! | 01-13 日语+简繁字幕", "【】 | !!!"])
def test_empty_normalized_alias_is_not_matching_evidence(target, description):
    """
    空白或纯标点别名不能与副标题里的空片段相交。
    """
    target.names = [" ", "!!!", "\u200b"]
    torrent = TorrentInfo(title="Unrelated S01 1080p WEB-DL", description=description)

    assert not TorrentHelper.match_torrent(target, MetaInfo(torrent.title), torrent)


@pytest.mark.parametrize(
    ("title", "description"),
    [
        ("醉梦 S01 2026 1080p WEB-DL", None),
        ("Dream S01 2026 1080p WEB-DL", None),
        ("Dream! S01 2026 1080p WEB-DL", None),
        ("Other Title S01 2026 1080p WEB-DL", "【醉梦！】 | 国语中字"),
        ("Other Title S01 2026 1080p WEB-DL 【醉梦！】", None),
    ],
)
def test_complete_titles_and_chinese_fragments_still_match(target, title, description):
    """
    完整英文别名和有效中文片段继续匹配，不受英文碎片过滤影响。
    """
    torrent = TorrentInfo(title=title, description=description)
    meta = MetaInfo(title=title, subtitle=description)

    assert TorrentHelper.match_torrent(target, meta, torrent)


def test_complete_multiword_alias_still_matches(target):
    """
    英文多词别名仍按完整解析名称比较。
    """
    target.names = ["Drunken Dream!"]
    torrent = TorrentInfo(title="Drunken Dream S01 2026 1080p WEB-DL")

    assert TorrentHelper.match_torrent(target, MetaInfo(torrent.title), torrent)


@pytest.mark.parametrize("year", ["", "2026 "])
def test_subscription_search_drops_bang_dream_candidates(target, monkeypatch, year):
    """
    搜索结果在产生可下载候选之前排除带标点的 Dream 误匹配。
    """
    torrents = [
        TorrentInfo(
            title=f"BanG Dream YUME MITA S01 {year}1080p friDay WEB-DL AAC2.0 H.264-CHDWEB",
            description="BanG Dream! YUME∞MITA | 01-13 日语+简繁字幕",
            category=MediaType.TV.value,
        ),
        TorrentInfo(
            title="醉梦 S01 2026 1080p WEB-DL",
            description="醉梦 | 国语中字",
            category=MediaType.TV.value,
        ),
    ]
    media_chain = Mock()
    monkeypatch.setattr(search_module, "MediaChain", Mock(return_value=media_chain))
    monkeypatch.setattr(TorrentHelper, "sort_torrents", staticmethod(lambda contexts: contexts))

    contexts = object.__new__(SearchChain)._parse_result(
        torrents=torrents,
        mediainfo=target,
        rule_groups=[],
    )

    assert [context.torrent_info.title for context in contexts] == [torrents[1].title]
    media_chain.recognize_by_meta.assert_not_called()


@pytest.fixture
def xiakexing() -> MediaInfo:
    """
    构造带年份前缀与修饰词的真实网盘资源所对应的目标剧集身份。
    """
    return MediaInfo(
        media_source=MediaSource.TMDB,
        media_id="94070",
        tmdb_id=94070,
        title="侠客行",
        original_title="侠客行",
        names=["侠客行", "俠客行", "Ode to Gallantry"],
        type=MediaType.TV,
        year="2002",
        season_years={1: "2002"},
        seasons={1: list(range(1, 41))},
    )


def test_title_with_year_prefix_and_suffix_matches_same_work(xiakexing):
    """
    标题把年份写在名称前并带修饰词时，只要年份一致且包含目标名就视为同一作品。
    """
    torrent = TorrentInfo(
        title="《2002侠客行吴健高清版》 S01E01-E40",
        description="吴健版侠客行，武侠经典重现江湖。剧情紧凑打戏精彩",
        download_type="netdisk",
        netdisk_platform="baidu",
    )

    assert TorrentHelper.match_torrent(xiakexing, MetaInfo(torrent.title, torrent.description), torrent)


def test_contains_match_rejects_same_prefix_different_year(xiakexing):
    """
    同前缀作品年份不同时不得靠名称包含通过匹配。
    """
    torrent = TorrentInfo(
        title="侠客行不通 (2025) S01E01-E30",
        description="喜剧 武侠 国产剧",
    )

    assert not TorrentHelper.match_torrent(xiakexing, MetaInfo(torrent.title, torrent.description), torrent)


def test_contains_match_requires_year_in_title(xiakexing):
    """
    标题没有年份时不启用包含匹配，避免无年份候选被放宽。
    """
    torrent = TorrentInfo(
        title="侠客行吴健高清版 S01E01-E40",
        description="吴健版侠客行",
    )

    assert not TorrentHelper.match_torrent(xiakexing, MetaInfo(torrent.title, torrent.description), torrent)


def test_contains_match_skips_english_alias_substring(target):
    """
    英文别名不做子串匹配，BanG Dream 不能因包含 Dream 而命中。
    """
    torrent = TorrentInfo(
        title="BanG Dream YUME MITA S01 2026 1080p WEB-DL",
        description="BanG Dream! YUME∞MITA | 01-13 日语+简繁字幕",
        category=MediaType.TV.value,
    )

    assert not TorrentHelper.match_torrent(target, MetaInfo(torrent.title, torrent.description), torrent)


@pytest.fixture
def shameless() -> MediaInfo:
    """
    构造《无耻之徒》(2011) 的目标身份，带各季年份与集数拓扑。
    """
    return MediaInfo(
        media_source=MediaSource.TMDB,
        media_id="34307",
        tmdb_id=34307,
        title="无耻之徒",
        original_title="Shameless",
        names=["无耻之徒", "Shameless", "無恥之徒"],
        type=MediaType.TV,
        year="2011",
        season_years={season: str(2010 + season) for season in range(1, 12)},
        seasons={season: list(range(1, 13)) for season in range(1, 12)},
    )


@pytest.mark.parametrize(
    "title",
    [
        "无耻之徒（1-11季）S01E01-E12",
        "无耻之徒（全集）S01E01-E12",
        "《无耻之徒》S01E01-E12",
    ],
)
def test_full_width_bracket_and_book_title_match_same_work(shameless, title):
    """
    全角括号或书名号紧贴剧名时仍应识别出同一作品，不再被判身份不匹配。
    """
    torrent = TorrentInfo(
        title=title,
        description=None,
        download_type="netdisk",
        netdisk_platform="quark",
    )

    assert TorrentHelper.match_torrent(shameless, MetaInfo(torrent.title), torrent)


@pytest.mark.parametrize(
    "title",
    [
        "大汉无耻之徒 王者勿扰 S01E01-E12",
        "法国电影《无耻之徒》 [2024] S01E01-E12",
        "无耻之徒之无耻堂 S01E01-E12",
        "无耻之徒（2024）S01E01-E12",
        "俄版无耻之徒 犯罪喜剧类俄剧 S01E01-E12",
    ],
)
def test_same_name_other_works_still_rejected(shameless, title):
    """
    同名不同作品、带修饰前缀或年份不同的标题仍不得匹配。
    """
    torrent = TorrentInfo(
        title=title,
        description=None,
        download_type="netdisk",
        netdisk_platform="quark",
    )

    assert not TorrentHelper.match_torrent(shameless, MetaInfo(torrent.title), torrent)



def test_dated_alias_still_rejects_other_work():
    """资源自带旧剧年份时仍拒绝误归到续集。"""
    sequel = MediaInfo(media_source=MediaSource.Douban, media_id="34607563",
                       title="第二个信号", names=["Signal"], type=MediaType.TV,
                       year="2026", season_years={1: "2026"}, seasons={1: [1]})
    original = MediaInfo(media_source=MediaSource.TMDB, media_id="64840",
                         title="信号", type=MediaType.TV, year="2016")
    torrent = TorrentInfo(title="Signal S01 2016 1080p WEB-DL")
    matched, _ = TorrentHelper.match_same_work_evidence(sequel, original, MetaInfo(torrent.title))

    assert not matched



@pytest.mark.parametrize("cache_hit", [True, False])
def test_undated_alias_survives_unrelated_cached_recognition(monkeypatch, cache_hit):
    """跨来源缓存命中旧剧或未命中时，无年份续集资源均保留。"""
    sequel = MediaInfo(media_source=MediaSource.Douban, media_id="34607563",
                       title="第二个信号", names=["Signal"], type=MediaType.TV,
                       year="2026", season_years={1: "2026"}, seasons={1: [1]})
    original = MediaInfo(media_source=MediaSource.TMDB, media_id="64840",
                         title="信号", names=["Signal"], type=MediaType.TV,
                         year="2016", season_years={1: "2016"}, seasons={1: [1]})
    torrent = TorrentInfo(title="Signal S01 1080p WEB-DL", category=MediaType.TV.value)
    media_chain = Mock()
    media_chain.recognize_by_meta.return_value = original if cache_hit else None
    monkeypatch.setattr(search_module, "MediaChain", Mock(return_value=media_chain))

    assert search_module._match_source(torrent, MetaInfo(torrent.title), sequel, {}) == "title"
    media_chain.recognize_by_meta.assert_called_once()


ANNUAL_ARC_TITLES = [
    "斗罗大陆Ⅱ绝世唐门 年番4 (2026) 4K WEB-DL 2160p-臻彩-第186集",
    "斗罗大陆Ⅱ绝世唐门（2026）4K 10bit 立体环绕声 更至EP186 S01E185-E186",
    "斗罗大陆Ⅱ 绝世唐门\u200e (2026) 4K SDR 臻彩 中字【1.3GB/集】更186集，斗罗大陆2",
]


@pytest.fixture
def annual_arc_target() -> MediaInfo:
    """
    构造单季跨年播出的年度连载动画目标，首播 2023，更新到 2026/2027。
    """
    return MediaInfo(
        media_source=MediaSource.TMDB,
        media_id="228429",
        tmdb_id=228429,
        title="斗罗大陆Ⅱ绝世唐门",
        original_title="斗罗大陆Ⅱ绝世唐门",
        names=["斗罗大陆Ⅱ绝世唐门", "斗罗大陆2：绝世唐门", "Soul Land 2: The Peerless Tang Clan"],
        type=MediaType.TV,
        year="2023",
        first_air_date="2023-06-24",
        last_air_date="2026-12-11",
        next_episode_to_air={"air_date": "2027-01-01", "episode_number": 186, "season_number": 1},
        status="Returning Series",
        number_of_episodes=202,
        number_of_seasons=1,
        season_years={1: "2023"},
        seasons={1: list(range(1, 203))},
    )


@pytest.mark.parametrize("title", ANNUAL_ARC_TITLES)
def test_annual_arc_later_year_matches_single_season_target(annual_arc_target, title):
    """
    年度连载单季跨年播出时，后续年度资源仍匹配同一作品。
    """
    torrent = TorrentInfo(
        title=title,
        category=MediaType.TV.value,
        download_type="netdisk",
        netdisk_platform="quark",
    )

    assert TorrentHelper.match_torrent(annual_arc_target, MetaInfo(title), torrent)


@pytest.mark.parametrize(("title", "recognized"), [
    (ANNUAL_ARC_TITLES[0], False),
    (ANNUAL_ARC_TITLES[1], True),
    (ANNUAL_ARC_TITLES[2], True),
])
def test_annual_arc_later_year_passes_identity_check(
    annual_arc_target, monkeypatch, title, recognized
):
    """
    年番资源经同作品识别确认，或识别不到反证时，都能进入最终结果。
    """
    torrent = TorrentInfo(
        title=title,
        category=MediaType.TV.value,
        download_type="netdisk",
        netdisk_platform="quark",
    )
    media_chain = Mock()
    media_chain.recognize_by_meta.return_value = annual_arc_target if recognized else None
    monkeypatch.setattr(search_module, "MediaChain", Mock(return_value=media_chain))

    assert search_module._match_source(
        torrent, MetaInfo(title), annual_arc_target, {}
    ) == "title"
    media_chain.recognize_by_meta.assert_called_once()


def test_annual_arc_first_year_pack_still_matches(annual_arc_target):
    """
    首播年份的旧合集继续按原标题匹配，不受后续年度篇放宽影响。
    """
    torrent = TorrentInfo(
        title="斗罗大陆Ⅱ绝世唐门 年番1 (2023)",
        category=MediaType.TV.value,
        download_type="netdisk",
        netdisk_platform="quark",
    )

    assert TorrentHelper.match_torrent(annual_arc_target, MetaInfo(torrent.title), torrent)


def test_annual_arc_same_name_other_work_still_rejected(annual_arc_target, monkeypatch):
    """
    资源名称相同但识别为另一部同年份作品时，仍不得按年度续篇接收。
    """
    title = ANNUAL_ARC_TITLES[1]
    torrent = TorrentInfo(
        title=title,
        category=MediaType.TV.value,
        download_type="netdisk",
        netdisk_platform="quark",
    )
    remake = MediaInfo(
        media_source=MediaSource.TMDB,
        media_id="999999",
        tmdb_id=999999,
        title="斗罗大陆Ⅱ绝世唐门",
        type=MediaType.TV,
        year="2026",
        season_years={1: "2026"},
        seasons={1: list(range(1, 30))},
    )
    media_chain = Mock()
    media_chain.recognize_by_meta.return_value = remake
    monkeypatch.setattr(search_module, "MediaChain", Mock(return_value=media_chain))

    assert search_module._match_source(
        torrent, MetaInfo(title), annual_arc_target, {}
    ) is None


def test_annual_arc_year_outside_airing_range_still_rejected(annual_arc_target):
    """
    超出目标已知播出年份范围的资源不得借年度续篇名义放行。
    """
    title = "斗罗大陆Ⅱ绝世唐门 年番4 (2028) 4K WEB-DL 2160p-臻彩-第190集"
    torrent = TorrentInfo(
        title=title,
        category=MediaType.TV.value,
        download_type="netdisk",
        netdisk_platform="quark",
    )

    assert not TorrentHelper.match_torrent(annual_arc_target, MetaInfo(title), torrent)
