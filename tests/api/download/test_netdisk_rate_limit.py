"""
验证网盘全局限速的窄接口、配置保留、时段覆盖与管理员权限。
"""

from __future__ import annotations

import copy
import json
from datetime import datetime
from types import SimpleNamespace
from typing import Any, Optional

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.context import get_host_runtime
from app.api.dependencies.auth import get_current_active_user_async
from app.api.endpoints import download as download_endpoint
from app.application.netdisk.settings import (
    NetdiskRateLimitNotFoundError,
    NetdiskRateLimitService,
    NetdiskRateLimitState,
    NetdiskRateLimitUpdateResult,
    SystemNetdiskSettings,
)
from app.schemas.download import NetdiskRateLimitUpdateRequest


def _downloaders() -> list[dict[str, Any]]:
    """返回包含敏感字段与第二个下载器的原始配置。"""
    return [
        {
            "name": "网盘下载器",
            "type": "netdisk",
            "default": True,
            "enabled": True,
            "config": {
                "rate_limit": 10240,
                "speed_schedule": [{"start": "20:00", "end": "22:00", "limit": 5}],
                "threads": 8,
                "max_tasks": 3,
                "cookie": "secret-cookie",
                "nested": {"keep": [1, 2, 3]},
            },
            "path_mapping": [["/downloads", "/media"]],
        },
        {
            "name": "qBittorrent",
            "type": "qbittorrent",
            "enabled": True,
            "config": {"password": "secret-password", "rate_limit": 10240},
        },
    ]


class _FakeSystemConfig:
    """模拟带原子读改写与配置读取的系统配置服务。"""

    def __init__(self, items: list[dict[str, Any]]) -> None:
        """保存当前内存配置。"""
        self.items = copy.deepcopy(items)
        self.writes = 0

    def get(self, key: Any = None) -> Any:
        """返回隔离的配置副本。"""
        del key
        return copy.deepcopy(self.items)

    async def async_update_atomically_with_normalized_value(self, key: Any, mutation: Any) -> tuple[Any, Any]:
        """在副本上执行原子变更并返回业务结果与规范化值。"""
        del key
        changed, updated = mutation(copy.deepcopy(self.items))
        if changed:
            self.items = copy.deepcopy(updated)
            self.writes += 1
        return changed, copy.deepcopy(self.items)


def test_rate_limit_snapshot_reports_base_effective_and_schedule() -> None:
    """命中时段时返回时段生效值，时段外回落到常驻基础值。"""
    service = NetdiskRateLimitService(_FakeSystemConfig(_downloaders()))

    inside = service.snapshot(datetime(2026, 12, 25, 21, 0))
    assert inside == NetdiskRateLimitState(
        rate_limit_kb=10240,
        effective_limit_kb=5120,
        scheduled=True,
        schedule_enabled=True,
    )
    outside = service.snapshot(datetime(2026, 12, 25, 12, 0))
    assert outside == NetdiskRateLimitState(
        rate_limit_kb=10240,
        effective_limit_kb=10240,
        scheduled=False,
        schedule_enabled=True,
    )


def test_rate_limit_snapshot_ignores_schedule_when_switch_is_off() -> None:
    """关闭开关时即使命中时段也回落常驻值，时段表原样保留。"""
    items = _downloaders()
    items[0]["config"]["schedule_enabled"] = False
    service = NetdiskRateLimitService(_FakeSystemConfig(items))

    inside = service.snapshot(datetime(2026, 12, 25, 21, 0))

    assert inside == NetdiskRateLimitState(
        rate_limit_kb=10240,
        effective_limit_kb=10240,
        scheduled=False,
        schedule_enabled=False,
    )
    assert items[0]["config"]["speed_schedule"] == [{"start": "20:00", "end": "22:00", "limit": 5}]


