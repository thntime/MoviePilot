"""
MusicDock 整曲直接下载模块。

按搜索候选中的内部定位符取流、写 MoviePilot 解析出的本地下载目录，并在
成功返回前校验音频头、真实时长、码率与预检音质；不合格文件不会被接受到
下载历史，下载链因此可以继续尝试下一个候选。
"""

from __future__ import annotations

import hashlib
import re
import threading
import time
from pathlib import Path
from typing import Any, Optional, Union
from urllib.parse import parse_qs, unquote, urlsplit

from app.adapters.musicdock import store
from app.adapters.musicdock.client import MusicDockError, get_cached_client
from app.application.audio import AudioMetadataHelper
from app.domain.context import MusicInfo
from app.foundation.text import sanitize_filename
from app.modules import _ModuleBase
from app.runtime.log import logger
from app.schemas.download import DOWNLOAD_TASK_ALREADY_EXISTS
from app.schemas.transfer import DownloaderFile, DownloaderTorrent
from app.schemas.types import DownloaderType, MediaType, ModuleType, TorrentQueryStatus, TorrentStatus

NAME = "MusicDock"
_QUALITY_RANKS = {"flac": 4, "320k": 3, "192k": 2, "128k": 1}
_LOSSLESS_EXTS = {"flac", "wav", "aiff", "aif", "ape", "alac", "dsf", "dff"}
_HASH_LOCK = threading.RLock()
_CANCEL_EVENTS: dict[str, threading.Event] = {}
_CHUNK_SIZE = 256 * 1024
_TASK_STATES_ACTIVE = {"downloading"}
_TASK_STATES_DONE = {"completed", "transferred"}
_COVER_MIMES = {"jpg": "image/jpeg", "png": "image/png", "webp": "image/webp"}


def _as_text(value: Any) -> str:
    """
    把配置或记录字段转为去空白的字符串。
    """
    return str(value or "").strip()


def _cover_extension(data: bytes) -> str:
    """
    根据图片魔数识别 MusicDock 同目录封面扩展名。
    """
    if data.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    return ""


def _write_music_download_extras(
    client: Any,
    uid: str,
    track: dict[str, Any],
    final_path: Path,
) -> None:
    """
    把 MusicDock 的歌词、封面及基础标签随整曲一起落盘。

    歌词写同名 LRC，封面写同主名图片并内嵌到音频；下载器只读 MusicDock
    的歌词/封面接口，不调用会写入对方曲库的完整下载队列。
    """
    lyrics = ""
    try:
        lyrics = str(client.get_lyrics(uid) or "")
    except Exception as error:  # noqa: BLE001 - 可选歌词不能影响已完成的音频下载
        logger.warning(f"MusicDock 获取歌词失败：{uid} - {error}")
    cover_data = b""
    cover_url = _as_text(track.get("cover_url"))
    if cover_url:
        try:
            cover_data = bytes(client.fetch_cover(cover_url) or b"")
        except Exception as error:  # noqa: BLE001 - 可选封面不能影响已完成的音频下载
            logger.warning(f"MusicDock 获取封面失败：{cover_url} - {error}")
    cover_ext = _cover_extension(cover_data)
    if lyrics.strip():
        try:
            final_path.with_suffix(".lrc").write_text(lyrics, encoding="utf-8")
        except OSError as error:
            logger.warning(f"MusicDock 保存歌词失败：{final_path} - {error}")
    if cover_ext:
        try:
            final_path.with_suffix(f".{cover_ext}").write_bytes(cover_data)
        except OSError as error:
            logger.warning(f"MusicDock 保存封面失败：{final_path} - {error}")
    title = _as_text(track.get("title"))
    if not title:
        return
    artists = [
        str(artist).strip()
        for artist in (track.get("artists") or [])
        if str(artist).strip()
    ]
    info = MusicInfo(
        title=title,
        artists=artists,
        album=_as_text(track.get("album")) or None,
    )
    if not AudioMetadataHelper.write(
        final_path,
        info,
        cover_data=cover_data if cover_ext else None,
        cover_mime=_COVER_MIMES.get(cover_ext, "image/jpeg"),
        overwrite=False,
        write_tags=True,
        cover_overwrite=True,
    ):
        logger.warning(f"MusicDock 写入音频标签或封面失败：{final_path}")


