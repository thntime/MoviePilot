"""
验证 MusicDock 整曲下载、质量门槛、失败清理和任务状态流转。
"""

from __future__ import annotations

import io
import wave
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator
from unittest.mock import Mock

import pytest
from mutagen.flac import FLAC
from PIL import Image

import app.modules.musicdock_downloader as downloader_module
from app.adapters.musicdock import store as store_module
from app.modules.musicdock_downloader import MusicDockDownloaderModule
from app.schemas.types import TorrentStatus


def _wav_bytes(duration: int = 32, sample_rate: int = 8000) -> bytes:
    """
    生成真实可解析的 16 位单声道 WAV，码率约 128kbps。
    """
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as writer:
        writer.setnchannels(1)
        writer.setsampwidth(2)
        writer.setframerate(sample_rate)
        writer.writeframes(b"\x00\x00" * int(sample_rate * duration))
    return buffer.getvalue()


class FakeStreamResponse:
    """
    提供 requests 流式响应的最小字段。
    """

    def __init__(self, data: bytes, content_type: str = "audio/wav") -> None:
        self.data = data
        self.headers = {
            "Content-Type": content_type,
            "Content-Length": str(len(data)),
        }

    def iter_content(self, chunk_size: int = 256 * 1024) -> Iterator[bytes]:
        """
        按块返回下载数据。
        """
        for start in range(0, len(self.data), chunk_size):
            yield self.data[start:start + chunk_size]


class FakeDownloadClient:
    """
    提供曲目详情、预检和整曲流的下载替身。
    """

    def __init__(
        self,
        *,
        duration: int = 32,
        check_quality: str = "128k",
        check_ext: str = "wav",
        data: bytes | None = None,
        expected_size: int | None = None,
        lyrics: str = "",
        cover_data: bytes = b"",
        cover_url: str = "",
    ) -> None:
        self.track = {
            "uid": "netease:good",
            "title": "晴天",
            "artists": ["周杰伦"],
            "artist_text": "周杰伦",
            "album": "叶惠美",
            "duration": duration,
            "cover_url": cover_url,
        }
        self.lyrics = lyrics
        self.cover_data = cover_data
        self.cover_urls: list[str] = []
        self.data = data if data is not None else _wav_bytes(duration)
        self.check_result = {
            "uid": "netease:good",
            "available": True,
            "quality": check_quality,
            "ext": check_ext,
            "size": expected_size if expected_size is not None else len(self.data),
            "bitrate": 128,
            "reason": "",
        }
        self.stream_calls = 0

    def get_track(self, uid: str) -> dict[str, Any]:
        """
        返回预设曲目详情。
        """
        assert uid == "netease:good"
        return self.track

    def check(self, uids: list[str], quality: str = "lossless") -> list[dict[str, Any]]:
        """
        返回预设预检结果。
        """
        assert uids == ["netease:good"]
        return [self.check_result]

    def get_lyrics(self, uid: str) -> str:
        """
        返回预设歌词正文。
        """
        assert uid == "netease:good"
        return self.lyrics

    def fetch_cover(self, url: str) -> bytes:
        """
        返回预设封面字节并记录请求地址。
        """
        self.cover_urls.append(url)
        return self.cover_data

    @contextmanager
    def stream_track(self, uid: str, quality: str = "lossless") -> Iterator[FakeStreamResponse]:
        """
        返回预设音频流。
        """
        assert uid == "netease:good"
        self.stream_calls += 1
        yield FakeStreamResponse(self.data, content_type=f"audio/{self.check_result['ext']}")


