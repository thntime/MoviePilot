"""
MusicDock 音乐搜索模块：只返回经严格匹配且预检可用的整曲候选。
"""

from __future__ import annotations

import re
from typing import Any, List, Optional
from urllib.parse import quote

from app.adapters.musicdock.client import (
    MusicDockError,
    clear_clients,
    get_client,
)
from app.application.site.observation import report_site_search_outcome, report_site_search_page
from app.application.site.protocol import SiteConnectionResult
from app.domain.context import MusicInfo, TorrentInfo
from app.domain.meta.metamusic import MetaMusic
from app.domain.music import match_music_resource
from app.modules import _ModuleBase
from app.runtime.log import logger
from app.schemas.types import MediaType, ModuleType, OtherModulesType

_QUALITY_RANKS = {"flac": 4, "320k": 3, "192k": 2, "128k": 1}
_QUALITY_TAGS = {"flac": "FLAC", "320k": "320K", "192k": "192K", "128k": "128K"}
_COVER_MARKERS = re.compile(r"(?:\bcover\b|翻唱|翻自)", re.IGNORECASE)


def _as_text(value: Any) -> str:
    """
    将接口字段转为去除首尾空白的字符串。
    """
    return str(value or "").strip()


def _quality_rank(quality: Any) -> int:
    """
    将 MusicDock 预检返回的归一音质折算为可比较档位。
    """
    return _QUALITY_RANKS.get(_as_text(quality).lower(), 0)


def _quality_tag(quality: Any, ext: Any) -> str:
    """
    生成候选标题里的音质标记；只依据本次预检返回的字段。
    """
    value = _as_text(quality).lower()
    extension = _as_text(ext).lower()
    if value == "flac":
        return {
            "wav": "WAV",
            "aiff": "AIFF",
            "aif": "AIFF",
            "ape": "APE",
            "alac": "ALAC",
            "dsf": "DSF",
            "dff": "DFF",
        }.get(extension, "FLAC")
    return _QUALITY_TAGS.get(value, extension.upper() or "AUDIO")


def _track_artists(track: dict[str, Any]) -> List[str]:
    """
    读取搜索返回的结构化歌手数组，忽略空值。
    """
    raw = track.get("artists")
    if not isinstance(raw, list):
        return []
    return [str(item).strip() for item in raw if str(item or "").strip()]


def _musicdock_enclosure(site_id: int, uid: str, expected_quality: str) -> str:
    """
    生成只含站点主键与曲目 UID 的内部下载定位符，不携带任何凭据。
    """
    return (
        f"musicdock://{site_id}/{quote(uid, safe='')}"
        f"?quality=lossless&expected={quote(expected_quality, safe='')}"
    )


def _candidate_fields(
    site: dict[str, Any],
    track: dict[str, Any],
    checked: dict[str, Any],
) -> tuple[str, str, str]:
    """
    生成候选展示标题、描述与音质标签。
    """
    raw_title = _as_text(track.get("title"))
    artists = _track_artists(track)
    artist_text = _as_text(track.get("artist_text")) or " / ".join(artists)
    album = _as_text(track.get("album"))
    quality_tag = _quality_tag(checked.get("quality"), checked.get("ext"))
    source_name = _as_text(track.get("source")) or _as_text(site.get("name")) or "MusicDock"
    title = f"{artist_text} - {raw_title} [{quality_tag}]"
    description = (
        f"歌手：{artist_text} | 专辑：{album} | "
        f"音源：{source_name} | 音质：{quality_tag}"
    )
    return title, description, quality_tag


def _track_matches(music: MusicInfo, track: dict[str, Any]) -> bool:
    """
    用结构化歌手、标题与专辑校验严格匹配，拒绝翻唱和不确定候选。
    """
    raw_title = _as_text(track.get("title"))
    artists = _track_artists(track)
    album = _as_text(track.get("album"))
    if not raw_title or not artists:
        return False
    if _COVER_MARKERS.search(raw_title) and not _COVER_MARKERS.search(_as_text(music.title)):
        return False
    parsed = MetaMusic.parse_resource(
        raw_title,
        f"歌手：{' / '.join(artists)} | 专辑：{album}",
    )
    parsed.artists = list(artists)
    parsed.album = album or parsed.album
    match = match_music_resource(
        music,
        raw_title,
        "",
        MediaType.MUSIC.value,
        meta=parsed,
    )
    return match.status == "exact"


