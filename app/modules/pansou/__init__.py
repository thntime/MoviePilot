"""
PanSou 网盘搜索模块，按 PS 站点地址搜索 PanSou 并把链接展开为网盘候选。
"""

from __future__ import annotations

import asyncio
import copy
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

from app.application.netdisk import candidates
from app.application.netdisk.search_index import (
    INVALID_TTL_SECONDS,
    QUALITY_RULE_VERSION,
    QUALITY_TTL_SECONDS,
    UNDECIDABLE_TTL_SECONDS,
    VERIFIED_TTL_SECONDS,
    get_search_index,
)
from app.application.netdisk.verification import NetdiskVerificationHub
from app.application.site.observation import report_site_search_outcome, report_site_search_page
from app.domain.context import TorrentInfo
from app.domain.netdisk import parse_share_link
from app.modules import _ModuleBase
from app.modules.pansou.client import PansouClient, PansouError
from app.runtime.log import logger
from app.schemas.types import ModuleType, OtherModulesType

# 分享有效性检查的并发数与总预算：候选全量校验，不再按条数截断，靠高并发压住耗时。
_ALIVE_WORKERS = 200
_ALIVE_BUDGET_SECONDS = 180
# 有效性结果缓存，避免同一分享在多次搜索中重复检查。
_ALIVE_CACHE_TTL = 1800
_ALIVE_CACHE_LIMIT = 2000
_alive_cache: Dict[str, Tuple[float, bool, Optional[Dict[str, Any]]]] = {}
_alive_lock = threading.Lock()

# 频道文案的模板前缀（「资源名称：无耻之徒 1-11」）：前缀会粘进候选标题，
# 识别出的作品名变成「资源名称：无耻之徒」，媒体身份匹配必然失败，分享收录了却永远不展示。
_NOTE_PREFIX_PATTERN = re.compile(r"^\s*(?:资源名称|资源名|片名|名称)\s*[:：]\s*")

# 标题里声明的总集数（更新218集 / 全219集 / 共12话）；频道文案经常与实际分享不符。
_CLAIM_EPISODE_PATTERN = re.compile(r"(?:更新至?|全集?|共)\s*(\d{1,4})\s*[集话]")
# 声明集数低于该值时不做一致性判断，避免短片、综艺等正常分集被误伤。
_CLAIM_MIN_EPISODES = 60
# 实际最大集号低于声明集数的该比例时，判定标题与实际内容不符。
_CLAIM_TOLERANCE_RATIO = 0.5
# 各平台允许的分享域名后缀：频道文案经常把链接写成错域名，下载必然失败。
_PLATFORM_HOST_SUFFIXES = {
    "quark": ("quark.cn",),
    "uc": ("uc.cn",),
    "pan115": ("115.com", "115cdn.com"),
    "baidu": ("baidu.com",),
    "xunlei": ("xunlei.com",),
    "tianyi": ("189.cn",),
    "pan123": ("123pan.com", "123pan.cn", "123684.com", "123865.com", "123912.com"),
    "pan139": ("139.com",),
    "guangya": ("guangyapan.com",),
}
# PanSou 的 cloud_types 取值口径与本项目平台标识不同：115、123 去掉 pan 前缀，139 改叫 mobile。
# 取值写错时服务端静默返回 0 条且不报错，故三个反直觉映射按实测写死并由用例锁住。
_CLOUD_TYPE_BY_PLATFORM = {
    "quark": "quark",
    "uc": "uc",
    "pan139": "mobile",
    "pan123": "123",
    "pan115": "115",
    "guangya": "guangya",
    "baidu": "baidu",
    "xunlei": "xunlei",
    "tianyi": "tianyi",
}


def _strip_note_prefix(title: str) -> str:
    """
    去掉频道文案的模板前缀，只保留真正的片名部分。

    :param title: 频道文案归一化后的标题
    :return: 剥掉「资源名称：」这类前缀后的标题
    """
    return _NOTE_PREFIX_PATTERN.sub("", title or "").strip()