@pytest.fixture(autouse=True)
def _isolate_store(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """
    每个用例使用独立的 MusicDock 任务索引目录。
    """
    monkeypatch.setattr(store_module, "get_config_path", lambda: tmp_path)
    monkeypatch.setattr(downloader_module, "_CANCEL_EVENTS", {})


def _install_client(monkeypatch: pytest.MonkeyPatch, client: FakeDownloadClient) -> None:
    """
    让下载模块复用替身客户端，不读取真实站点配置。
    """
    monkeypatch.setattr(downloader_module, "get_cached_client", lambda site_id: client)


def _enclosure(expected_quality: str = "128k") -> str:
    """
    构造候选写入的 MusicDock 内部定位符。
    """
    return f"musicdock://42/netease%3Agood?quality=lossless&expected={expected_quality}"


def test_download_valid_audio_writes_download_dir_and_marks_transferable(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    通过校验的整曲直接写入解析目录，任务列表可被整理链读取。
    """
    client = FakeDownloadClient()
    _install_client(monkeypatch, client)
    module = MusicDockDownloaderModule()

    result = module.download(
        _enclosure(), download_dir=tmp_path, cookie="", download_type="musicdock"
    )

    assert result is not None
    name, task_hash, layout, message = result
    assert name == "MusicDock" and task_hash and layout is None and message == ""
    files = list(tmp_path.glob("*.wav"))
    assert len(files) == 1
    assert files[0].stat().st_size >= len(client.data)
    assert not list(tmp_path.glob("*.part.wav"))

    transferable = module.list_torrents(status=TorrentStatus.TRANSFER)
    assert transferable is not None and len(transferable) == 1
    assert transferable[0].hash == task_hash
    assert transferable[0].path == files[0]
    assert transferable[0].progress == 100
    file_items = module.torrent_files(task_hash)
    assert file_items and file_items[0].name == files[0].name

    module.transfer_completed(task_hash)
    assert module.list_torrents(status=TorrentStatus.TRANSFER) == []
    assert module.list_torrents(hashs=task_hash)[0].state == "transferred"


def test_download_writes_musicdock_lyrics_cover_and_tags(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    下载成功后应落盘 MusicDock 返回的歌词、封面并写入基础标签。
    """
    cover_buffer = io.BytesIO()
    Image.new("RGB", (4, 4), (120, 80, 40)).save(cover_buffer, format="JPEG")
    cover = cover_buffer.getvalue()
    lyrics = "[00:00.00]晴天 - 周杰伦\n[00:01.00]故事的小黄花"
    data = (Path(__file__).parents[2] / "fixtures/audio/silence.flac").read_bytes()
    client = FakeDownloadClient(
        duration=3,
        check_quality="flac",
        check_ext="flac",
        data=data,
        lyrics=lyrics,
        cover_data=cover,
        cover_url="https://img.example/cover.jpg",
    )
    _install_client(monkeypatch, client)
    module = MusicDockDownloaderModule()

    result = module.download(
        _enclosure(expected_quality="flac"), download_dir=tmp_path, cookie="", download_type="musicdock"
    )

    assert result is not None and result[1]
    audio = next(tmp_path.glob("*.flac"))
    assert audio.with_suffix(".lrc").read_text(encoding="utf-8") == lyrics
    assert audio.with_suffix(".jpg").read_bytes() == cover
    assert client.cover_urls == ["https://img.example/cover.jpg"]
    tagged = FLAC(audio)
    assert tagged["title"] == ["晴天"]
    assert tagged["artist"] == ["周杰伦"]
    assert tagged["album"] == ["叶惠美"]
    assert tagged.pictures and bytes(tagged.pictures[0].data) == cover


def test_download_keeps_audio_when_lyrics_and_cover_fail(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    歌词或封面获取失败只记录警告，不能把已经校验通过的音频判为下载失败。
    """
    client = FakeDownloadClient()
    client.track["cover_url"] = "https://img.example/cover.jpg"
    client.get_lyrics = Mock(side_effect=RuntimeError("lyrics unavailable"))  # type: ignore[method-assign]
    client.fetch_cover = Mock(side_effect=RuntimeError("cover unavailable"))  # type: ignore[method-assign]
    _install_client(monkeypatch, client)
    module = MusicDockDownloaderModule()

    result = module.download(
        _enclosure(), download_dir=tmp_path, cookie="", download_type="musicdock"
    )

    assert result is not None and result[1] and result[3] == ""
    assert len(list(tmp_path.glob("*.wav"))) == 1
    assert not list(tmp_path.glob("*.lrc"))
    assert not list(tmp_path.glob("*.jpg"))


def test_download_rejects_quality_below_preflight_before_stream(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    当前预检低于候选显示的音质时直接失败，不写文件也不接受任务。
    """
    client = FakeDownloadClient(check_quality="128k", check_ext="wav")
    _install_client(monkeypatch, client)
    module = MusicDockDownloaderModule()

    result = module.download(
        _enclosure(expected_quality="320k"), download_dir=tmp_path, cookie="", download_type="musicdock"
    )

    assert result is not None and result[1] is None
    assert "音质低于预检" in result[3]
    assert client.stream_calls == 0
    assert not list(tmp_path.glob("*.wav")) and not list(tmp_path.glob("*.part.wav"))
    assert module.list_torrents(status=TorrentStatus.TRANSFER) == []


def test_download_rejects_short_audio_and_removes_part(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    时长明显短于曲目信息的试听片必须判失败并清理残件。
    """
    client = FakeDownloadClient(duration=32, data=_wav_bytes(10), check_quality="128k")
    _install_client(monkeypatch, client)
    module = MusicDockDownloaderModule()

    result = module.download(
        _enclosure(), download_dir=tmp_path, cookie="", download_type="musicdock"
    )

    assert result is not None and result[1] is None
    assert "试听" in result[3] or "时长" in result[3]
    assert client.stream_calls == 1
    assert not list(tmp_path.glob("*.wav")) and not list(tmp_path.glob("*.part.wav"))
    assert module.list_torrents(status=TorrentStatus.TRANSFER) == []


def test_download_rejects_non_audio_content_and_removes_part(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """
    返回 HTML 等非音频内容时音频头校验失败，不进入下载历史。
    """
    data = b"<html><body>not an audio stream</body></html>"
    client = FakeDownloadClient(data=data, check_quality="128k", check_ext="wav")
    _install_client(monkeypatch, client)
    module = MusicDockDownloaderModule()

    result = module.download(
        _enclosure(), download_dir=tmp_path, cookie="", download_type="musicdock"
    )

    assert result is not None and result[1] is None
    assert "音频头" in result[3]
    assert not list(tmp_path.glob("*.wav")) and not list(tmp_path.glob("*.part.wav"))


def test_download_returns_none_for_other_download_types(tmp_path: Path) -> None:
    """
    其他下载类型由各自下载器处理，MusicDock 不抢占。
    """
    assert MusicDockDownloaderModule().download(
        _enclosure(), download_dir=tmp_path, cookie="", download_type="netdisk"
    ) is None


def test_downloader_runs_before_pt_downloaders() -> None:
    """
    直接下载器必须与 Netdisk 同优先级，不能被 qbittorrent 的失败结果短路。
    """
    assert MusicDockDownloaderModule.get_priority() == 0


def test_remove_torrents_declines_foreign_or_unowned_hash() -> None:
    """
    别的下载器任务与不存在的任务必须返回 None，让派发器继续问后续下载器。
    """
    module = MusicDockDownloaderModule()

    assert module.remove_torrents("foreign-hash", downloader="网盘下载器") is None
    assert module.remove_torrents("foreign-hash") is None
    assert module.remove_torrents("missing-own-hash", downloader="MusicDock") is False


def test_remove_torrents_keeps_deleting_own_task(tmp_path: Path) -> None:
    """
    本模块自己的任务仍要删除记录与已完成音频，不能被“一律返回 None”的修法弄丢。
    """
    module = MusicDockDownloaderModule()
    audio = tmp_path / "own.wav"
    audio.write_bytes(b"audio")
    store_module.upsert_task({
        "hash": "own-hash",
        "name": audio.name,
        "path": str(audio),
        "state": "completed",
    })

    assert module.remove_torrents("own-hash", delete_file=True, downloader="MusicDock") is True
    assert not audio.exists()
    assert store_module.get_task("own-hash") is None
