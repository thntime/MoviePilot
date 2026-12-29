"""
验证音乐订阅辅助函数对非法曲目总数和执行超时的处理。
"""

import pytest

from app.chain._music import MusicSubscribeMixin, _normalize_music_total_tracks


def test_normalize_music_total_tracks_handles_invalid_values() -> None:
    """非法曲目总数返回 None，正整数原样返回。"""
    assert _normalize_music_total_tracks("bad") is None
    assert _normalize_music_total_tracks("3") == 3
    assert _normalize_music_total_tracks(0) is None


def test_ensure_music_execution_active_raises_on_expired_context() -> None:
    """协作截止时间已过时抛出超时，未取消时先检查取消标志。"""
    context = type(
        "ExpiredContext",
        (),
        {
            "is_cancel_requested": lambda self: False,
            "is_expired": lambda self: True,
        },
    )()
    with pytest.raises(TimeoutError, match="协作截止时间"):
        MusicSubscribeMixin._ensure_music_execution_active(context)


def test_musicdock_subscription_site_ids_handles_missing_repository() -> None:
    """站点仓库缺失或读取失败时返回空列表，不影响原有整包搜索。"""
    owner = type("Owner", (), {"site_repository": None})()
    assert MusicSubscribeMixin._musicdock_subscription_site_ids(owner, [1]) == []

    class BrokenRepository:
        @staticmethod
        def list_active():
            raise RuntimeError("site catalog unavailable")

    owner = type("Owner", (), {"site_repository": BrokenRepository()})()
    assert MusicSubscribeMixin._musicdock_subscription_site_ids(owner, [1]) == []
