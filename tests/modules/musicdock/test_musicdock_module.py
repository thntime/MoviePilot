"""
验证 MusicDock 的严格匹配、别名边界、预检过滤与按实际音质排序。
"""

from __future__ import annotations

from typing import Any

import pytest

import app.modules.musicdock as musicdock_module
from app.adapters.musicdock.client import MusicDockError
from app.domain.context import MusicInfo
from app.modules.musicdock import MusicDockModule
from app.schemas.types import MediaType


class FakeMusicDockClient:
    """
    提供搜索与预检响应的最小替身，并记录调用参数。
    """

    def __init__(self, payload: dict[str, Any], checks: list[dict[str, Any]]) -> None:
        self.payload = payload
        self.checks = checks
        self.search_calls: list[tuple[str, int]] = []
        self.check_calls: list[tuple[list[str], str]] = []

    def search(self, keyword: str, limit: int = 30) -> dict[str, Any]:
        """
        返回预设搜索结果。
        """
        self.search_calls.append((keyword, limit))
        return self.payload

    def check(self, uids: list[str], quality: str = "lossless") -> list[dict[str, Any]]:
        """
        只返回请求 UID 对应的预设预检项。
        """
        self.check_calls.append((list(uids), quality))
        wanted = set(uids)
        return [item for item in self.checks if item["uid"] in wanted]


def _music(**overrides: Any) -> MusicInfo:
    """
    构造周杰伦《晴天》的单曲目标。
    """
    values: dict[str, Any] = {
        "title": "晴天",
        "artists": ["周杰伦"],
        "duration": 269,
        "music_type": "recording",
    }
    values.update(overrides)
    return MusicInfo(**values)


def _track(uid: str, title: str = "晴天", artists: list[str] | None = None,
           duration: int = 269, **overrides: Any) -> dict[str, Any]:
    """
    构造 MusicDock 搜索接口的一条曲目。
    """
    values: dict[str, Any] = {
        "uid": uid,
        "source": uid.split(":", 1)[0],
        "source_id": uid.split(":", 1)[-1],
        "title": title,
        "artists": artists if artists is not None else ["周杰伦"],
        "artist_text": " / ".join(artists or ["周杰伦"]),
        "album": "叶惠美",
        "duration": duration,
        "qualities": ["flac", "320k"],
        "lossless": True,
    }
    values.update(overrides)
    return values


def _check(uid: str, quality: str = "flac", ext: str = "flac",
           available: bool = True, size: int = 21041357) -> dict[str, Any]:
    """
    构造 MusicDock 预检接口的一条结果。
    """
    return {
        "uid": uid,
        "available": available,
        "quality": quality if available else "",
        "ext": ext if available else "",
        "size": size if available else 0,
        "bitrate": 1497 if quality == "flac" else 320,
        "reason": "" if available else "音频不可读",
    }


def _site(**overrides: Any) -> dict[str, Any]:
    """
    构造 MusicDock 站点配置。
    """
    values: dict[str, Any] = {
        "id": 42,
        "name": "MusicDock",
        "domain": "musicdock.example",
        "url": "http://musicdock.example:3400",
        "kind": "musicdock",
        "auth_type": "auth",
        "username": "admin",
        "password": "secret",
        "timeout": 90,
        "pri": 1,
    }
    values.update(overrides)
    return values