def _accepts_music_type(mtype: Any) -> bool:
    """
    只接受未限定或音乐媒体类型，避免 MusicDock 被影视搜索调用。
    """
    if mtype in (None, MediaType.MUSIC):
        return True
    return _as_text(getattr(mtype, "value", mtype)) in {
        MediaType.MUSIC.value,
        MediaType.UNKNOWN.value,
    }


def _collect_search_tracks(payload: dict[str, Any]) -> tuple[list[dict[str, Any]], int, int]:
    """
    汇总 MusicDock 搜索返回的各源曲目和源级错误计数。
    """
    results = payload.get("results")
    tracks: list[dict[str, Any]] = []
    source_count = 0
    source_errors = 0
    if isinstance(results, dict):
        for source in results.values():
            if not isinstance(source, dict):
                continue
            source_count += 1
            if _as_text(source.get("error")):
                source_errors += 1
            for track in source.get("tracks") or []:
                if isinstance(track, dict):
                    tracks.append(track)
    return tracks, source_count, source_errors


def _unique_uids(tracks: list[dict[str, Any]]) -> list[str]:
    """
    按首次出现顺序收集去重后的曲目 UID。
    """
    uids: list[str] = []
    for track in tracks:
        uid = _as_text(track.get("uid"))
        if uid and uid not in uids:
            uids.append(uid)
    return uids


