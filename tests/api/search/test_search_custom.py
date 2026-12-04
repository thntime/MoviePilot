"""
添加自定义资源接口的入参校验与错误映射。
"""

from unittest.mock import patch

import pytest
from fastapi import HTTPException

from app.api.endpoints.search import create_custom_resource
from app.domain.context import Context, TorrentInfo
from app.domain.netdisk import NetdiskError, NetdiskErrorCode

SHARE_URL = "https://pan.quark.cn/s/8de221138d08"


def _context() -> Context:
    """
    构造一条手动添加的网盘资源上下文。
    """
    return Context(
        torrent_info=TorrentInfo(
            title="无耻之徒 S01E01-E03",
            enclosure=SHARE_URL,
            download_type="netdisk",
            netdisk_platform="quark",
            site_name="自定义资源",
        )
    )


@pytest.mark.asyncio
async def test_create_custom_resource_returns_context():
    """
    合法链接返回与搜索结果同构的上下文，并原样带回分享链接。
    """
    with patch("app.api.endpoints.search.build_custom_context", return_value=_context()):
        result = await create_custom_resource(url=f" {SHARE_URL} ", password=None)

    assert result.success is True
    assert result.data["torrent_info"]["enclosure"] == SHARE_URL
    assert result.data["torrent_info"]["site_name"] == "自定义资源"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("code", "message"),
    [
        (NetdiskErrorCode.SHARE_INVALID, "不是有效的网盘分享链接"),
        (NetdiskErrorCode.UNSUPPORTED, "quark 平台未启用"),
    ],
)
async def test_create_custom_resource_maps_netdisk_error_to_400(code, message):
    """
    链接无效或平台不可用时返回 400 与可直接展示的原因。
    """
    error = NetdiskError(code, message)
    with patch("app.api.endpoints.search.build_custom_context", side_effect=error):
        with pytest.raises(HTTPException) as raised:
            await create_custom_resource(url="https://example.com/x", password=None)

    assert raised.value.status_code == 400
    assert raised.value.detail == message


@pytest.mark.asyncio
async def test_create_custom_resource_rejects_blank_url():
    """
    空链接不进入解析流程，直接提示填写链接。
    """
    with pytest.raises(HTTPException) as raised:
        await create_custom_resource(url="   ", password=None)

    assert raised.value.status_code == 400
    assert "分享链接" in str(raised.value.detail)