class PansouModule(_ModuleBase):
    """
    按 PS 站点配置搜索 PanSou，并把平台分组的分享链接展开为网盘候选。

    客户端按站点缓存，配置指纹变化时重建；模块不落盘 token，也不实现转存与下载。
    """

    def __init__(self) -> None:
        """
        初始化站点客户端缓存与并发锁。
        """
        super().__init__()
        self._client_lock = threading.RLock()
        self._clients: Dict[str, Tuple[Tuple[Any, ...], PansouClient]] = {}

    def init_module(self) -> None:
        """
        配置重载时丢弃旧客户端，后续请求按最新站点配置重建。
        """
        with self._client_lock:
            self._clients.clear()

    def init_setting(self) -> None:
        """
        PanSou 由 PS 站点配置驱动，不声明独立的模块开关。
        """

    def stop(self) -> None:
        """
        释放缓存的客户端；token 只在内存中，无需额外清理。
        """
        with self._client_lock:
            self._clients.clear()

    def test(self) -> Optional[Tuple[bool, str]]:
        """
        模块级没有全局配置，可用性由 test_netdisk_site 按站点校验。
        """
        return None

    @staticmethod
    def get_name() -> str:
        """
        返回模块展示名称。
        """
        return "PanSou"

    @staticmethod
    def get_type() -> ModuleType:
        """
        获取模块类型。
        """
        return ModuleType.Indexer

    @staticmethod
    def get_subtype() -> OtherModulesType:
        """
        获取模块子类型。
        """
        return OtherModulesType.Pansou

    @staticmethod
    def get_priority() -> int:
        """
        获取模块优先级，数字越小优先级越高。
        """
        return 2

    @staticmethod
    def _as_text(value: Any) -> str:
        """
        将站点字段转换为去除首尾空白的文本。
        """
        if value is None:
            return ""
        return str(value).strip()

    @staticmethod
    def _as_flag(value: Any) -> bool:
        """
        将接口字段转换为布尔值。

        :param value: 原始字段值，可能是布尔、数字或文本
        :return: 真值时返回 True
        """
        if isinstance(value, bool):
            return value
        if isinstance(value, (int, float)):
            return bool(value)
        return str(value or "").strip().lower() in {"1", "true", "yes", "on"}

    @staticmethod
    def _cloud_types() -> Optional[str]:
        """
        把启用平台集合转换成 PanSou 的 cloud_types 参数。

        全部平台都启用时过滤是空操作，一个都没启用时不应限制平台，两种情形都返回
        None，让请求保持改造前的形态；只有启用集合是全部平台的严格子集时才过滤，
        避免把取链校验名额浪费在未启用平台上。

        :return: 逗号分隔的 PanSou 平台取值；无需过滤时返回 None
        """
        from app.application.netdisk.settings import enabled_platforms
        from app.domain.netdisk import NetdiskPlatform

        enabled = enabled_platforms()
        if not enabled or enabled >= frozenset(NetdiskPlatform):
            return None
        enabled_names = {platform.value for platform in enabled}
        values = [cloud for platform, cloud in _CLOUD_TYPE_BY_PLATFORM.items() if platform in enabled_names]
        return ",".join(values) or None

    @classmethod
    def _site_address(cls, site: Dict[str, Any]) -> str:
        """
        读取站点 PanSou 地址，缺项时返回空字符串。

        :param site: PS 站点配置
        :return: 去掉尾部斜杠的服务地址
        """
        return cls._as_text(site.get("url")).rstrip("/")

    @classmethod
    def _site_token(cls, site: Dict[str, Any]) -> str:
        """
        读取站点 Bearer token，未开启认证时为空。

        :param site: PS 站点配置
        :return: token 文本
        """
        return cls._as_text(site.get("token"))

    @classmethod
    def _site_username(cls, site: Dict[str, Any]) -> str:
        """
        读取站点登录用户名，使用 token 认证时为空。

        :param site: PS 站点配置
        :return: 用户名文本
        """
        return cls._as_text(site.get("username"))

    @classmethod
    def _site_password(cls, site: Dict[str, Any]) -> str:
        """
        读取站点登录密码，使用 token 认证时为空。

        :param site: PS 站点配置
        :return: 密码原文
        """
        password = site.get("password")
        return password if isinstance(password, str) else ""

    @classmethod
    def _site_timeout(cls, site: Dict[str, Any]) -> int:
        """
        读取站点请求超时，非法值回退为 30 秒。
        """
        try:
            timeout = int(site.get("timeout") or 30)
        except (TypeError, ValueError):
            return 30
        return timeout if timeout > 0 else 30

    def _site_key(self, site: Dict[str, Any]) -> str:
        """
        返回站点客户端缓存键，优先使用站点 id，其次使用服务地址。
        """
        return self._as_text(site.get("id") or site.get("url"))

    def _get_client(self, site: Dict[str, Any]) -> PansouClient:
        """
        按站点缓存客户端，配置指纹变化时重建。

        :param site: PS 站点配置
        :return: 该站点的 PanSou 客户端
        """
        key = self._site_key(site)
        address = self._site_address(site)
        token = self._site_token(site)
        username = self._site_username(site)
        password = self._site_password(site)
        fingerprint = (address, token, username, password, self._site_timeout(site))
        with self._client_lock:
            cached = self._clients.get(key)
            if cached and cached[0] == fingerprint:
                return cached[1]
            client = PansouClient(
                base_url=address,
                token=token,
                username=username,
                password=password,
                timeout=self._site_timeout(site),
            )
            self._clients[key] = (fingerprint, client)
            return client

    def _warn_unavailable(self, site: Dict[str, Any], action: str) -> None:
        """
        记录站点缺少 PanSou 地址的统一告警。
        """
        site_name = self._as_text(site.get("name") or site.get("id")) or "未知站点"
        logger.warn(f"PS 站点 {site_name} 缺少 PanSou 地址，无法{action}")

    def _build_torrents(self, site: Dict[str, Any], entries: List[Dict[str, Any]]) -> List[TorrentInfo]:
        """
        将归一化条目展开为网盘候选，并按平台与分享链接去重。

        :param site: PS 站点配置
        :param entries: 客户端返回的归一化条目
        :return: 网盘候选列表
        """
        torrents: List[TorrentInfo] = []
        seen: set[str] = set()
        site_name = self._as_text(site.get("name")) or None
        site_downloader = self._as_text(site.get("downloader")) or None
        for entry in entries or []:
            if not isinstance(entry, dict):
                continue
            url = self._as_text(entry.get("url"))
            if not url:
                continue
            platform = self._as_text(entry.get("platform"))
            if not candidates.platform_supported(platform) or not candidates.platform_enabled(platform):
                continue
            if not self._platform_matches_host(platform, url):
                # 频道文案里的链接可能是错域名或伪造域名（如 pan.qoark.cn），下载必然失败，直接丢弃。
                logger.info(f"{self._as_text(entry.get('title')) or url} 链接域名与平台不符，已丢弃：{url}")
                continue
            # 同一分享可能以不同链接形式重复出现，按分享码去重；无法解析分享码时保留完整链接。
            share_ref = parse_share_link(url, self._as_text(entry.get("password")) or None)
            dedup_key = f"{share_ref.platform.value}:{share_ref.share_id}" if share_ref and share_ref.share_id else url
            dedup_key = dedup_key.rstrip("/") or url
            if dedup_key in seen:
                continue
            seen.add(dedup_key)
            title = _strip_note_prefix(self._as_text(entry.get("title")))
            source = self._as_text(entry.get("source"))
            torrents.append(TorrentInfo(
                site=site.get("id"),
                site_name=site_name,
                site_downloader=site_downloader,
                title=title or url,
                description=None,
                enclosure=url,
                page_url=url,
                pubdate=self._as_text(entry.get("pubdate")) or None,
                download_type="netdisk",
                netdisk_platform=platform or None,
                share_password=self._as_text(entry.get("password")) or None,
                # 网盘资源转存后本地下载不产生 PT 计费，按 1x 上传 / 免费下载展示。
                uploadvolumefactor=1.0,
                downloadvolumefactor=0.0,
                labels=[source] if source else [],
            ))
        return torrents

    @staticmethod
    def _platform_matches_host(platform: str, url: str) -> bool:
        """
        判断分享链接的域名是否属于该平台。

        频道文案里的链接常写成错域名（如把 quark 写成 pan.qoark.cn），这类链接
        永远取不到内容，应在进入取链前丢弃；未知平台不做判断，交给平台过滤。

        :param platform: PanSou 返回的平台标识
        :param url: 分享链接
        :return: 域名属于该平台或无法判断时返回 True
        """
        suffixes = _PLATFORM_HOST_SUFFIXES.get(str(platform or "").strip())
        if not suffixes:
            return True
        host = (urlsplit(url).hostname or "").lower()
        if not host:
            return False
        return any(host == suffix or host.endswith(f".{suffix}") for suffix in suffixes)

    @staticmethod
    def _alive_cache_key(site: Dict[str, Any], identity: str) -> str:
        """
        构造分享有效性缓存键，按站点隔离不同 PanSou 实例。

        :param site: PS 站点配置
        :param identity: 分享标识
        :return: 缓存键
        """
        return f"{site.get('id') or site.get('url')}:{identity}"

    @staticmethod
    def _index_site_id(site: Dict[str, Any]) -> str:
        """
        构造持久索引中的站点标识。
        """
        return str(site.get("id") or site.get("url") or site.get("name") or "")

    @staticmethod
    def _index_media_key(media_type: Optional[Any], target_names: Tuple[str, ...]) -> str:
        """
        构造持久索引中的媒体身份；类型与目标名称共同决定质量门结论。
        """
        type_value = getattr(media_type, "value", media_type)
        names = "|".join(sorted({str(name).strip() for name in target_names if str(name).strip()}))
        return f"{type_value or ''}:{names}"

    @staticmethod
    def _index_title(torrent: TorrentInfo) -> str:
        """
        返回用于判断标题变化后是否仍可复用质量结论的标题文本。
        """
        return str(torrent.title or "")

    @staticmethod
    def _index_get(
        index: Any,
        *,
        site_id: str,
        share_key: str,
        media_key: str,
        rule_version: str,
        title: str,
    ) -> Any:
        """
        读取持久索引；索引故障时退回真实校验，不阻断搜索。
        """
        try:
            return index.get(
                site_id=site_id,
                share_key=share_key,
                media_key=media_key,
                rule_version=rule_version,
                title=title,
            )
        except Exception as error:  # noqa: BLE001 - 索引故障不能影响正常搜索
            logger.warning(f"网盘搜索索引读取失败，继续真实校验：{type(error).__name__} {error}")
            return None

    @staticmethod
    def _index_put(
        index: Any,
        *,
        site_id: str,
        share_key: str,
        media_key: str,
        rule_version: str,
        state: str,
        detail: Optional[Dict[str, Any]],
        title: str,
        ttl_seconds: float,
    ) -> None:
        """
        写入持久索引；写入失败只记录告警，不改变搜索结果。
        """
        try:
            index.put(
                site_id=site_id,
                share_key=share_key,
                media_key=media_key,
                rule_version=rule_version,
                state=state,
                detail=detail,
                title=title,
                ttl_seconds=ttl_seconds,
            )
        except Exception as error:  # noqa: BLE001 - 索引故障不能影响正常搜索
            logger.warning(f"网盘搜索索引写入失败：{type(error).__name__} {error}")

    def _inspect_with_singleflight(
        self,
        index: Any,
        singleflight_key: str,
        torrent: TorrentInfo,
        cached_detail: Optional[Dict[str, Any]],
        media_type: Optional[Any],
        target_names: Tuple[str, ...],
    ) -> Tuple[Optional[Dict[str, Any]], bool]:
        """
        对同一分享、媒体与规则版本的并发校验只执行一次真实取链。
        """
        return index.singleflight(
            singleflight_key,
            lambda: self._inspect_share(
                torrent,
                cached_detail,
                media_type,
                target_names,
            ),
        )

    @staticmethod
    def _cached_alive(key: str) -> Optional[Tuple[bool, Optional[Dict[str, Any]]]]:
        """
        读取缓存中的分享有效性与分享详情。

        只缓存有效性，集数与短剧判定每次搜索都重新计算，阈值调整后才能立即生效。

        :param key: 缓存键
        :return: 命中时返回 (有效性, 分享详情)，未命中或过期返回 None
        """
        now = time.time()
        with _alive_lock:
            hit = _alive_cache.get(key)
        if hit and now - hit[0] < _ALIVE_CACHE_TTL:
            return bool(hit[1]), hit[2]
        return None

    @staticmethod
    def _store_alive(key: str, alive: bool, detail: Optional[Dict[str, Any]] = None) -> None:
        """
        写入分享有效性缓存，超过容量时整体清空。

        :param key: 缓存键
        :param alive: 分享是否有效
        :param detail: 有效时一并缓存的分享详情，供后续搜索复用
        """
        with _alive_lock:
            if len(_alive_cache) >= _ALIVE_CACHE_LIMIT:
                _alive_cache.clear()
            _alive_cache[key] = (time.time(), alive, detail if alive else None)

    @staticmethod
    def _blacklist_hit(torrent: TorrentInfo) -> bool:
        """
        判断候选的分享是否已在下载阶段被判为不可用（分享黑名单）。

        下载失败时分享会被拉黑；搜索阶段先查一遍，既省掉一次必然失败的取链，
        也让订阅不会反复选中同一个坏分享。

        :param torrent: 网盘候选
        :return: 命中黑名单返回 True
        """
        from app.application.netdisk.share_blacklist import get_share_blacklist

        ref = parse_share_link(str(torrent.enclosure or ""), torrent.share_password)
        if ref is None or not ref.share_id:
            return False
        platform = str(torrent.netdisk_platform or ref.platform.value or "")
        try:
            return get_share_blacklist().is_blacklisted(platform, ref.share_id) is not None
        except Exception:  # noqa: BLE001 - 黑名单读取失败不阻断搜索
            return False

    @staticmethod
    def _inspect_remote_share(
        torrent: TorrentInfo,
        platform: str,
        cached_detail: Optional[Dict[str, Any]] = None,
        media_type: Optional[Any] = None,
        target_names: Tuple[str, ...] = (),
    ) -> Tuple[Optional[Dict[str, Any]], bool]:
        """
        用本机统一取链适配器检查网盘候选。

        明确失效返回 `alive=False`；鉴权、超时或网络异常返回 `unverified`，
        由调用方丢弃而不是当成有效候选展示。缓存中已有完整文件树时直接复用，
        避免重复遍历。

        :param torrent: 待检查的网盘候选
        :param platform: 平台标识
        :param cached_detail: 缓存中已有的分享详情，含 `_files` 时跳过网络请求
        :param media_type: 目标媒体类型，用于按影视或音乐分流判定
        :return: (分享详情, 是否通过质量检查)
        """
        from app.application.netdisk.resolve import NetdiskResolveService
        from app.domain.netdisk import NetdiskError, NetdiskErrorCode

        if cached_detail and cached_detail.get("_files"):
            return cached_detail, PansouModule._passes_pansou_quality(
                torrent, cached_detail, media_type, target_names
            )
        try:
            service = NetdiskResolveService()
            walked = service.walk(
                str(torrent.enclosure or ""),
                torrent.share_password,
                platform,
            )
        except NetdiskError as error:
            # 判失效与无法判定都留痕：只有计数没有名单时，用户反馈「这条为什么没搜到」无从查起。
            if error.code is NetdiskErrorCode.SHARE_INVALID:
                logger.info(
                    f"{torrent.title} 判分享失效，已丢弃：{error.code.value} {error.message} "
                    f"| {torrent.enclosure}"
                )
                return {"alive": False}, False
            logger.info(
                f"{torrent.title} 无法判定有效性，已丢弃：{error.code.value} {error.message} "
                f"| {torrent.enclosure}"
            )
            return {"alive": True, "unverified": True}, True
        except Exception as error:  # noqa: BLE001 - 网络与超时统一按未验证保留
            logger.info(
                f"{torrent.title} 校验异常，已丢弃：{type(error).__name__} {error} | {torrent.enclosure}"
            )
            return {"alive": True, "unverified": True}, True
        files = [
            {
                "name": item.name,
                "path": item.path or item.name,
                "size": item.size,
                "duration": int(getattr(item, "duration", 0) or 0),
            }
            for item in walked.files
        ]
        # 分享根目录是文件夹时详情大小为 0，用递归展开后的文件大小求和兜底。
        file_size = int(walked.detail.size or 0) or sum(int(item.size or 0) for item in walked.files)
        detail = {
            "alive": True,
            "file_size": file_size,
            "file_names": [item.name for item in walked.detail.files],
            "stoken": walked.detail.stoken,
            "_files": files,
            "truncated": bool(getattr(walked, "truncated", False)),
        }
        return detail, PansouModule._passes_pansou_quality(
            torrent, detail, media_type, target_names
        )

    @classmethod
    def _passes_pansou_quality(
        cls,
        torrent: TorrentInfo,
        detail: Dict[str, Any],
        media_type: Optional[Any] = None,
        target_names: Tuple[str, ...] = (),
    ) -> bool:
        """
        在通用质量门之前先做 PanSou 来源专属的内容一致性检查。

        PanSou 的标题来自频道文案，与实际分享内容可能完全无关：例如标题写
        「斗破苍穹 年番 4K 更新218集」，分享里却是另一部短剧的 40 个编号文件。
        这里用标题声明的总集数与分享实际集号做交叉校验，明显对不上的直接丢弃。

        :param torrent: 待检查的网盘候选
        :param detail: 分享详情，含 `_files` 文件树
        :param media_type: 目标媒体类型，用于按影视或音乐分流判定
        :return: 通过返回 True
        """
        files = detail.get("_files")
        if isinstance(files, list) and cls._claim_conflicts(torrent.title or "", files):
            return False
        return candidates.passes_quality(
            torrent, detail, media_type=media_type, target_names=target_names
        )

    @staticmethod
    def _claim_conflicts(title: str, files: List[Dict[str, Any]]) -> bool:
        """
        判断标题声明的总集数是否与实际分享的集号明显矛盾。

        只对声明集数不小于 `_CLAIM_MIN_EPISODES` 的标题生效，且要求实际最大集号
        低于声明集数的一半才判定矛盾，避免把「只放最近若干集」的正常分享误伤。

        :param title: 候选标题（PanSou 的频道文案）
        :param files: 分享文件树中的文件条目
        :return: 判定为内容与标题不符时返回 True
        """
        claims = [int(value) for value in _CLAIM_EPISODE_PATTERN.findall(str(title or ""))]
        if not claims:
            return False
        claim = max(claims)
        if claim < _CLAIM_MIN_EPISODES:
            return False
        numbers: set[int] = set()
        for entry in files or []:
            if not isinstance(entry, dict):
                continue
            numbers.update(candidates.episode_numbers(str(entry.get("name") or "")))
        if not numbers:
            return False
        if max(numbers) >= claim * _CLAIM_TOLERANCE_RATIO:
            return False
        logger.info(
            f"{title} 标题声明 {claim} 集，分享实际最大集号 {max(numbers)}，内容与标题不符，已丢弃"
        )
        return True

    def _inspect_share(
        self,
        torrent: TorrentInfo,
        cached_detail: Optional[Dict[str, Any]] = None,
        media_type: Optional[Any] = None,
        target_names: Tuple[str, ...] = (),
    ) -> Tuple[Optional[Dict[str, Any]], bool]:
        """
        检查单个候选：统一走本机取链，可复用缓存并执行质量检查。

        在线程池中执行，避免逐个候选串行请求。

        :param torrent: 待检查的网盘候选
        :param cached_detail: 缓存中已有的分享详情，含 `_files` 时跳过网络请求
        :param media_type: 目标媒体类型，用于按影视或音乐分流判定
        :return: (分享详情, 是否通过质量检查)；无法判定时详情为 None
        """
        platform = str(torrent.netdisk_platform or "").strip()
        return self._inspect_remote_share(
            torrent, platform, cached_detail, media_type, target_names
        )

    @staticmethod
    def _share_identity(torrent: TorrentInfo) -> str:
        """
        提取候选的缓存键片段，优先使用统一解析出的平台分享码。

        :param torrent: 网盘候选
        :return: 缓存键片段
        """
        url = str(torrent.enclosure or "")
        share_ref = parse_share_link(url, torrent.share_password)
        if share_ref is not None and share_ref.share_id:
            return f"{share_ref.platform.value}:{share_ref.share_id}"
        # 没有可解析分享码时保留完整地址，避免同一域名下不同分享共用缓存键。
        return url.rstrip("/") or url

    @staticmethod
    def _log_filter_summary(
        site: Dict[str, Any],
        checked: int,
        kept: int,
        dropped: Dict[str, int],
        elapsed_seconds: float = 0.0,
    ) -> None:
        """
        汇总一次搜索的候选过滤结果，让「结果变少」有据可查。

        :param site: PS 站点配置
        :param checked: 参与校验的候选数
        :param kept: 最终保留的候选数
        :param dropped: 各类丢弃原因的计数
        :param elapsed_seconds: 本次校验耗时秒数
        """
        site_name = PansouModule._as_text(site.get("name") or site.get("id")) or "未知站点"
        logger.info(
            f"PS 站点 {site_name} 分享校验：候选 {checked}，保留 {kept}，"
            f"丢弃失效 {dropped.get('invalid', 0)}、无法确认 {dropped.get('undecidable', 0)}、"
            f"质量不符 {dropped.get('quality', 0)}、黑名单 {dropped.get('blocked', 0)}，"
            f"耗时 {elapsed_seconds:.1f}s（{_ALIVE_WORKERS} 并发）"
        )

    def _filter_alive_shares(
        self,
        site: Dict[str, Any],
        torrents: List[TorrentInfo],
        media_type: Optional[Any] = None,
        target_names: Tuple[str, ...] = (),
        on_verified: Optional[Callable[[TorrentInfo], None]] = None,
    ) -> List[TorrentInfo]:
        """
        只保留确认有效的分享，候选全量检查，不按条数截断。

        结果页与订阅都不该出现「点开是分享已失效」的卡片：明确失效、命中分享
        黑名单、以及无法判定（鉴权、限流、网络异常、预算内没跑完）的候选一律
        丢弃，不再标未验证放行，丢弃原因按类别计数进日志。

        :param site: PS 站点配置
        :param torrents: 去重后的网盘候选
        :param media_type: 目标媒体类型，用于按影视或音乐分流判定
        :param target_names: 目标作品名集合，供质量门判断内容是否相关
        :param on_verified: 每确认一条有效候选时立即调用的回调；用于渐进式搜索
        :return: 确认有效的候选，保持原顺序
        """
        if not torrents:
            return []
        started_at = time.monotonic()
        ordered = sorted(
            torrents,
            key=lambda torrent: torrent.pubdate or "",
            reverse=True,
        )
        alive_flags: Dict[int, bool] = {}
        dropped = {"invalid": 0, "undecidable": 0, "quality": 0, "blocked": 0}
        pending: List[Tuple[TorrentInfo, str, Optional[Dict[str, Any]], str, str]] = []
        index = get_search_index()
        site_id = self._index_site_id(site)
        media_key = self._index_media_key(media_type, target_names)
        rule_version = QUALITY_RULE_VERSION
        for torrent in ordered:
            if self._blacklist_hit(torrent):
                alive_flags[id(torrent)] = False
                dropped["blocked"] += 1
                continue
            share_key = self._share_identity(torrent)
            title = self._index_title(torrent)
            indexed = self._index_get(
                index,
                site_id=site_id,
                share_key=share_key,
                media_key=media_key,
                rule_version=rule_version,
                title=title,
            )
            if indexed is not None:
                if indexed.state == "verified":
                    torrent.verification_state = "verified"
                    if on_verified is not None:
                        on_verified(torrent)
                    alive_flags[id(torrent)] = True
                    continue
                if indexed.state in {"invalid", "quality"}:
                    alive_flags[id(torrent)] = False
                    dropped[indexed.state] += 1
                    continue
            cache_key = self._alive_cache_key(site, share_key)
            cached = self._cached_alive(cache_key)
            if cached is not None and not cached[0]:
                alive_flags[id(torrent)] = False
                dropped["invalid"] += 1
                self._index_put(
                    index,
                    site_id=site_id,
                    share_key=share_key,
                    media_key=media_key,
                    rule_version=rule_version,
                    state="invalid",
                    detail=None,
                    title=title,
                    ttl_seconds=INVALID_TTL_SECONDS,
                )
                continue
            pending.append((torrent, cache_key, cached[1] if cached else None, share_key, title))
        if pending:
            executor = ThreadPoolExecutor(max_workers=_ALIVE_WORKERS)
            try:
                futures = {}
                for torrent, cache_key, cached_detail, share_key, title in pending:
                    singleflight_key = (
                        f"{site_id}|{share_key}|{media_key}|{rule_version}|{title}"
                    )
                    future = executor.submit(
                        self._inspect_with_singleflight,
                        index,
                        singleflight_key,
                        torrent,
                        cached_detail,
                        media_type,
                        target_names,
                    )
                    futures[future] = (torrent, cache_key, share_key, title)
                for future in as_completed(futures, timeout=_ALIVE_BUDGET_SECONDS):
                    torrent, cache_key, share_key, title = futures[future]
                    try:
                        detail, passed = future.result()
                    except Exception:  # noqa: BLE001 - 无法判定同样不展示
                        detail, passed = {"alive": True, "unverified": True}, True
                    if detail is None:
                        detail, passed = {"alive": True, "unverified": True}, True
                    if not detail.get("alive"):
                        self._store_alive(cache_key, False)
                        self._index_put(
                            index,
                            site_id=site_id,
                            share_key=share_key,
                            media_key=media_key,
                            rule_version=rule_version,
                            state="invalid",
                            detail=None,
                            title=title,
                            ttl_seconds=INVALID_TTL_SECONDS,
                        )
                        alive_flags[id(torrent)] = False
                        dropped["invalid"] += 1
                        continue
                    if detail.get("unverified"):
                        self._index_put(
                            index,
                            site_id=site_id,
                            share_key=share_key,
                            media_key=media_key,
                            rule_version=rule_version,
                            state="undecidable",
                            detail=None,
                            title=title,
                            ttl_seconds=UNDECIDABLE_TTL_SECONDS,
                        )
                        alive_flags[id(torrent)] = False
                        dropped["undecidable"] += 1
                        continue
                    if not passed:
                        self._index_put(
                            index,
                            site_id=site_id,
                            share_key=share_key,
                            media_key=media_key,
                            rule_version=rule_version,
                            state="quality",
                            detail=detail,
                            title=title,
                            ttl_seconds=QUALITY_TTL_SECONDS,
                        )
                        alive_flags[id(torrent)] = False
                        dropped["quality"] += 1
                        continue
                    self._store_alive(cache_key, True, detail)
                    self._index_put(
                        index,
                        site_id=site_id,
                        share_key=share_key,
                        media_key=media_key,
                        rule_version=rule_version,
                        state="verified",
                        detail=detail,
                        title=title,
                        ttl_seconds=VERIFIED_TTL_SECONDS,
                    )
                    torrent.verification_state = "verified"
                    if on_verified is not None:
                        on_verified(torrent)
                    alive_flags[id(torrent)] = True
            except TimeoutError:
                logger.debug("PS 站点分享有效性检查超时，未完成的候选按无法确认丢弃")
            finally:
                executor.shutdown(wait=False, cancel_futures=True)
        for torrent in ordered:
            if id(torrent) in alive_flags:
                continue
            alive_flags[id(torrent)] = False
            dropped["undecidable"] += 1
        kept = [torrent for torrent in ordered if alive_flags.get(id(torrent))]
        self._log_filter_summary(
            site,
            len(ordered),
            len(kept),
            dropped,
            elapsed_seconds=time.monotonic() - started_at,
        )
        return kept

    def _start_verification_job(
        self,
        site: Dict[str, Any],
        torrents: List[TorrentInfo],
        media_type: Optional[Any],
        target_names: Tuple[str, ...],
        page: int,
    ) -> str:
        """
        启动后台分享校验任务，并立即返回任务标识。

        :param site: PS 站点配置
        :param torrents: 去重后的网盘候选
        :param media_type: 目标媒体类型
        :param target_names: 目标作品名集合
        :param page: 触发校验的站点页码
        :return: 后台校验任务标识
        """
        hub = NetdiskVerificationHub.shared()
        job_id = hub.create(
            site_id=site.get("id"),
            site_name=site.get("name"),
            page=page,
        )
        for torrent in torrents:
            torrent.verification_job_id = job_id

        def publish_verified(torrent: TorrentInfo) -> None:
            """
            把新确认的候选副本交给轮询方。
            """
            hub.publish(job_id, torrent)

        def run() -> None:
            """
            在后台执行全量校验，并在结束时收口任务。
            """
            kept_count = 0
            try:
                kept = self._filter_alive_shares(
                    site,
                    torrents,
                    media_type,
                    target_names,
                    on_verified=publish_verified,
                )
                kept_count = len(kept)
            except Exception as error:  # noqa: BLE001 - 后台任务异常不能让任务永久悬挂
                logger.warning(f"PS 站点后台分享校验失败：{type(error).__name__} {error}")
            finally:
                hub.finish(job_id, kept_count)

        threading.Thread(
            target=run,
            name=f"pansou-verify-{job_id[:8]}",
            daemon=True,
        ).start()
        return job_id

    def search_netdisk_torrents(
        self,
        site: Dict[str, Any],
        keyword: str,
        mtype: Optional[Any] = None,
        page: int = 0,
        progressive: bool = False,
    ) -> Optional[List[TorrentInfo]]:
        """
        搜索一个 PS 站点的网盘分享，并把每条链接展开为候选。

        :param site: PS 站点配置；非 ps 站点返回 None 交由其他模块处理
        :param keyword: 搜索关键词
        :param mtype: 媒体类型，用于区分影视与音乐的质量门判据
        :param page: 页码，PanSou 搜索不使用
        :param progressive: 是否立即返回待确认候选并在后台逐条校验
        :return: 网盘候选列表；非 ps 站点返回 None，失败时返回空列表
        """
        if not isinstance(site, dict) or site.get("kind") != "ps":
            return None
        if not self._as_text(keyword):
            report_site_search_outcome(attempted=True, outcome="success")
            report_site_search_page(raw_count=0, has_more=False)
            return []
        if not self._site_address(site):
            self._warn_unavailable(site, "搜索网盘资源")
            report_site_search_outcome(
                attempted=True,
                outcome="error",
                error="PS 站点缺少 PanSou 地址",
            )
            return []
        try:
            entries = self._get_client(site).search(keyword, cloud_types=self._cloud_types())
        except PansouError as err:
            site_name = self._as_text(site.get("name") or site.get("id")) or "未知站点"
            logger.warn(f"PS 站点 {site_name} 网盘搜索失败：{err}")
            report_site_search_outcome(attempted=True, outcome="error", error=str(err))
            return []
        except Exception as err:  # noqa: BLE001 - 未预期异常同样按站点失败处理
            site_name = self._as_text(site.get("name") or site.get("id")) or "未知站点"
            logger.warn(f"PS 站点 {site_name} 网盘搜索失败：{err}")
            report_site_search_outcome(attempted=True, outcome="error", error=str(err))
            return []
        torrents = self._build_torrents(site, entries)
        if progressive and torrents:
            index = get_search_index()
            site_id = self._index_site_id(site)
            media_key = self._index_media_key(mtype, (str(keyword or ""),))
            rule_version = QUALITY_RULE_VERSION
            unresolved: List[TorrentInfo] = []
            for torrent in torrents:
                entry = self._index_get(
                    index,
                    site_id=site_id,
                    share_key=self._share_identity(torrent),
                    media_key=media_key,
                    rule_version=rule_version,
                    title=self._index_title(torrent),
                )
                if entry is not None:
                    if entry.state == "verified":
                        torrent.verification_state = "verified"
                        continue
                    if entry.state in {"invalid", "quality"}:
                        continue
                unresolved.append(torrent)
            job_id = ""
            if unresolved:
                job_id = self._start_verification_job(
                    site,
                    unresolved,
                    mtype,
                    (str(keyword or ""),),
                    page,
                )
            unresolved_ids = {id(torrent) for torrent in unresolved}
            items = []
            for torrent in torrents:
                if id(torrent) in unresolved_ids:
                    item = copy.copy(torrent)
                    item.verification_state = "pending"
                    item.verification_job_id = job_id
                    items.append(item)
                elif torrent.verification_state == "verified":
                    items.append(torrent)
            report_site_search_outcome(attempted=True, outcome="success")
            report_site_search_page(raw_count=len(items), has_more=False)
            return items
        if not progressive:
            torrents = self._filter_alive_shares(
                site, torrents, mtype, (str(keyword or ""),)
            )
        report_site_search_outcome(attempted=True, outcome="success")
        report_site_search_page(raw_count=len(torrents), has_more=False)
        return torrents

    async def async_search_netdisk_torrents(
        self,
        site: Dict[str, Any],
        keyword: str,
        mtype: Optional[Any] = None,
        page: int = 0,
        progressive: bool = False,
    ) -> Optional[List[TorrentInfo]]:
        """
        异步搜索一个 PS 站点的网盘分享，阻塞请求放到线程池执行。
        """
        return await asyncio.to_thread(
            self.search_netdisk_torrents,
            site,
            keyword,
            mtype,
            page,
            progressive,
        )

    def test_netdisk_site(self, site: Dict[str, Any]) -> Optional[Tuple[bool, str]]:
        """
        验证 PS 站点地址与凭据是否可用。

        先读公开的 /api/health 确认地址可达；服务端开了认证时，health 仍然返回
        200，必须再验一次凭据，否则凭据缺失或错误也会被报成可用。

        :param site: PS 站点配置；非 ps 站点返回 None
        :return: 是否可用及失败原因
        """
        if not isinstance(site, dict) or site.get("kind") != "ps":
            return None
        if not self._site_address(site):
            return False, "PS 站点缺少 PanSou 地址"
        client = self._get_client(site)
        try:
            payload = client.health()
        except PansouError as err:
            return False, str(err)
        except Exception as err:  # noqa: BLE001 - 未预期异常统一按连接失败返回
            return False, f"PanSou 连接失败：{err}"
        status = self._as_text(payload.get("status")).lower()
        if status and status != "ok":
            return False, f"PanSou 状态异常：{status}"
        if not self._as_flag(payload.get("auth_enabled")):
            return True, ""
        if not (self._site_username(site) and self._site_password(site)) and not self._site_token(site):
            return False, "PanSou 已开启认证：请填写用户名密码或 Bearer token"
        try:
            client.verify_credentials()
        except PansouError as err:
            return False, str(err)
        except Exception as err:  # noqa: BLE001 - 未预期异常统一按连接失败返回
            return False, f"PanSou 连接失败：{err}"
        return True, ""
