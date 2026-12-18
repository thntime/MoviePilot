"""
MusicDock 单曲订阅自动下载与专辑逐曲补齐的集成测试。
"""

from contextlib import contextmanager
from dataclasses import fields
from types import SimpleNamespace
from typing import Any, Iterator
from unittest.mock import Mock

import pytest

import app.modules.musicdock as musicdock_module
from app.application.subscription.contract import SubscriptionSnapshot
from app.application.subscription.mutation import SubscriptionMutation
from app.chain.download import DownloadChain
from app.chain.media import MediaChain
from app.chain.search import SearchChain
from app.chain.subscribe.facade import SubscribeChain
from app.domain.context import Context, MusicAlbumInfo, MusicInfo
from app.domain.meta.metamusic import MetaMusic
from app.domain.music import music_album_track_key
from app.schemas.types import MediaType


def _musicdock_snapshot() -> SimpleNamespace:
    """
    构造搜索链使用的启用 MusicDock 站点快照。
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


def _subscription(**overrides: Any) -> SubscriptionSnapshot:
    """
    构造使用 MusicDock 的单曲或专辑订阅快照。
    """
    values: dict[str, Any] = {
        "id": 7,
        "name": "夜曲",
        "year": "2005",
        "type": MediaType.MUSIC.value,
        "media_source": "musicbrainz",
        "media_id": "recording-1",
        "music_type": "recording",
        "downloaded_tracks": None,
        "state": "R",
        "username": "admin",
        "sites": [42],
        "best_version": 0,
    }
    values.update(overrides)
    return SubscriptionSnapshot(**values)


class _MemorySubscriptionRepository:
    """
    用可变快照验证多轮订阅记账的最小内存仓库。
    """

    def __init__(self, subscribe: SubscriptionSnapshot) -> None:
        """
        保存当前订阅快照。
        """
        self.snapshot = subscribe

    def get(self, subscribe_id: int) -> SubscriptionSnapshot | None:
        """
        返回当前订阅快照。
        """
        return self.snapshot if subscribe_id == self.snapshot.id else None


@contextmanager
def _mutation_scope(repository: _MemorySubscriptionRepository) -> Iterator[SimpleNamespace]:
    """
    提供会实际更新内存快照的同步订阅修改作用域。
    """

    class _Mutation:
        """
        记录一次订阅更新并替换仓库快照。
        """

        def update(
            self,
            subscribe_id: int,
            payload: dict[str, Any],
            _actor: Any,
            *,
            existing: SubscriptionSnapshot | None = None,
            scene: str = "update",
            **_kwargs: Any,
        ) -> SubscriptionMutation:
            """
            将 payload 合并到最新快照并返回事务结果。
            """
            old = existing or repository.get(subscribe_id)
            assert old is not None
            old_values = {field.name: getattr(old, field.name) for field in fields(SubscriptionSnapshot)}
            new_values = {**old_values, **payload}
            snapshot = SubscriptionSnapshot(**new_values)
            repository.snapshot = snapshot
            return SubscriptionMutation(snapshot=snapshot, old=old_values, new=new_values)

    yield SimpleNamespace(update=_Mutation().update)


def _track(
    uid: str,
    title: str,
    artists: list[str] | None = None,
    album: str = "11月的萧邦",
    duration: int = 229,
    **overrides: Any,
) -> dict[str, Any]:
    """
    构造本地假 MusicDock 搜索接口返回的一条曲目。
    """
    artist_values = artists or ["周杰伦"]
    values: dict[str, Any] = {
        "uid": uid,
        "source": uid.split(":", 1)[0],
        "source_id": uid.split(":", 1)[-1],
        "title": title,
        "artists": artist_values,
        "artist_text": " / ".join(artist_values),
        "album": album,
        "duration": duration,
        "qualities": ["flac", "320k"],
        "lossless": True,
    }
    values.update(overrides)
    return values


class _FakeMusicDockClient:
    """
    本地假 MusicDock：返回可配置曲目、预检结果与音质。
    """

    def __init__(
        self,
        tracks: list[dict[str, Any]],
        *,
        unavailable: set[str] | None = None,
        qualities: dict[str, str] | None = None,
    ) -> None:
        """
        保存搜索曲目、不可下载 uid 和每首预检音质。
        """
        self.tracks = tracks
        self.unavailable = unavailable or set()
        self.qualities = qualities or {}
        self.search_calls: list[str] = []
        self.check_calls: list[tuple[list[str], str]] = []

    def search(self, keyword: str, limit: int = 30) -> dict[str, Any]:
        """
        返回所有本地曲目，由真实 MusicDock 模块执行严格匹配。
        """
        self.search_calls.append(keyword)
        return {"results": {"netease": {"tracks": list(self.tracks), "error": ""}}}

    def check(self, uids: list[str], quality: str = "lossless") -> list[dict[str, Any]]:
        """
        按 uid 返回预检可用性与实际音质。
        """
        self.check_calls.append((list(uids), quality))
        results = []
        for track in self.tracks:
            uid = track["uid"]
            if uid not in uids:
                continue
            available = uid not in self.unavailable
            actual = self.qualities.get(uid, "flac")
            ext = "flac" if actual == "flac" else "mp3"
            results.append({
                "uid": uid,
                "available": available,
                "quality": actual if available else "",
                "ext": ext if available else "",
                "size": 21041357 if available and actual == "flac" else 8563065 if available else 0,
                "bitrate": 1497 if actual == "flac" else 320,
                "reason": "" if available else "音频不可读",
            })
        return results


def _target(title: str, artists: list[str] | None = None, **overrides: Any) -> MusicInfo:
    """
    构造订阅目标单曲。
    """
    values: dict[str, Any] = {
        "media_source": "musicbrainz",
        "media_id": "recording-1",
        "title": title,
        "artists": artists or ["周杰伦"],
        "album": "11月的萧邦",
        "duration": 229,
    }
    values.update(overrides)
    return MusicInfo(**values)


def _album_target() -> MusicInfo:
    """
    构造两首曲目的目标专辑。
    """
    return MusicInfo(
        media_source="musicbrainz",
        media_id="group-1",
        musicbrainz_release_group_id="group-1",
        musicbrainz_release_id="release-1",
        music_type="album",
        title="测试专辑",
        album="测试专辑",
        artists=["周杰伦"],
        total_tracks=2,
        total_discs=1,
    )


def _album_detail() -> MusicAlbumInfo:
    """
    构造目标元数据源返回的两首专辑曲目表。
    """
    return MusicAlbumInfo(
        media_source="musicbrainz",
        media_id="group-1",
        musicbrainz_release_group_id="group-1",
        musicbrainz_release_id="release-1",
        title="测试专辑",
        artists=["周杰伦"],
        tracks=[
            _target("曲目一", media_id="recording-1", album="测试专辑", track_number=1, disc_number=1),
            _target("曲目二", media_id="recording-2", album="测试专辑", track_number=2, disc_number=1),
        ],
    )


def _prepare_chain(
    monkeypatch: pytest.MonkeyPatch,
    subscribe: SubscriptionSnapshot,
    target: MusicInfo,
    client: _FakeMusicDockClient,
    *,
    album: MusicAlbumInfo | None = None,
) -> tuple[SubscribeChain, _MemorySubscriptionRepository, DownloadChain, SearchChain, Mock]:
    """
    安装真实搜索链、真实下载链候选选择与内存订阅仓库，只替换外部 MusicDock 客户端。
    """
    snapshot = _musicdock_snapshot()
    repository = _MemorySubscriptionRepository(subscribe)
    chain = SubscribeChain()
    chain.subscription_repository = repository
    chain.site_repository = SimpleNamespace(list_active=lambda: [snapshot])
    chain.sync_subscription_mutation_scope = lambda: _mutation_scope(repository)
    chain._prepare_music_subscribe = lambda current: (
        current, target, MetaMusic.from_music_info(target),
    )
    monkeypatch.setattr(musicdock_module, "get_client", lambda site: client)
    monkeypatch.setattr(
        "app.chain.search.provider.SitesHelper",
        lambda: SimpleNamespace(get_indexers=lambda: [], async_get_indexers=lambda: []),
    )
    monkeypatch.setattr(
        "app.chain.subscribe.query.SitesHelper",
        lambda: SimpleNamespace(get_indexers=lambda: []),
    )
    if album is not None:
        monkeypatch.setattr(
            MediaChain,
            "get_music_album",
            lambda self, **kwargs: album,
        )
    download_chain = DownloadChain()
    accepted: list[Context] = []

    def accept_download(context: Context, **_kwargs: Any) -> str:
        """
        模拟下载器受理成功并记录候选。
        """
        accepted.append(context)
        return f"accepted-{len(accepted)}"

    monkeypatch.setattr(download_chain, "download_single", accept_download)
    monkeypatch.setattr("app.chain._music.DownloadChain", lambda: download_chain)
    search_chain = SearchChain()
    search_chain.site_repository = chain.site_repository
    finish = Mock()
    monkeypatch.setattr(chain, "_SubscribeChain__finish_subscribe", finish)
    return chain, repository, download_chain, search_chain, finish


def test_music_subscription_site_scope_includes_active_musicdock(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    MusicDock 虽没有官方索引资源分类，仍应进入音乐订阅的可选站点范围。
    """
    monkeypatch.setattr(
        "app.chain.subscribe.query.SitesHelper",
        lambda: SimpleNamespace(get_indexers=lambda: []),
    )
    monkeypatch.setattr(
        "app.chain.subscribe.query.get_configured_system_config",
        lambda: SimpleNamespace(get=lambda key: []),
    )
    chain = SubscribeChain()
    chain.site_repository = SimpleNamespace(list_active=lambda: [_musicdock_snapshot()])

    assert chain.get_sub_sites(_subscription(sites=[])) == [42]
    assert chain.get_sub_sites(_subscription(sites=[99])) == []


