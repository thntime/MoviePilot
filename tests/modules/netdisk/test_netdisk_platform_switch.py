"""
验证网盘平台列表接口只返回系统设置里启用的平台。
"""

import asyncio
from typing import Any, Dict, List

import pytest

from app.adapters.external.netdisk.pan115 import Pan115Adapter
from app.adapters.external.netdisk.quark import QuarkAdapter
from app.api.endpoints import netdisk as netdisk_api
from app.application.netdisk import registry
from app.domain.netdisk import NetdiskPlatform


def _list_platform_keys(monkeypatch: pytest.MonkeyPatch,
                        enabled: List[NetdiskPlatform]) -> List[str]:
    """
    在指定启用集合下调用平台列表接口，返回平台标识列表。

    :param monkeypatch: pytest 补丁器
    :param enabled: 启用平台集合
    :return: 接口返回的平台标识
    """
    adapters: Dict[Any, Any] = {
        NetdiskPlatform.QUARK: QuarkAdapter(),
        NetdiskPlatform.PAN115: Pan115Adapter(),
    }
    monkeypatch.setattr(registry, "_adapters", adapters)
    monkeypatch.setattr(netdisk_api, "enabled_platforms", lambda: frozenset(enabled))
    response: Any = asyncio.run(netdisk_api.list_platforms(None))
    return [item.platform for item in response.data.platforms]


def test_platform_list_only_returns_enabled_platforms(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    只启用夸克时，平台列表里只剩夸克，其余平台不再给新建入口。
    """
    assert _list_platform_keys(monkeypatch, [NetdiskPlatform.QUARK]) == [
        NetdiskPlatform.QUARK.value
    ]


def test_platform_list_keeps_all_when_all_enabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    全部启用时保持原样，不会误伤默认行为。
    """
    keys = _list_platform_keys(
        monkeypatch, [NetdiskPlatform.QUARK, NetdiskPlatform.PAN115]
    )
    assert set(keys) == {NetdiskPlatform.QUARK.value, NetdiskPlatform.PAN115.value}