def test_rate_limit_snapshot_switch_off_without_rate_limit_uses_system_setting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """关闭时段开关且没有下载器常驻值时，回落系统网盘限速。"""
    items = _downloaders()
    items[0]["config"].pop("rate_limit")
    items[0]["config"]["schedule_enabled"] = False
    monkeypatch.setattr(
        SystemNetdiskSettings,
        "load",
        lambda self: SimpleNamespace(rate_limit=3 * 1024 * 1024),
    )

    state = NetdiskRateLimitService(_FakeSystemConfig(items)).snapshot(datetime(2026, 12, 25, 21, 0))

    assert state == NetdiskRateLimitState(
        rate_limit_kb=0,
        effective_limit_kb=3072,
        scheduled=False,
        schedule_enabled=False,
    )


@pytest.mark.anyio
async def test_rate_limit_update_only_changes_netdisk_rate_limit() -> None:
    """保存仅替换首个网盘下载器的 rate_limit，其余配置逐字段保留。"""
    original = _downloaders()
    config = _FakeSystemConfig(original)
    service = NetdiskRateLimitService(config)

    result = await service.update(0, datetime(2026, 12, 25, 12, 0))

    assert result.changed is True
    assert result.state == NetdiskRateLimitState(
        rate_limit_kb=0,
        effective_limit_kb=0,
        scheduled=False,
        schedule_enabled=True,
    )
    expected = copy.deepcopy(original)
    expected[0]["config"]["rate_limit"] = 0
    assert config.items == expected
    assert json.dumps(config.items, ensure_ascii=False, sort_keys=True) == json.dumps(
        expected, ensure_ascii=False, sort_keys=True
    )
    assert config.items[0]["config"]["cookie"] == "secret-cookie"
    assert config.items[1] == original[1]

    again = await service.update(0, datetime(2026, 12, 25, 12, 0))
    assert again.changed is False
    assert config.writes == 1


@pytest.mark.anyio
async def test_rate_limit_update_can_toggle_schedule_only() -> None:
    """只切换时段开关时保留限速与时段表，真实变化才写入。"""
    default_config = _FakeSystemConfig(_downloaders())
    default_service = NetdiskRateLimitService(default_config)
    noop = await default_service.update(schedule_enabled=True)
    assert noop.changed is False
    assert default_config.writes == 0

    original = _downloaders()
    config = _FakeSystemConfig(original)
    service = NetdiskRateLimitService(config)

    result = await service.update(schedule_enabled=False, now=datetime(2026, 12, 25, 21, 0))

    assert result.changed is True
    assert result.state == NetdiskRateLimitState(
        rate_limit_kb=10240,
        effective_limit_kb=10240,
        scheduled=False,
        schedule_enabled=False,
    )
    expected = copy.deepcopy(original)
    expected[0]["config"]["schedule_enabled"] = False
    assert config.items == expected
    assert config.items[0]["config"]["speed_schedule"] == original[0]["config"]["speed_schedule"]
    assert config.writes == 1

    again = await service.update(schedule_enabled=False, now=datetime(2026, 12, 25, 21, 0))
    assert again.changed is False
    assert config.writes == 1

    enabled = await service.update(schedule_enabled=True, now=datetime(2026, 12, 25, 21, 0))
    assert enabled.changed is True
    assert enabled.state == NetdiskRateLimitState(
        rate_limit_kb=10240,
        effective_limit_kb=5120,
        scheduled=True,
        schedule_enabled=True,
    )
    assert config.items[0]["config"]["schedule_enabled"] is True
    assert config.items[0]["config"]["speed_schedule"] == original[0]["config"]["speed_schedule"]


@pytest.mark.anyio
async def test_rate_limit_update_rejects_invalid_values_and_missing_netdisk() -> None:
    """非法限速值在写入前被拒绝，没有网盘配置时明确报不存在。"""
    service = NetdiskRateLimitService(_FakeSystemConfig(_downloaders()))
    with pytest.raises(ValueError):
        await service.update(-1)
    with pytest.raises(ValueError):
        await service.update(True)
    with pytest.raises(ValueError):
        await service.update()

    missing = NetdiskRateLimitService(_FakeSystemConfig([_downloaders()[1]]))
    with pytest.raises(NetdiskRateLimitNotFoundError):
        missing.snapshot()
    with pytest.raises(NetdiskRateLimitNotFoundError):
        await missing.update(1024)