def test_album_track_key_uses_stable_disc_track_convention() -> None:
    """
    有曲序曲目沿用整包音轨键格式；缺曲序时仍按录音身份或来源位置稳定生成。
    """
    numbered = _target("曲目二", track_number=2, disc_number=2)
    identified = _target("曲目三", track_number=None, media_id="recording-3")
    positional = _target("曲目四", track_number=None, media_id=None, isrc=None)

    assert music_album_track_key(numbered, 9) == "[2,2]"
    assert music_album_track_key(identified, 9) == "recording:recording-3"
    assert music_album_track_key(positional, 4) == "position:4"


def test_musicdock_single_subscription_auto_downloads_and_finishes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    单曲订阅从 MusicDock 严格匹配预检候选自动提交，下载受理后进入完成流程。
    """
    target = _target("夜曲")
    subscribe = _subscription()
    client = _FakeMusicDockClient([_track("kuwo:night", "夜曲")])
    chain, repository, _download_chain, search_chain, finish = _prepare_chain(
        monkeypatch, subscribe, target, client,
    )

    chain._search_subscription(repository.snapshot, search_chain)

    assert client.search_calls
    assert client.check_calls
    assert finish.call_count == 1
    assert repository.snapshot.note == [1]


@pytest.mark.parametrize(
    ("client", "should_finish"),
    [
        (_FakeMusicDockClient([_track("kuwo:cover", "夜曲", artists=["翻唱歌手"])]), False),
        (_FakeMusicDockClient([_track("kuwo:cover-version", "夜曲 (Cover)")]), False),
        (_FakeMusicDockClient([_track("kuwo:night", "夜曲")], unavailable={"kuwo:night"}), False),
    ],
)
def test_musicdock_single_subscription_skips_wrong_artist_and_unavailable(
    monkeypatch: pytest.MonkeyPatch,
    client: _FakeMusicDockClient,
    should_finish: bool,
) -> None:
    """
    错歌手翻唱或预检不可下载的 MusicDock 候选不得提交，也不能完成单曲订阅。
    """
    target = _target("夜曲")
    subscribe = _subscription()
    chain, _repository, _download_chain, search_chain, finish = _prepare_chain(
        monkeypatch, subscribe, target, client,
    )

    chain._search_subscription(subscribe, search_chain)

    assert (finish.call_count > 0) is should_finish


def test_musicdock_single_subscription_tries_next_candidate_after_download_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    第一候选下载失败后继续下一候选，只有被受理的候选才计入完成。
    """
    target = _target("夜曲")
    subscribe = _subscription()
    client = _FakeMusicDockClient(
        [
            _track("netease:flac", "夜曲"),
            _track("netease:mp3", "夜曲", duration=228),
        ],
        qualities={"netease:flac": "flac", "netease:mp3": "320k"},
    )
    chain, repository, download_chain, search_chain, finish = _prepare_chain(
        monkeypatch, subscribe, target, client,
    )
    attempts: list[str] = []

    def download_single(context: Context, **_kwargs: Any) -> str | None:
        """
        首个候选返回失败，第二候选被下载器受理。
        """
        attempts.append(context.torrent_info.enclosure or "")
        return None if len(attempts) == 1 else "accepted-second"

    monkeypatch.setattr(download_chain, "download_single", download_single)

    chain._search_subscription(subscribe, search_chain)

    assert len(attempts) == 2
    assert "expected=flac" in attempts[0]
    assert "expected=320k" in attempts[1]
    assert finish.call_count == 1
    assert repository.snapshot.note == [1]


