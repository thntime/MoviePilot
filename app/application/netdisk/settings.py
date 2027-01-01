"""
网盘下载与取链参数的系统设置实现。

参数来自 `SystemConfigKey` 注册的系统设置，未配置时使用默认值。
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Optional

from app.application.configuration import get_configured_system_config
from app.application.netdisk.contract import NetdiskTuning
from app.domain.netdisk import NetdiskPlatform, normalize_platform
from app.schemas.types import SystemConfigKey

# 参数边界：线程数允许到 512，其余参数按服务端资源与风控保守收敛。
_THREADS_MIN = 1
_THREADS_MAX = 512
_MAX_TASKS_MIN = 1
_MAX_TASKS_MAX = 64
_RETRIES_MIN = 1
_RETRIES_MAX = 10
_BUFFER_MIN = 16 * 1024
_BUFFER_MAX = 1024 * 1024
_TIME_OF_DAY_PATTERN = re.compile(r"^(\d{1,2}):(\d{2})$")


def _clamp(value: Any, default: int, minimum: int, maximum: int) -> int:
    """
    把配置值夹紧到合法区间。

    :param value: 原始配置值
    :param default: 缺省值
    :param minimum: 下界
    :param maximum: 上界
    :return: 合法整数
    """
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return max(minimum, min(maximum, number))


def _flag(value: Any, default: bool) -> bool:
    """
    把配置值转换为布尔。

    :param value: 原始配置值
    :param default: 缺省值
    :return: 布尔值
    """
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "on"}:
        return True
    if text in {"0", "false", "no", "off"}:
        return False
    return default


def schedule_rate_limit_enabled(config: Mapping[str, Any]) -> bool:
    """
    判断网盘下载器配置是否采用按时段限速。

    字段缺失时默认采用，保持旧配置行为；同时兼容表单遗留的字符串布尔值。

    :param config: 网盘下载器 config
    :return: 是否采用时段表
    """
    return _flag(config.get("schedule_enabled"), True)


@dataclass(frozen=True, slots=True)
class NetdiskRateLimitState:
    """
    网盘全局限速的基础值与当前生效值。

    :param rate_limit_kb: 下载器配置中的常驻限速，单位 KB/s
    :param effective_limit_kb: 计入时段覆盖后的当前限速，单位 KB/s
    :param scheduled: 当前是否命中时段限速
    :param schedule_enabled: 是否采用按时段限速；旧配置缺省为 true
    """

    rate_limit_kb: int
    effective_limit_kb: int
    scheduled: bool
    schedule_enabled: bool = True


@dataclass(frozen=True, slots=True)
class NetdiskRateLimitUpdateResult:
    """
    一次网盘限速保存的结果及待发布配置值。

    :param state: 保存后的限速快照
    :param changed: 持久化值是否发生变化
    :param event_value: 已提交的完整下载器配置，仅供宿主发布变更事件
    """

    state: NetdiskRateLimitState
    changed: bool
    event_value: Any


class NetdiskRateLimitNotFoundError(LookupError):
    """未找到可修改的网盘下载器配置。"""


def _non_negative_int(value: Any) -> int:
    """
    把配置值宽松转换为非负整数。

    :param value: 原始配置值
    :return: 非负整数；非法或负值按 0 处理
    """
    try:
        return max(0, int(value or 0))
    except (TypeError, ValueError):
        return 0


def _parse_clock(value: Any) -> Optional[int]:
    """
    把 "HH:MM" 解析为当天分钟数。

    :param value: 时间文本
    :return: 当天分钟数；格式非法返回空
    """
    match = _TIME_OF_DAY_PATTERN.match(str(value or "").strip())
    if not match:
        return None
    hour, minute = int(match.group(1)), int(match.group(2))
    if hour > 23 or minute > 59:
        return None
    return hour * 60 + minute


def schedule_limit_bytes(schedule: Any, now: Optional[datetime] = None) -> Optional[int]:
    """
    按时段表解析当前生效的限速。

    时段项形如 ``{"start": "22:00", "end": "02:00", "limit": 5}``，``limit`` 单位为
    MB/s；``start`` 晚于 ``end`` 视为跨零点。不在任何时段内时返回空，由调用方
    回落到常驻限速。

    :param schedule: 时段列表
    :param now: 参考时间，默认取本机当前时间
    :return: 命中时段的限速字节/秒；未命中返回空
    """
    if not isinstance(schedule, (list, tuple)):
        return None
    current = now or datetime.now()
    minutes = current.hour * 60 + current.minute
    for entry in schedule:
        if not isinstance(entry, Mapping):
            continue
        start = _parse_clock(entry.get("start"))
        end = _parse_clock(entry.get("end"))
        try:
            limit = float(entry.get("limit") or 0)
        except (TypeError, ValueError):
            continue
        if start is None or end is None or limit <= 0:
            continue
        hit = start <= minutes < end if start <= end else (minutes >= start or minutes < end)
        if hit:
            return int(limit * 1024 * 1024)
    return None


def _find_netdisk_config_index(items: list[Any]) -> Optional[int]:
    """
    返回限速器实际读取的首份网盘下载器配置下标。

    :param items: 下载器配置列表
    :return: 首个带有效 config 的网盘下载器下标；未配置时为空
    """
    for index, item in enumerate(items):
        if isinstance(item, Mapping) and item.get("type") == "netdisk":
            if isinstance(item.get("config"), Mapping):
                return index
    return None


def _rate_limit_state_from_items(
    items: Any,
    now: Optional[datetime] = None,
) -> Optional[NetdiskRateLimitState]:
    """
    从下载器配置列表计算基础限速、生效限速与时段覆盖状态。

    :param items: 下载器配置列表
    :param now: 参考时间，默认取本机当前时间
    :return: 限速快照；没有网盘配置时为空
    """
    if not isinstance(items, (list, tuple)):
        return None
    index = _find_netdisk_config_index(list(items))
    if index is None:
        return None
    raw = dict(items[index].get("config") or {})
    base_kb = _non_negative_int(raw.get("rate_limit"))
    schedule_enabled = schedule_rate_limit_enabled(raw)
    scheduled_bytes = schedule_limit_bytes(raw.get("speed_schedule"), now) if schedule_enabled else None
    if scheduled_bytes is not None:
        return NetdiskRateLimitState(
            rate_limit_kb=base_kb,
            effective_limit_kb=scheduled_bytes // 1024,
            scheduled=True,
            schedule_enabled=True,
        )
    if "rate_limit" in raw:
        effective_bytes = base_kb * 1024
    else:
        effective_bytes = _non_negative_int(SystemNetdiskSettings().load().rate_limit)
    return NetdiskRateLimitState(
        rate_limit_kb=base_kb,
        effective_limit_kb=effective_bytes // 1024,
        scheduled=False,
        schedule_enabled=schedule_enabled,
    )


class NetdiskRateLimitService:
    """
    读写网盘全局限速与时段开关的窄应用服务，只修改首个网盘下载器的对应字段。
    """

    def __init__(self, config: Any = None) -> None:
        """
        保存系统配置服务。

        :param config: 可注入的系统配置服务；缺省使用已登记实例
        """
        self._config = config

    def _config_service(self) -> Any:
        """返回本次读写使用的系统配置服务。"""
        return self._config or get_configured_system_config()

    def snapshot(self, now: Optional[datetime] = None) -> NetdiskRateLimitState:
        """
        读取网盘全局限速的当前快照。

        :param now: 参考时间，默认取本机当前时间
        :return: 基础值、生效值与时段命中状态
        :raises NetdiskRateLimitNotFoundError: 没有可用的网盘下载器配置
        """
        items = self._config_service().get(SystemConfigKey.Downloaders) or []
        state = _rate_limit_state_from_items(items, now)
        if state is None:
            raise NetdiskRateLimitNotFoundError("未配置网盘下载器")
        return state

    async def update(
        self,
        rate_limit_kb: Optional[int] = None,
        now: Optional[datetime] = None,
        *,
        schedule_enabled: Optional[bool] = None,
    ) -> NetdiskRateLimitUpdateResult:
        """
        原子更新首份网盘下载器的常驻限速和/或时段开关，并返回保存后的状态。

        :param rate_limit_kb: 新的常驻限速，单位 KB/s；0 表示不限速；空表示不改
        :param now: 参考时间，默认取本机当前时间
        :param schedule_enabled: 是否采用时段表；空表示不改
        :return: 更新结果与待发布的完整下载器配置
        :raises ValueError: 一个待更新字段都没传，或字段类型、范围非法
        :raises NetdiskRateLimitNotFoundError: 没有可用的网盘下载器配置
        """
        if rate_limit_kb is None and schedule_enabled is None:
            raise ValueError("rate_limit_kb 与 schedule_enabled 至少提供一个")
        if rate_limit_kb is not None and (
            isinstance(rate_limit_kb, bool) or not isinstance(rate_limit_kb, int) or rate_limit_kb < 0
        ):
            raise ValueError("rate_limit_kb 必须是非负整数")
        if schedule_enabled is not None and not isinstance(schedule_enabled, bool):
            raise ValueError("schedule_enabled 必须是布尔值")
        config_service = self._config_service()

        def mutate(current: Any) -> tuple[bool, list[Any]]:
            """在配置写锁内仅替换网盘下载器的指定限速字段。"""
            items = list(current or [])
            index = _find_netdisk_config_index(items)
            if index is None:
                raise NetdiskRateLimitNotFoundError("未配置网盘下载器")
            item = dict(items[index])
            raw = dict(item.get("config") or {})
            changed = False
            if rate_limit_kb is not None and (
                "rate_limit" not in raw or raw.get("rate_limit") != rate_limit_kb
            ):
                raw["rate_limit"] = rate_limit_kb
                changed = True
            if schedule_enabled is not None and schedule_rate_limit_enabled(raw) != schedule_enabled:
                raw["schedule_enabled"] = schedule_enabled
                changed = True
            if not changed:
                return False, items
            item["config"] = raw
            items[index] = item
            return True, items

        changed, event_value = await config_service.async_update_atomically_with_normalized_value(
            SystemConfigKey.Downloaders,
            mutate,
        )
        state = _rate_limit_state_from_items(event_value, now)
        if state is None:
            raise NetdiskRateLimitNotFoundError("未配置网盘下载器")
        return NetdiskRateLimitUpdateResult(
            state=state,
            changed=bool(changed),
            event_value=event_value,
        )


def enabled_platforms() -> frozenset[NetdiskPlatform]:
    """
    读取当前启用的网盘平台集合。

    配置键缺失时默认仅启用夸克；配置为空列表时返回空集合，表示全部禁用。

    :return: 启用平台集合
    """
    raw = get_configured_system_config().get(SystemConfigKey.NetdiskEnabledPlatforms)
    if raw is None:
        return frozenset({NetdiskPlatform.QUARK})
    if isinstance(raw, str):
        items: list[Any] = [raw]
    elif isinstance(raw, (list, tuple, set, frozenset)):
        items = list(raw)
    else:
        return frozenset(NetdiskPlatform)
    enabled: set[NetdiskPlatform] = set()
    for item in items:
        platform = normalize_platform(item)
        if platform is not None:
            enabled.add(platform)
    return frozenset(enabled)


class SystemNetdiskSettings:
    """
    从系统设置读取网盘参数快照。
    """

    def load(self) -> NetdiskTuning:
        """
        读取并校验参数。

        :return: 不可变参数快照
        """
        config = get_configured_system_config()

        def value(key: SystemConfigKey) -> Optional[Any]:
            """
            读取单个配置项。
            """
            return config.get(key)

        return NetdiskTuning(
            threads=_clamp(value(SystemConfigKey.NetdiskDownloadThreads), 32, _THREADS_MIN, _THREADS_MAX),
            max_tasks=_clamp(
                value(SystemConfigKey.NetdiskMaxConcurrentFiles),
                3,
                _MAX_TASKS_MIN,
                _MAX_TASKS_MAX,
            ),
            rate_limit=max(0, _clamp(value(SystemConfigKey.NetdiskDownloadSpeedLimit), 0, 0, 1 << 40)),
            retries=_clamp(value(SystemConfigKey.NetdiskDownloadRetries), 3, _RETRIES_MIN, _RETRIES_MAX),
            buffer_size=_clamp(
                value(SystemConfigKey.NetdiskDownloadBufferSize),
                64 * 1024,
                _BUFFER_MIN,
                _BUFFER_MAX,
            ),
            preempt_enabled=_flag(value(SystemConfigKey.NetdiskSlowPreemptEnabled), True),
            preempt_bps=_clamp(value(SystemConfigKey.NetdiskSlowPreemptMinBps), 12 * 1024, 1024, 1 << 30),
            preempt_age_seconds=_clamp(value(SystemConfigKey.NetdiskSlowPreemptMinAge), 15, 1, 300),
            multi_source=_flag(value(SystemConfigKey.NetdiskMultiSourceEnabled), False),
            auto_transfer=_flag(value(SystemConfigKey.NetdiskAutoTransferEnabled), True),
            # 转存优先是下载器实例级配置，系统设置只提供默认值。
            transfer_first=False,
            refresh_seconds=_clamp(value(SystemConfigKey.NetdiskLinkRefreshSeconds), 30, 5, 3600),
            probe_concurrency=_clamp(value(SystemConfigKey.NetdiskProbeConcurrency), 16, 1, 64),
            probe_budget_seconds=_clamp(value(SystemConfigKey.NetdiskProbeBudgetSeconds), 30, 5, 300),
            probe_limit=_clamp(value(SystemConfigKey.NetdiskProbeLimit), 200, 1, 2000),
        )