def test_search_returns_only_exact_available_tracks(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    同名异歌手、翻唱、钢琴版、KTV 伴奏、现场和混音都不得显示。
    """
    good = _track("netease:good")
    tracks = [
        good,
        _track("netease:jay", artists=["Jay"], duration=112),
        _track("kuwo:female", title="晴天 (女声版)", artists=["GYBeat"]),
        _track("kuwo:piano", title="晴天 (钢琴版) [原唱: 周杰伦]", artists=["纪钧瀚"]),
        _track("netease:ktv", title="晴天 (KTV版伴奏)"),
        _track("netease:live", title="晴天 (Live)"),
        _track("netease:remix", title="晴天 (DJ混音)"),
        _track("netease:other", artists=["刘瑞琦"]),
    ]
    payload = {"results": {"netease": {"tracks": tracks, "error": ""}}}
    checks = [_check(item["uid"]) for item in tracks]
    checks.append(_check("netease:not-searched"))
    fake = FakeMusicDockClient(payload, checks)
    monkeypatch.setattr(musicdock_module, "get_client", lambda site: fake)

    result = MusicDockModule().search_torrents(_site(), "周杰伦 晴天", mediainfo=_music())

    assert result is not None
    assert [item.enclosure for item in result] == [
        "musicdock://42/netease%3Agood?quality=lossless&expected=flac"
    ]
    assert result[0].download_type == "musicdock"
    assert "晴天" in (result[0].title or "")
    assert "[FLAC]" in (result[0].title or "")
    assert fake.check_calls == [(["netease:good"], "lossless")]


def test_search_uses_only_target_musicinfo_aliases(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    Jay Chou 只在目标 MusicInfo 明确声明为已验证别名时才可命中。
    """
    payload = {"results": {"qq": {"tracks": [_track("qq:alias", artists=["Jay Chou"])], "error": ""}}}
    checks = [_check("qq:alias")]
    fake = FakeMusicDockClient(payload, checks)
    monkeypatch.setattr(musicdock_module, "get_client", lambda site: fake)

    without_alias = MusicDockModule().search_torrents(_site(), "晴天", mediainfo=_music())
    with_alias = MusicDockModule().search_torrents(
        _site(), "晴天", mediainfo=_music(artist_aliases=["Jay Chou"])
    )

    assert without_alias == []
    assert with_alias is not None and len(with_alias) == 1


def test_search_ignores_search_metadata_and_sorts_by_preflight_quality(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    是否无损和顺序只依据本次 /api/tracks/check，不采信搜索元数据。
    """
    search_says_lossless = _track("netease:search-lossless", lossless=True, qualities=["flac"])
    search_says_mp3 = _track("netease:search-mp3", lossless=False, qualities=["320k"])
    payload = {"results": {"netease": {"tracks": [search_says_lossless, search_says_mp3], "error": ""}}}
    checks = [
        _check("netease:search-lossless", quality="320k", ext="mp3", size=8_000_000),
        _check("netease:search-mp3", quality="flac", ext="flac", size=21_000_000),
    ]
    fake = FakeMusicDockClient(payload, checks)
    monkeypatch.setattr(musicdock_module, "get_client", lambda site: fake)

    result = MusicDockModule().search_torrents(_site(), "晴天", mediainfo=_music())

    assert result is not None
    assert len(result) == 2
    assert "[FLAC]" in (result[0].title or "")
    assert "search-mp3" in (result[0].enclosure or "")
    assert "[320K]" in (result[1].title or "")
    assert "expected=flac" in (result[0].enclosure or "")
    assert "expected=320k" in (result[1].enclosure or "")


def test_search_drops_unavailable_and_skips_check_when_no_exact_match(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    预检不可用的整曲不显示；没有任何精确匹配时不调用预检接口。
    """
    good = _track("netease:unavailable")
    payload = {"results": {"netease": {"tracks": [good], "error": ""}}}
    fake = FakeMusicDockClient(payload, [_check(good["uid"], available=False)])
    monkeypatch.setattr(musicdock_module, "get_client", lambda site: fake)
    assert MusicDockModule().search_torrents(_site(), "晴天", mediainfo=_music()) == []

    wrong_payload = {"results": {"netease": {"tracks": [_track("netease:wrong", artists=["Jay"])], "error": ""}}}
    wrong_fake = FakeMusicDockClient(wrong_payload, [])
    monkeypatch.setattr(musicdock_module, "get_client", lambda site: wrong_fake)
    assert MusicDockModule().search_torrents(_site(), "晴天", mediainfo=_music()) == []
    assert wrong_fake.check_calls == []


def test_search_requires_known_music_target(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    没有目标 MusicInfo 的泛关键词搜索不能展示 MusicDock 候选。
    """
    called = False

    def fail_get_client(site: dict[str, Any]) -> Any:
        """
        被调用说明在缺少目标时仍发起了搜索。
        """
        nonlocal called
        called = True
        raise AssertionError("不应创建 MusicDock 客户端")

    monkeypatch.setattr(musicdock_module, "get_client", fail_get_client)

    assert MusicDockModule().search_torrents(_site(), "晴天") == []
    assert called is False


def test_site_connection_reports_login_success_and_wrong_password(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    连接测试实际调用登录：正确凭据成功，错密码必须返回明确失败。
    """

    class LoginClient:
        """
        仅记录 login 调用的连接测试替身。
        """

        def __init__(self, error: str | None = None) -> None:
            """
            保存登录失败原因。
            """
            self.error = error
            self.calls = 0

        def login(self) -> None:
            """
            模拟登录成功或抛出 MusicDock 认证错误。
            """
            self.calls += 1
            if self.error:
                raise MusicDockError(self.error)

    good = LoginClient()
    monkeypatch.setattr(musicdock_module, "get_client", lambda site: good)
    success = MusicDockModule().test_site(_site())
    assert success.supported is True
    assert success.success is True
    assert "连接成功" in (success.message or "")
    assert good.calls == 1

    bad = LoginClient("用户名或密码错误")
    monkeypatch.setattr(musicdock_module, "get_client", lambda site: bad)
    failed = MusicDockModule().test_site(_site(password="wrong"))
    assert failed.supported is True
    assert failed.success is False
    assert "用户名或密码错误" in (failed.message or "")
    assert bad.calls == 1


def test_musicdock_search_and_download_modules_are_registered() -> None:
    """
    宿主能力清单必须真实注册搜索模块与直接下载模块。
    """
    from app.application.module import get_module_manager

    manager = get_module_manager()
    search_modules = {module.__class__.__name__ for module in manager.get_running_modules("search_torrents")}
    download_modules = {module.__class__.__name__ for module in manager.get_running_modules("download")}

    assert "MusicDockModule" in search_modules
    assert "MusicDockDownloaderModule" in download_modules


def test_search_chain_host_dispatch_passes_mediainfo(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    真实的模块调度路径只调用 MusicDock 模块，并把目标 MusicInfo 传入。
    """
    good = _track("netease:good")
    fake = FakeMusicDockClient(
        {"results": {"netease": {"tracks": [good], "error": ""}}},
        [_check("netease:good")],
    )
    monkeypatch.setattr(musicdock_module, "get_client", lambda site: fake)
    from app.chain.search.facade import SearchChain

    result = SearchChain().search_musicdock_torrents(
        site=_site(),
        keyword="晴天",
        mtype=MediaType.MUSIC,
        page=0,
        mediainfo=_music(),
    )

    assert len(result) == 1
    assert result[0].enclosure and "netease%3Agood" in result[0].enclosure