def _quality_rank(value: Any) -> int:
    """
    将预检音质或真实音频档位转换为数字。
    """
    return _QUALITY_RANKS.get(_as_text(value).lower(), 0)


def _quality_tag(quality: Any, ext: Any) -> str:
    """
    生成文件名中的音质标记。
    """
    value = _as_text(quality).lower()
    extension = _as_text(ext).lower()
    if value == "flac":
        return {"wav": "WAV", "aiff": "AIFF", "aif": "AIFF", "ape": "APE",
                "alac": "ALAC", "dsf": "DSF", "dff": "DFF"}.get(extension, "FLAC")
    return {"320k": "320K", "192k": "192K", "128k": "128K"}.get(value, extension.upper() or "AUDIO")


def _parse_enclosure(content: Union[Path, str, bytes]) -> Optional[dict[str, Any]]:
    """
    解析 MusicDock 候选的内部定位符；无效或非本模块协议时返回 None。
    """
    text = content.decode("utf-8", errors="replace") if isinstance(content, bytes) else str(content or "")
    try:
        parsed = urlsplit(text)
        if parsed.scheme != "musicdock" or not parsed.netloc:
            return None
        site_id = int(parsed.netloc)
        uid = unquote(parsed.path.lstrip("/"))
        params = parse_qs(parsed.query)
        expected = _as_text((params.get("expected") or [""])[0]).lower()
    except (TypeError, ValueError):
        return None
    if site_id <= 0 or not uid or not expected:
        return None
    return {"site_id": site_id, "uid": uid, "expected_quality": expected}


def _task_hash(site_id: int, uid: str, expected_quality: str) -> str:
    """
    为一次站点曲目选择生成稳定的 40 位任务标识。
    """
    raw = f"musicdock|{site_id}|{uid}|{expected_quality}".encode("utf-8")
    return hashlib.sha1(raw).hexdigest()