class _FakeRateLimitService:
    """为路由测试提供可控的快照和更新结果。"""

    state = NetdiskRateLimitState(
        rate_limit_kb=10240,
        effective_limit_kb=5120,
        scheduled=True,
        schedule_enabled=True,
    )
    update_result = NetdiskRateLimitUpdateResult(
        state=state,
        changed=True,
        event_value=[{"cookie": "never-return-this"}],
    )
    snapshot_error: Exception | None = None
    update_error: Exception | None = None
    updates: list[tuple[Optional[int], Optional[bool]]] = []

    def snapshot(self, now: Any = None) -> NetdiskRateLimitState:
        """返回预设快照或抛出预设错误。"""
        del now
        if self.snapshot_error is not None:
            raise self.snapshot_error
        return self.state

    async def update(
        self,
        rate_limit_kb: Optional[int] = None,
        now: Any = None,
        *,
        schedule_enabled: Optional[bool] = None,
    ) -> NetdiskRateLimitUpdateResult:
        """记录更新入参并返回预设结果或抛出预设错误。"""
        del now
        self.updates.append((rate_limit_kb, schedule_enabled))
        if self.update_error is not None:
            raise self.update_error
        return self.update_result


class _FakeSystem:
    """记录配置发布调用的宿主系统服务。"""

    def __init__(self) -> None:
        """初始化发布记录。"""
        self.published: list[tuple[Any, Any]] = []

    async def publish_config_changed(self, key: Any, value: Any) -> None:
        """记录一次配置发布。"""
        self.published.append((key, value))


def _client_for(user: SimpleNamespace, runtime: Any = None) -> TestClient:
    """构造只挂下载路由并覆盖当前用户的最小应用。"""
    app = FastAPI()
    app.include_router(download_endpoint.router, prefix="/api/v1/download")
    app.dependency_overrides[get_current_active_user_async] = lambda: user
    if runtime is not None:
        app.dependency_overrides[get_host_runtime] = lambda: runtime
    return TestClient(app)


def test_rate_limit_routes_require_superuser(monkeypatch: pytest.MonkeyPatch) -> None:
    """普通用户访问 GET 和 PUT 都是 403，且不会创建服务。"""
    created = []
    monkeypatch.setattr(
        download_endpoint,
        "NetdiskRateLimitService",
        lambda: created.append(True) or _FakeRateLimitService(),
    )
    client = _client_for(SimpleNamespace(is_superuser=False, is_active=True))
    assert client.get("/api/v1/download/netdisk/rate-limit").status_code == 403
    assert client.put(
        "/api/v1/download/netdisk/rate-limit",
        json={"rate_limit_kb": 1024},
    ).status_code == 403
    assert created == []


def test_rate_limit_get_and_put_are_narrow_and_publish_only_when_changed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """管理员可读写窄数据；响应不含敏感配置，保存成功后才发布配置事件。"""
    fake_service = _FakeRateLimitService()
    fake_service.updates = []
    monkeypatch.setattr(download_endpoint, "NetdiskRateLimitService", lambda: fake_service)
    system = _FakeSystem()
    runtime = SimpleNamespace(system=system)
    client = _client_for(SimpleNamespace(is_superuser=True, is_active=True), runtime)

    response = client.get("/api/v1/download/netdisk/rate-limit")
    assert response.status_code == 200
    assert response.json()["success"] is True
    assert response.json()["data"] == {
        "rate_limit_kb": 10240,
        "effective_limit_kb": 5120,
        "scheduled": True,
        "schedule_enabled": True,
    }
    assert "cookie" not in response.text

    response = client.put(
        "/api/v1/download/netdisk/rate-limit",
        json={"rate_limit_kb": 2048},
    )
    assert response.status_code == 200
    assert fake_service.updates == [(2048, None)]
    assert system.published == [
        ("Downloaders", [{"cookie": "never-return-this"}]),
    ]
    assert "cookie" not in response.text
    assert set(response.json()["data"]) == {
        "rate_limit_kb",
        "effective_limit_kb",
        "scheduled",
        "schedule_enabled",
    }

    fake_service.update_result = NetdiskRateLimitUpdateResult(
        state=fake_service.state,
        changed=False,
        event_value=[{"cookie": "never-return-this"}],
    )
    response = client.put(
        "/api/v1/download/netdisk/rate-limit",
        json={"rate_limit_kb": 2048},
    )
    assert response.status_code == 200
    assert len(system.published) == 1