def test_musicdock_single_subscription_does_not_finish_when_all_candidates_fail(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    全部候选都未被下载器受理时，单曲订阅不得计入完成。
    """
    target = _target("夜曲")
    subscribe = _subscription()
    client = _FakeMusicDockClient(
        [
            _track("netease:flac", "夜曲"),
            _track("netease:mp3", "夜曲", duration=228),
        ],
        qualities={"netease:flac": "flac", "netease:mp3": "320k"},
    )
    chain, repository, download_chain, search_chain, finish = _prepare_chain(
        monkeypatch, subscribe, target, client,
    )
    attempts: list[str] = []

    def download_single(context: Context, **_kwargs: Any) -> None:
        """
        所有候选都模拟下载器拒绝。
        """
        attempts.append(context.torrent_info.enclosure or "")
        return None

    monkeypatch.setattr(download_chain, "download_single", download_single)

    chain._search_subscription(subscribe, search_chain)

    assert len(attempts) == 2
    assert finish.call_count == 0
    assert repository.snapshot.note is None


def test_musicdock_album_subscription_fills_missing_tracks_across_rounds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    专辑先补一首仍未完成，第二轮补另一首后完成，第三轮不再提交下载。
    """
    target = _album_target()
    subscribe = _subscription(
        name="测试专辑",
        media_id="group-1",
        music_type="album",
        total_tracks=2,
        downloaded_tracks=[],
    )
    client = _FakeMusicDockClient(
        [
            _track("netease:track1", "曲目一", album="测试专辑"),
            _track("netease:track2", "曲目二", album="测试专辑"),
        ],
        unavailable={"netease:track2"},
    )
    chain, repository, download_chain, search_chain, finish = _prepare_chain(
        monkeypatch, subscribe, target, client, album=_album_detail(),
    )
    accepted: list[Context] = []

    def accept_download(context: Context, **_kwargs: Any) -> str:
        """
        记录受理并返回唯一任务 hash。
        """
        accepted.append(context)
        return f"accepted-{len(accepted)}"

    monkeypatch.setattr(download_chain, "download_single", accept_download)

    chain._search_subscription(repository.snapshot, search_chain)

    assert repository.snapshot.downloaded_tracks == ["[1,1]"]
    assert finish.call_count == 0
    assert len(accepted) == 1

    client.unavailable.clear()
    chain._search_subscription(repository.snapshot, search_chain)

    assert repository.snapshot.downloaded_tracks == ["[1,1]", "[1,2]"]
    assert finish.call_count == 1
    assert len(accepted) == 2
    calls_before_third = len(client.search_calls)

    chain._search_subscription(repository.snapshot, search_chain)

    assert len(client.search_calls) == calls_before_third
    assert len(accepted) == 2


def test_musicdock_album_subscription_stays_incomplete_when_track_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    一首曲目持续不可下载时，已有曲目键保留但订阅始终不完成。
    """
    target = _album_target()
    subscribe = _subscription(
        name="测试专辑",
        media_id="group-1",
        music_type="album",
        total_tracks=2,
        downloaded_tracks=[],
    )
    client = _FakeMusicDockClient(
        [
            _track("netease:track1", "曲目一", album="测试专辑"),
            _track("netease:track2", "曲目二", album="测试专辑"),
        ],
        unavailable={"netease:track2"},
    )
    chain, repository, _download_chain, search_chain, finish = _prepare_chain(
        monkeypatch, subscribe, target, client, album=_album_detail(),
    )

    chain._search_subscription(repository.snapshot, search_chain)
    chain._search_subscription(repository.snapshot, search_chain)

    assert repository.snapshot.downloaded_tracks == ["[1,1]"]
    assert finish.call_count == 0
