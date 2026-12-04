"""
手动添加网盘分享的资源上下文构建回归。
"""

from unittest.mock import Mock

import pytest

from app.application.netdisk import custom
from app.application.netdisk.resolve import ResolvedShare
from app.domain.netdisk import (
    NetdiskError,
    NetdiskErrorCode,
    ShareDetail,
    ShareFile,
    parse_share_link,
)

SHARE_URL = "https://pan.quark.cn/s/8de221138d08"


def _resolved(title: str = "无耻之徒 全11季", size: int = 0) -> ResolvedShare:
    """
    构造一条带三集正片的夸克分享解析结果。
    """
    files = tuple(
        ShareFile(
            file_id=str(index),
            name=f"S01E{index:02d}.mkv",
            size=1024,
            duration=2400,
            path=f"无耻之徒/S01E{index:02d}.mkv",
        )
        for index in range(1, 4)
    )
    detail = ShareDetail(
        title=title,
        size=size,
        files=(ShareFile(file_id="root", name="无耻之徒", is_dir=True),),
        stoken="stoken-1",
    )
    return ResolvedShare(ref=parse_share_link(SHARE_URL), detail=detail, files=files)


@pytest.fixture
def resolved(monkeypatch) -> ResolvedShare:
    """
    固定平台开关与分享展开结果，避免测试触网或依赖运行时配置。
    """
    share = _resolved()
    monkeypatch.setattr(custom.candidates, "platform_supported", lambda _platform: True)
    monkeypatch.setattr(custom.candidates, "platform_enabled", lambda _platform: True)
    monkeypatch.setattr(custom.NetdiskResolveService, "walk", Mock(return_value=share))
    return share


def test_build_custom_context_marks_custom_netdisk_resource(resolved):
    """
    手动添加的资源应带自定义站点名与标签，并补齐大小与季集标记。
    """
    context = custom.build_custom_context(f" {SHARE_URL} ", None)

    torrent = context.torrent_info
    assert torrent is not None
    assert torrent.site_name == custom.CUSTOM_SITE_NAME
    assert torrent.labels == [custom.CUSTOM_LABEL]
    assert torrent.download_type == "netdisk"
    assert torrent.netdisk_platform == "quark"
    assert torrent.enclosure == SHARE_URL
    assert torrent.size == 3072
    assert "S01E01-E03" in (torrent.title or "")
    assert context.media_info is None
    assert context.meta_info is not None
    assert context.match_source == "custom"


def test_build_custom_context_rejects_non_share_url():
    """
    非网盘分享链接直接拒绝，不做任何取链请求。
    """
    with pytest.raises(NetdiskError) as raised:
        custom.build_custom_context("https://example.com/abc", None)

    assert raised.value.code is NetdiskErrorCode.SHARE_INVALID


def test_build_custom_context_rejects_disabled_platform(monkeypatch):
    """
    平台未启用时给出可直接展示的原因，不进入取链。
    """
    monkeypatch.setattr(custom.candidates, "platform_supported", lambda _platform: True)
    monkeypatch.setattr(custom.candidates, "platform_enabled", lambda _platform: False)
    walk = Mock()
    monkeypatch.setattr(custom.NetdiskResolveService, "walk", walk)

    with pytest.raises(NetdiskError) as raised:
        custom.build_custom_context(SHARE_URL, None)

    assert raised.value.code is NetdiskErrorCode.UNSUPPORTED
    assert "未启用" in raised.value.message
    walk.assert_not_called()


def test_build_custom_context_rejects_empty_share(monkeypatch):
    """
    分享里没有文件时按失效处理，避免添加一条空资源。
    """
    monkeypatch.setattr(custom.candidates, "platform_supported", lambda _platform: True)
    monkeypatch.setattr(custom.candidates, "platform_enabled", lambda _platform: True)
    empty = ResolvedShare(
        ref=parse_share_link(SHARE_URL),
        detail=ShareDetail(title="无耻之徒", files=()),
        files=(),
    )
    monkeypatch.setattr(custom.NetdiskResolveService, "walk", Mock(return_value=empty))

    with pytest.raises(NetdiskError) as raised:
        custom.build_custom_context(SHARE_URL, None)

    assert raised.value.code is NetdiskErrorCode.SHARE_INVALID


def test_share_title_falls_back_to_root_name_then_share_code():
    """
    分享没有标题时用唯一根目录名，再退化为平台与分享码。
    """
    root = (ShareFile(file_id="root", name="无耻之徒 全11季", is_dir=True),)

    assert custom._share_title("", root, "quark", "8de221138d08") == "无耻之徒 全11季"
    assert custom._share_title("", (), "quark", "8de221138d08") == "quark 分享 8de221138d08"