def test_rate_limit_route_accepts_partial_updates_and_requires_a_field(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """接口可只传开关或限速，空请求与非布尔开关被拒绝。"""
    fake_service = _FakeRateLimitService()
    fake_service.state = NetdiskRateLimitState(
        rate_limit_kb=10240,
        effective_limit_kb=10240,
        scheduled=False,
        schedule_enabled=False,
    )
    fake_service.update_result = NetdiskRateLimitUpdateResult(
        state=fake_service.state,
        changed=True,
        event_value=[{"cookie": "never-return-this"}],
    )
    fake_service.updates = []
    monkeypatch.setattr(download_endpoint, "NetdiskRateLimitService", lambda: fake_service)
    system = _FakeSystem()
    runtime = SimpleNamespace(system=system)
    client = _client_for(SimpleNamespace(is_superuser=True, is_active=True), runtime)

    response = client.put(
        "/api/v1/download/netdisk/rate-limit",
        json={"schedule_enabled": False},
    )
    assert response.status_code == 200
    assert fake_service.updates == [(None, False)]
    assert response.json()["data"]["schedule_enabled"] is False
    assert response.json()["data"]["scheduled"] is False
    assert len(system.published) == 1

    response = client.put("/api/v1/download/netdisk/rate-limit", json={})
    assert response.status_code == 422
    assert fake_service.updates == [(None, False)]

    response = client.put(
        "/api/v1/download/netdisk/rate-limit",
        json={"rate_limit_kb": 1024, "schedule_enabled": True},
    )
    assert response.status_code == 200
    assert fake_service.updates == [(None, False), (1024, True)]

    response = client.put(
        "/api/v1/download/netdisk/rate-limit",
        json={"schedule_enabled": "false"},
    )
    assert response.status_code == 422
    assert fake_service.updates == [(None, False), (1024, True)]


def test_rate_limit_invalid_body_and_missing_config(monkeypatch: pytest.MonkeyPatch) -> None:
    """负数与布尔不是合法 KB/s；没有网盘配置返回 404。"""
    fake_service = _FakeRateLimitService()
    fake_service.snapshot_error = NetdiskRateLimitNotFoundError("未配置网盘下载器")
    fake_service.update_error = NetdiskRateLimitNotFoundError("未配置网盘下载器")
    fake_service.updates = []
    monkeypatch.setattr(download_endpoint, "NetdiskRateLimitService", lambda: fake_service)
    runtime = SimpleNamespace(system=_FakeSystem())
    client = _client_for(SimpleNamespace(is_superuser=True, is_active=True), runtime)

    assert client.get("/api/v1/download/netdisk/rate-limit").status_code == 404
    assert client.put(
        "/api/v1/download/netdisk/rate-limit",
        json={"rate_limit_kb": -1},
    ).status_code == 422
    assert client.put(
        "/api/v1/download/netdisk/rate-limit",
        json={"rate_limit_kb": True},
    ).status_code == 422
    assert fake_service.updates == []
    assert client.put(
        "/api/v1/download/netdisk/rate-limit",
        json={"rate_limit_kb": 1024},
    ).status_code == 404

    request = NetdiskRateLimitUpdateRequest(rate_limit_kb=0)
    assert request.rate_limit_kb == 0
    partial = NetdiskRateLimitUpdateRequest(schedule_enabled=False)
    assert partial.rate_limit_kb is None
    assert partial.schedule_enabled is False
