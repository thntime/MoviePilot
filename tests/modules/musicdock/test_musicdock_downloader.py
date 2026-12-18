"""
验证 MusicDock 整曲下载、质量门槛、失败清理和任务状态流转。
"""

from __future__ import annotations

import io
import wave
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

import pytest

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
    ) -> None:
        self.track = {
            "uid": "netease:good",
            "title": "晴天",
            "artists": ["周杰伦"],
            "artist_text": "周杰伦",
            "album": "叶惠美",
            "duration": duration,
        }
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
    assert files[0].stat().st_size == len(client.data)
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