def _checks_by_uid(checks: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """
    将预检数组索引为 UID 到结果的字典。
    """
    return {
        _as_text(item.get("uid")): item
        for item in checks
        if isinstance(item, dict) and _as_text(item.get("uid"))
    }


def _build_candidate(
    site: dict[str, Any],
    track: dict[str, Any],
    checked: Optional[dict[str, Any]],
    mediainfo: MusicInfo,
) -> Optional[TorrentInfo]:
    """
    将一条严格匹配且预检可用的曲目投影为 MusicDock 整曲候选。
    """
    uid = _as_text(track.get("uid"))
    if not uid or not checked or not checked.get("available"):
        return None
    quality_rank = _quality_rank(checked.get("quality"))
    if quality_rank <= 0:
        return None
    title, description, _tag = _candidate_fields(site, track, checked)
    final_match = match_music_resource(
        mediainfo,
        title,
        description,
        MediaType.MUSIC.value,
        meta=MetaMusic.parse_resource(title, description),
    )
    if final_match.status != "exact":
        return None
    site_id = int(site.get("id") or 0)
    return TorrentInfo(
        site=site_id,
        site_name=_as_text(site.get("name")) or _as_text(site.get("domain")) or "MusicDock",
        site_order=int(site.get("pri") or 0),
        site_cookie="",
        site_ua="",
        site_proxy=bool(site.get("proxy")),
        site_downloader="",
        title=title,
        description=description,
        enclosure=_musicdock_enclosure(site_id, uid, _as_text(checked.get("quality")).lower()),
        category=MediaType.MUSIC.value,
        size=int(checked.get("size") or 0),
        seeders=0,
        downloadvolumefactor=0,
        uploadvolumefactor=1,
        pri_order=quality_rank * 100,
        download_type="musicdock",
    )


class MusicDockModule(_ModuleBase):
    """
    音乐站点搜索模块，由 Site 的 musicdock 类型配置驱动。
    """

    def init_module(self) -> None:
        """
        配置重载时丢弃旧会话，后续按最新站点凭据重建。
        """
        clear_clients()

    def init_setting(self) -> None:
        """
        MusicDock 由站点配置驱动，没有独立模块开关。
        """

    def stop(self) -> None:
        """
        释放 MusicDock 客户端会话。
        """
        clear_clients()

    def test(self) -> None:
        """
        没有独立配置，站点可用性由 test_site 按站点验证。
        """
        return None

    @staticmethod
    def get_name() -> str:
        """
        返回模块展示名称。
        """
        return "MusicDock"

    @staticmethod
    def get_type() -> ModuleType:
        """
        返回模块类型。
        """
        return ModuleType.Indexer

    @staticmethod
    def get_subtype() -> OtherModulesType:
        """
        返回模块子类型。
        """
        return OtherModulesType.MusicDock

    @staticmethod
    def get_priority() -> int:
        """
        返回模块优先级；该模块只处理 musicdock 站点。
        """
        return 5

    @staticmethod
    def test_site(site: dict[str, Any]) -> SiteConnectionResult:
        """
        使用站点地址和用户名密码执行一次登录验证。

        :param site: 站点配置，含 url、username、password、timeout
        :return: 支持情况、成功状态与可展示的失败原因
        """
        if _as_text(site.get("kind")) != "musicdock":
            return SiteConnectionResult(supported=False)
        try:
            get_client(site).login()
        except MusicDockError as error:
            return SiteConnectionResult(supported=True, success=False, message=str(error))
        except Exception as error:  # noqa: BLE001 - 站点测试必须返回明确失败
            return SiteConnectionResult(supported=True, success=False, message=f"MusicDock 连接失败：{error}")
        return SiteConnectionResult(supported=True, success=True, message="MusicDock 连接成功")

    def search_torrents(
        self,
        site: dict[str, Any],
        keyword: str,
        mtype: Optional[MediaType] = None,
        page: int = 0,
        mediainfo: Optional[MusicInfo] = None,
    ) -> Optional[List[TorrentInfo]]:
        """
        搜索 MusicDock 并按目标身份严格匹配、预检后返回整曲候选。

        :param site: musicdock 站点配置
        :param keyword: 当前搜索关键词
        :param mtype: 搜索媒体类型
        :param page: 页码；MusicDock 只提供第一页
        :param mediainfo: 目标媒体；只有明确音乐作品时才展示候选
        :return: 已确认匹配且可用的整曲候选；不属于本模块时返回 None
        """
        if _as_text(site.get("kind")) != "musicdock":
            return None
        if not isinstance(mediainfo, MusicInfo):
            return []
        if not _accepts_music_type(mtype):
            return []
        if _as_text(getattr(mediainfo, "music_type", "")) == "album":
            return []
        if int(page or 0) > 0 or not _as_text(keyword):
            report_site_search_outcome(attempted=True, outcome="success")
            report_site_search_page(raw_count=0, has_more=False)
            return []
        try:
            client = get_client(site)
            payload = client.search(keyword, limit=30)
        except MusicDockError as error:
            self._report_error(site, error)
            return []
        except Exception as error:  # noqa: BLE001 - 搜索失败要落到站点诊断与 UI 提示
            self._report_error(site, error)
            return []

        tracks, source_count, source_errors = _collect_search_tracks(payload)
        if source_count and source_errors == source_count and not tracks:
            self._report_error(site, MusicDockError("MusicDock 所有音源均搜索失败"))
            return []

        matched = [track for track in tracks if _track_matches(mediainfo, track)]
        if not matched:
            report_site_search_outcome(attempted=True, outcome="success")
            report_site_search_page(raw_count=0, has_more=False)
            return []

        uids = _unique_uids(matched)
        try:
            checks = client.check(uids, "lossless")
        except Exception as error:  # noqa: BLE001 - 预检失败不能退回元数据
            self._report_error(site, error)
            return []
        by_uid = _checks_by_uid(checks)
        candidates = [
            candidate
            for track in matched
            if (candidate := _build_candidate(site, track, by_uid.get(_as_text(track.get("uid"))), mediainfo))
        ]
        candidates.sort(key=lambda item: int(item.pri_order or 0), reverse=True)
        report_site_search_outcome(attempted=True, outcome="success")
        report_site_search_page(raw_count=len(candidates), has_more=False)
        return candidates

    @staticmethod
    def _report_error(site: dict[str, Any], error: Exception) -> None:
        """
        记录站点搜索失败并上报诊断，不泄露登录凭据。
        """
        name = _as_text(site.get("name")) or _as_text(site.get("id")) or "未知站点"
        logger.warning(f"MusicDock 站点 {name} 音乐搜索失败：{error}")
        report_site_search_outcome(attempted=True, outcome="error", error=str(error))