def _safe_filename(artist_text: str, title: str, quality_tag: str, ext: str) -> str:
    """
    生成 Windows 与 Linux 均可用的歌曲文件名。
    """
    raw = f"{artist_text} - {title} [{quality_tag}]"
    cleaned = sanitize_filename(raw) or "MusicDock"
    cleaned = re.sub(r"[\x00-\x1f]", " ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip().strip(". ")
    if len(cleaned) > 150:
        cleaned = cleaned[:150].rstrip(" .")
    if not cleaned:
        cleaned = "MusicDock"
    return f"{cleaned}.{ext}"


def _part_path(final_path: Path) -> Path:
    """
    保留扩展名作为音频格式提示，同时用 .part 标记未校验文件。
    """
    return final_path.with_name(f"{final_path.stem}.part{final_path.suffix}")


def _unique_path(download_dir: Path, filename: str) -> Path:
    """
    在下载目录中找不冲突的最终文件名，连同未完成的 .part 一起避让。
    """
    candidate = download_dir / filename
    stem, suffix = Path(filename).stem, Path(filename).suffix
    index = 2
    while candidate.exists() or _part_path(candidate).exists():
        candidate = download_dir / f"{stem} ({index}){suffix}"
        index += 1
        if index > 1000:
            break
    return candidate


def _magic_ok(path: Path, ext: str) -> bool:
    """
    根据容器魔数验证音频头，避免把 HTML 或片段当完整歌曲。
    """
    extension = _as_text(ext).lower()
    try:
        with path.open("rb") as handle:
            head = handle.read(16)
    except OSError:
        return False
    if extension == "flac":
        return head[:4] == b"fLaC" or (head[:3] == b"ID3" and b"fLaC" in head)
    if extension == "mp3":
        return head[:3] == b"ID3" or (len(head) > 1 and head[0] == 0xFF and (head[1] & 0xE0) == 0xE0)
    if extension == "wav":
        return head[:4] == b"RIFF" and head[8:12] == b"WAVE"
    if extension in {"aiff", "aif"}:
        return head[:4] == b"FORM" and head[8:12] in {b"AIFF", b"AIFC"}
    if extension in {"ogg", "oga", "opus"}:
        return head[:4] == b"OggS"
    if extension in {"m4a", "aac"}:
        return head[4:8] == b"ftyp" or (len(head) > 1 and head[0] == 0xFF and (head[1] & 0xF0) == 0xF0)
    if extension == "ape":
        return head[:4] == b"MAC "
    if extension == "dsf":
        return head[:4] == b"DSD "
    if extension == "dff":
        return head[:4] in {b"FRM8", b"DSD "}
    if extension == "wma":
        return head[:8] == b"\x30\x26\xb2\x75\x8e\x66\xcf\x11"
    return False


def _actual_quality_rank(tags: Any) -> int:
    """
    从真实音频标签读取无损或码率，换算为与预检可比的档位。
    """
    if not tags:
        return 0
    if bool(getattr(tags, "audio_lossless", False)):
        return 4
    try:
        bitrate = int(getattr(tags, "bitrate", 0) or 0)
    except (TypeError, ValueError):
        bitrate = 0
    if bitrate >= 256000:
        return 3
    if bitrate >= 160000:
        return 2
    if bitrate > 0:
        return 1
    return 0


def _validate_download(
    path: Path,
    *,
    ext: str,
    expected_duration: float,
    expected_rank: int,
    expected_size: int,
) -> Optional[str]:
    """
    校验音频头、时长、码率、大小和音质；通过返回 None，否则返回中文原因。
    """
    if not path.exists() or path.stat().st_size <= 0:
        return "MusicDock 下载为空文件"
    size = path.stat().st_size
    if expected_size > 0 and size != expected_size:
        return f"文件大小与预检不一致（{size} != {expected_size}）"
    if not _magic_ok(path, ext):
        return "音频头校验失败，文件不是可读音频"
    try:
        tags = AudioMetadataHelper.read_tags(path)
    except Exception as error:  # noqa: BLE001 - 损坏文件不能进入下载历史
        return f"音频解析失败：{error}"
    if not tags:
        return "无法读取音频元数据"
    try:
        duration = float(getattr(tags, "duration", 0) or 0)
    except (TypeError, ValueError):
        duration = 0.0
    if duration <= 0:
        return "无法读取真实音频时长"
    if expected_duration >= 30:
        short_limit = min(expected_duration * 0.6, expected_duration - 15)
        if duration < short_limit:
            return f"音频时长 {duration:.0f} 秒短于完整曲目 {expected_duration:.0f} 秒，疑似试听片"
        if size * 8 / duration < 48_000:
            return "音频码率异常，疑似试听片或错误文件"
    elif expected_duration > 0 and duration < max(1.0, expected_duration * 0.5):
        return f"音频时长 {duration:.1f} 秒与预期 {expected_duration:.0f} 秒不符"
    actual_rank = _actual_quality_rank(tags)
    if actual_rank < expected_rank:
        return "实际音质低于预检，已丢弃"
    return None


def _normalize_status(status: Any) -> TorrentQueryStatus:
    """
    兼容 TorrentStatus、TorrentQueryStatus 与历史中文字符串。
    """
    value = getattr(status, "value", status)
    text = _as_text(value).lower()
    if text in {"", "all", "全部"}:
        return TorrentQueryStatus.ALL
    if text in {"可转移", "transfer"}:
        return TorrentQueryStatus.TRANSFER
    if text in {"下载中", "downloading"}:
        return TorrentQueryStatus.DOWNLOADING
    if text in {"completed", "complete", "seeding", "完成", "已完成"}:
        return TorrentQueryStatus.COMPLETED
    if text in {"paused", "pause", "暂停", "已暂停"}:
        return TorrentQueryStatus.PAUSED
    return TorrentQueryStatus.ALL


def _as_hashes(value: Union[str, list[str], None]) -> list[str]:
    """
    统一单任务与多任务标识参数。
    """
    if isinstance(value, str):
        return [value]
    return list(value or [])


def _to_float(value: Any) -> float:
    """
    将接口数值转换为浮点数；无效值回退为零。
    """
    try:
        return float(value or 0)
    except (TypeError, ValueError):
        return 0.0


def _to_int(value: Any) -> int:
    """
    将接口数值转换为整数；无效值回退为零。
    """
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _preflight_download(
    client: Any,
    site_id: int,
    uid: str,
    expected_quality: str,
    expected_rank: int,
) -> tuple[Optional[dict[str, Any]], Optional[str]]:
    """
    在开始写盘前复核曲目详情和当前预检，准备文件名与任务身份。
    """
    try:
        track = client.get_track(uid)
        checks = client.check([uid], "lossless")
        checked = next(
            (item for item in checks if isinstance(item, dict) and _as_text(item.get("uid")) == uid),
            None,
        )
    except MusicDockError as error:
        return None, str(error)
    if not checked or not checked.get("available"):
        reason = _as_text((checked or {}).get("reason")) or "曲目当前不可下载"
        return None, f"MusicDock 预检未通过：{reason}"
    current_rank = _quality_rank(checked.get("quality"))
    if current_rank <= 0:
        return None, "MusicDock 预检未返回有效音质"
    if current_rank < expected_rank:
        return None, "MusicDock 当前音质低于预检，已换下一候选"
    ext = _as_text(checked.get("ext")).lower()
    if current_rank == 4 and ext not in _LOSSLESS_EXTS:
        ext = "flac"
    if not ext:
        ext = "mp3"
    raw_title = _as_text(track.get("title"))
    raw_artists = track.get("artists")
    artists: list[Any] = raw_artists if isinstance(raw_artists, list) else []
    artist_text = _as_text(track.get("artist_text")) or " / ".join(
        str(item).strip() for item in artists if str(item or "").strip()
    )
    quality_tag = _quality_tag(checked.get("quality"), ext)
    return {
        "uid": uid,
        "track": track,
        "checked": checked,
        "ext": ext,
        "filename": _safe_filename(artist_text, raw_title, quality_tag, ext),
        "display_title": f"{artist_text} - {raw_title}".strip(" -"),
        "task_hash": _task_hash(site_id, uid, expected_quality),
        "duration": _to_float(track.get("duration")),
        "expected_size": _to_int(checked.get("size")),
        "quality": _as_text(checked.get("quality")),
    }, None


def _stream_to_part(
    client: Any,
    uid: str,
    part_path: Path,
    task_hash: str,
    expected_size: int,
    expected_duration: float,
    expected_rank: int,
    ext: str,
    cancel: threading.Event,
) -> None:
    """
    流式写入 .part 并校验响应长度、音频头、时长、码率与预检音质。
    """
    started = time.monotonic()
    downloaded = 0
    last_report = started
    content_length = 0
    with client.stream_track(uid, "lossless") as response:
        headers = getattr(response, "headers", {})
        content_type = _as_text(headers.get("Content-Type")).lower()
        if content_type and not (
            content_type.startswith("audio/") or "octet-stream" in content_type
        ):
            raise MusicDockError(f"MusicDock 返回的不是音频：{content_type}")
        try:
            content_length = int(headers.get("Content-Length") or 0)
        except (TypeError, ValueError):
            content_length = 0
        if content_length > 0 and expected_size > 0 and content_length != expected_size:
            raise MusicDockError("MusicDock 响应长度与预检不一致")
        with part_path.open("wb") as handle:
            for chunk in response.iter_content(chunk_size=_CHUNK_SIZE):
                if cancel.is_set():
                    raise MusicDockError("MusicDock 下载已取消")
                if not chunk:
                    continue
                handle.write(chunk)
                downloaded += len(chunk)
                now = time.monotonic()
                if now - last_report >= 0.5:
                    total = content_length or expected_size or 0
                    progress = round(downloaded / total * 100, 1) if total else 0.0
                    speed = downloaded / max(now - started, 0.001)
                    store.update_task(
                        task_hash,
                        bytes_done=downloaded,
                        progress=min(progress, 99.9),
                        size=total or downloaded,
                        dlspeed=f"{speed / 1024 / 1024:.2f} MiB/s",
                    )
                    last_report = now
    actual_size = part_path.stat().st_size if part_path.exists() else 0
    if content_length > 0 and actual_size != content_length:
        raise MusicDockError("MusicDock 下载不完整：响应长度与文件大小不一致")
    error_message = _validate_download(
        part_path,
        ext=ext,
        expected_duration=expected_duration,
        expected_rank=expected_rank,
        expected_size=expected_size,
    )
    if error_message:
        raise MusicDockError(error_message)


def _record_download_failure(
    task_hash: str,
    part_path: Path,
    message: str,
    display_title: str,
) -> None:
    """
    清理未完成的音频并记录失败任务，供下载链继续尝试下一候选。
    """
    try:
        part_path.unlink(missing_ok=True)
    except OSError:
        pass
    store.update_task(task_hash, state="error", error=message, progress=0.0, bytes_done=0)
    _CANCEL_EVENTS.pop(task_hash, None)
    logger.warning(f"MusicDock 下载失败 [{display_title}]：{message}")


class MusicDockDownloaderModule(_ModuleBase):
    """
    MusicDock 的本地文件下载器与任务查询提供者。
    """

    def init_module(self) -> None:
        """
        初始化完成；任务记录在调用时从持久索引读取。
        """

    def init_setting(self) -> None:
        """
        由 musicdock 站点配置驱动，无独立下载器开关。
        """

    def stop(self) -> None:
        """
        取消仍在进行的下载流；未完成文件会被清理。
        """
        for event in list(_CANCEL_EVENTS.values()):
            event.set()

    def test(self) -> None:
        """
        没有独立配置，可用性在单曲下载时按站点会话验证。
        """
        return None

    @staticmethod
    def get_name() -> str:
        """
        返回下载器显示名称。
        """
        return NAME

    @staticmethod
    def get_type() -> ModuleType:
        """
        返回下载器模块类型。
        """
        return ModuleType.Downloader

    @staticmethod
    def get_subtype() -> DownloaderType:
        """
        返回下载器子类型。
        """
        return DownloaderType.MusicDock

    @staticmethod
    def get_priority() -> int:
        """
        返回模块优先级；必须排在 PT 下载器之前，避免 musicdock 内容被其失败结果短路。
        """
        return 0

    def download(
        self,
        content: Union[Path, str, bytes],
        download_dir: Path,
        cookie: str,
        episodes: Optional[set[int]] = None,
        category: Optional[str] = None,
        label: Optional[str] = None,
        downloader: Optional[str] = None,
        custom_words: Optional[str] = None,
        download_type: Optional[str] = None,
        netdisk_platform: Optional[str] = None,
        share_password: Optional[str] = None,
        netdisk_share_token: Optional[str] = None,
        season: Optional[Union[int, str, list[int]]] = None,
        episode_targets: Optional[dict[int, set[int]]] = None,
        episode_runtimes: Optional[dict[str, int]] = None,
        media_runtime: Optional[int] = None,
        source: Optional[str] = None,
        **kwargs: Any,
    ) -> Optional[tuple[Optional[str], Optional[str], Optional[str], str]]:
        """
        同步取完整曲并验证；失败时返回空哈希，让下载链换下一个候选。

        :param content: 搜索候选的 musicdock:// 内部定位符
        :param download_dir: MoviePilot 为该媒体解析出的本地下载目录
        :param download_type: 必须为 musicdock，其他类型不处理
        :return: (下载器名, 任务哈希, 布局, 错误消息)；不处理时返回 None
        """
        if _as_text(download_type) != "musicdock":
            return None
        target = _parse_enclosure(content)
        if target is None:
            return NAME, None, None, "MusicDock 下载定位符无效"
        site_id = int(target["site_id"])
        uid = str(target["uid"])
        expected_quality = str(target["expected_quality"])
        expected_rank = _quality_rank(expected_quality)
        if expected_rank <= 0:
            return NAME, None, None, "MusicDock 预检音质无效"
        client = get_cached_client(site_id)
        if client is None:
            return NAME, None, None, "MusicDock 站点会话已失效，请重新搜索后再试"
        prepared, error = _preflight_download(client, site_id, uid, expected_quality, expected_rank)
        if prepared is None:
            return NAME, None, None, error or "MusicDock 预检失败"
        checked = prepared["checked"]
        ext = prepared["ext"]
        filename = prepared["filename"]
        display_title = prepared["display_title"]
        task_hash = prepared["task_hash"]
        duration = prepared["duration"]
        expected_size = prepared["expected_size"]

        target_dir = Path(download_dir)
        target_dir.mkdir(parents=True, exist_ok=True)
        with _HASH_LOCK:
            existing = store.get_task(task_hash)
            if existing and _as_text(existing.get("state")) in (_TASK_STATES_ACTIVE | _TASK_STATES_DONE):
                return NAME, task_hash, None, DOWNLOAD_TASK_ALREADY_EXISTS
            final_path = _unique_path(target_dir, filename)
            part_path = _part_path(final_path)
            record = {
                "hash": task_hash,
                "downloader": NAME,
                "site_id": site_id,
                "uid": uid,
                "title": display_title,
                "name": final_path.name,
                "path": str(final_path),
                "save_path": str(target_dir),
                "content_path": str(final_path),
                "category": MediaType.MUSIC.value,
                "size": expected_size,
                "bytes_done": 0,
                "progress": 0.0,
                "state": "downloading",
                "error": "",
                "expected_quality": expected_quality,
                "quality": _as_text(checked.get("quality")),
                "ext": ext,
                "expected_duration": duration,
                "reconciled": False,
                "created_at": time.time(),
            }
            store.upsert_task(record)
            cancel = threading.Event()
            _CANCEL_EVENTS[task_hash] = cancel

        try:
            _stream_to_part(
                client,
                uid,
                part_path,
                task_hash,
                expected_size,
                duration,
                expected_rank,
                ext,
                cancel,
            )
            part_path.replace(final_path)
        except Exception as error:  # noqa: BLE001 - 失败要转成下载链可继续换源的结果
            error_message = str(error) or "MusicDock 下载失败"
            _record_download_failure(task_hash, part_path, error_message, display_title)
            return NAME, None, None, error_message
        _CANCEL_EVENTS.pop(task_hash, None)
        try:
            _write_music_download_extras(client, uid, prepared["track"], final_path)
        except Exception as error:  # noqa: BLE001 - 元数据写入失败不能把已校验音频判为下载失败
            logger.warning(f"MusicDock 写入歌曲附带信息失败：{final_path} - {error}")
        final_size = final_path.stat().st_size
        store.update_task(
            task_hash,
            state="completed",
            progress=100.0,
            bytes_done=final_size,
            size=final_size,
            dlspeed="",
            completed_at=time.time(),
        )
        logger.info(f"MusicDock 下载完成：{final_path}")
        return NAME, task_hash, None, ""

    def list_torrents(
        self,
        status: Optional[Union[TorrentStatus, TorrentQueryStatus, str]] = None,
        hashs: Optional[Union[list[str], str]] = None,
        downloader: Optional[str] = None,
        include_all_tags: bool = False,
    ) -> Optional[list[DownloaderTorrent]]:
        """
        从持久索引返回 MusicDock 下载任务。
        """
        if downloader and _as_text(downloader).lower() not in {"musicdock", NAME.lower()}:
            return []
        wanted = _normalize_status(status)
        allowed_hashes = _as_hashes(hashs)
        tasks = []
        for record in store.all_tasks():
            state = _as_text(record.get("state"))
            task_hash = _as_text(record.get("hash"))
            if allowed_hashes and task_hash not in allowed_hashes:
                continue
            if wanted == TorrentQueryStatus.TRANSFER and state != "completed":
                continue
            if wanted == TorrentQueryStatus.DOWNLOADING and state != "downloading":
                continue
            if wanted == TorrentQueryStatus.COMPLETED and state not in _TASK_STATES_DONE:
                continue
            if wanted == TorrentQueryStatus.PAUSED and state != "paused":
                continue
            if not allowed_hashes and wanted == TorrentQueryStatus.ALL and state == "transferred":
                continue
            tasks.append(DownloaderTorrent(
                downloader=NAME,
                hash=task_hash,
                title=_as_text(record.get("title")) or "MusicDock",
                site_name="MusicDock",
                name=_as_text(record.get("name")),
                path=Path(_as_text(record.get("path"))) if record.get("path") else None,
                size=float(record.get("size") or 0),
                selected_size=float(record.get("size") or 0),
                progress=float(record.get("progress") or 0),
                state=state,
                error=_as_text(record.get("error")) or None,
                dlspeed=_as_text(record.get("dlspeed")) or None,
                save_path=_as_text(record.get("save_path")),
                content_path=_as_text(record.get("content_path")) or None,
                category=MediaType.MUSIC.value,
                tags="MusicDock",
                trackers=[],
            ))
        return tasks

    def torrent_files(self, tid: str, downloader: Optional[str] = None) -> Optional[list[DownloaderFile]]:
        """
        返回任务中唯一的音频文件，供下载历史与整理流程定位。
        """
        record = store.get_task(str(tid))
        if not record:
            return []
        return [DownloaderFile(
            id=record.get("hash"),
            name=_as_text(record.get("name")),
            size=int(record.get("size") or 0),
            priority=1,
            progress=float(record.get("progress") or 0),
        )]

    def transfer_completed(self, hashs: str, downloader: Optional[str] = None) -> None:
        """
        整理完成后保留记录并标记 transferred，避免等待清理时找不到任务。
        """
        for task_hash in _as_hashes(hashs):
            if store.get_task(task_hash):
                store.update_task(task_hash, state="transferred")

    def mark_reconciled(self, hashs: Union[str, list[str]], downloader: Optional[str] = None) -> None:
        """
        标记失败任务已完成对账。
        """
        for task_hash in _as_hashes(hashs):
            if store.get_task(task_hash):
                store.update_task(task_hash, reconciled=True)

    def set_torrents_tag(
        self,
        hashs: Union[str, list[str]],
        tags: list[str],
        downloader: Optional[str] = None,
    ) -> Optional[bool]:
        """
        MusicDock 使用固定任务标签，不执行额外的 tags 写入。
        """
        return True

    def remove_torrents(
        self,
        hashs: Union[str, list[str]],
        delete_file: Optional[bool] = True,
        downloader: Optional[str] = None,
    ) -> Optional[bool]:
        """
        删除任务记录，并按需删除已完成的音频及未完成文件。

        只有明确属于 MusicDock 的任务才由本模块处理；其他下载器的任务或
        没有自己记录的无主调用返回 None，让派发器继续询问后续下载器。
        """
        if downloader and _as_text(downloader).lower() not in {"musicdock", NAME.lower()}:
            return None
        tasks = [(task_hash, store.get_task(task_hash)) for task_hash in _as_hashes(hashs)]
        if not any(record for _, record in tasks):
            return False if _as_text(downloader) else None
        handled = False
        for task_hash, record in tasks:
            if not record:
                continue
            handled = True
            if delete_file:
                path = Path(_as_text(record.get("path")))
                for candidate in (path, _part_path(path)):
                    try:
                        candidate.unlink(missing_ok=True)
                    except OSError as error:
                        logger.warning(f"MusicDock 删除文件失败 [{candidate}]：{error}")
                        return False
            store.delete_task(task_hash)
        return handled

    def stop_torrents(self, hashs: Union[list[str], str], downloader: Optional[str] = None) -> Optional[bool]:
        """
        请求取消仍在流式写入的 MusicDock 任务。
        """
        found = False
        for task_hash in _as_hashes(hashs):
            event = _CANCEL_EVENTS.get(task_hash)
            if event is not None:
                event.set()
                found = True
        return True if found else None

    def start_torrents(self, hashs: Union[list[str], str], downloader: Optional[str] = None) -> Optional[bool]:
        """
        MusicDock 没有可恢复的暂停队列；重新搜索后再次下载即可。
        """
        return None
