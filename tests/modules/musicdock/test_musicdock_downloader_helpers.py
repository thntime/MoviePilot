"""
验证 MusicDock 下载器的文件名、音频魔数、预检和状态归一化边界。
"""

from types import SimpleNamespace

import pytest

import app.modules.musicdock_downloader as downloader_module
from app.schemas.types import TorrentQueryStatus


def test_cover_extension_detects_png_webp_and_unknown() -> None:
    """封面魔数识别 PNG、WEBP，未知格式返回空扩展名。"""
    assert downloader_module._cover_extension(b"\x89PNG\r\n\x1a\nrest") == "png"
    assert downloader_module._cover_extension(b"RIFF\x00\x00\x00\x00WEBPrest") == "webp"
    assert downloader_module._cover_extension(b"<html>") == ""


def test_parse_enclosure_rejects_invalid_and_parses_valid() -> None:
    """非 musicdock 协议、非法站点和缺字段返回 None，合法定位符解码 uid。"""
    assert downloader_module._parse_enclosure("https://example.com/x") is None
    assert downloader_module._parse_enclosure("musicdock:abc/uid?expected=lossless") is None
    assert downloader_module._parse_enclosure("musicdock://abc/uid?expected=lossless") is None
    assert downloader_module._parse_enclosure("musicdock://0/uid?expected=lossless") is None
    assert downloader_module._parse_enclosure("musicdock://1/uid") is None
    assert downloader_module._parse_enclosure("musicdock://1/uid?expected=FLAC") == {
        "site_id": 1,
        "uid": "uid",
        "expected_quality": "flac",
    }
    assert downloader_module._parse_enclosure("musicdock://12/netease%3A1?expected=FLAC") == {
        "site_id": 12,
        "uid": "netease:1",
        "expected_quality": "flac",
    }


def test_safe_filename_truncates_long_names() -> None:
    """过长文件名截断到 150 字符并保留扩展名。"""
    filename = downloader_module._safe_filename("a" * 200, "b" * 200, "FLAC", "flac")
    assert filename.endswith(".flac")
    assert len(filename[:-5]) <= 150


def test_unique_path_avoids_existing_and_part(tmp_path) -> None:
    """最终文件与 .part 文件都被占用时递增序号。"""
    (tmp_path / "song.flac").write_bytes(b"x")
    (tmp_path / "song (2).part.flac").write_bytes(b"x")
    assert downloader_module._unique_path(tmp_path, "song.flac").name == "song (3).flac"


def test_magic_ok_supports_audio_containers(tmp_path) -> None:
    """各音频容器的合法魔数通过，损坏头、未知扩展名与缺失文件不通过。"""
    cases = {
        "flac": b"fLaC" + b"\x00" * 12,
        "mp3": b"\xff\xe0" + b"\x00" * 14,
        "wav": b"RIFF\x00\x00\x00\x00WAVE" + b"\x00" * 4,
        "aiff": b"FORM\x00\x00\x00\x00AIFF" + b"\x00" * 4,
        "ogg": b"OggS" + b"\x00" * 12,
        "m4a": b"\x00\x00\x00\x18ftypM4A " + b"\x00" * 4,
        "aac": b"\xff\xf1" + b"\x00" * 14,
        "ape": b"MAC " + b"\x00" * 12,
        "dsf": b"DSD " + b"\x00" * 12,
        "dff": b"FRM8" + b"\x00" * 12,
        "wma": b"\x30\x26\xb2\x75\x8e\x66\xcf\x11" + b"\x00" * 8,
    }
    for ext, head in cases.items():
        path = tmp_path / f"ok.{ext}"
        path.write_bytes(head)
        assert downloader_module._magic_ok(path, ext) is True

    bad = tmp_path / "bad.wav"
    bad.write_bytes(b"not audio" + b"\x00" * 8)
    assert downloader_module._magic_ok(bad, "wav") is False
    assert downloader_module._magic_ok(bad, "unknown") is False
    assert downloader_module._magic_ok(tmp_path / "missing.wav", "wav") is False


def test_actual_quality_rank_reads_lossless_and_bitrate() -> None:
    """真实音质按无损标记或码率归档。"""
    assert downloader_module._actual_quality_rank(None) == 0
    assert downloader_module._actual_quality_rank(SimpleNamespace(audio_lossless=True)) == 4
    assert downloader_module._actual_quality_rank(SimpleNamespace(bitrate="bad")) == 0
    assert downloader_module._actual_quality_rank(SimpleNamespace(bitrate=300_000)) == 3
    assert downloader_module._actual_quality_rank(SimpleNamespace(bitrate=192_000)) == 2
    assert downloader_module._actual_quality_rank(SimpleNamespace(bitrate=128_000)) == 1
    assert downloader_module._actual_quality_rank(SimpleNamespace(bitrate=0)) == 0


def test_validate_download_rejects_bad_files(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """空文件、大小不符、坏魔数、坏元数据、过短与低音质都返回原因。"""
    missing = tmp_path / "missing.wav"
    assert downloader_module._validate_download(
        missing, ext="wav", expected_duration=30, expected_rank=0, expected_size=0,
    ) == "MusicDock 下载为空文件"

    path = tmp_path / "song.wav"
    path.write_bytes(b"RIFF\x00\x00\x00\x00WAVE" + b"\x00" * 16)
    assert "文件大小" in downloader_module._validate_download(
        path, ext="wav", expected_duration=30, expected_rank=0, expected_size=999,
    )

    bad = tmp_path / "bad.wav"
    bad.write_bytes(b"<html>not audio</html>")
    assert "音频头校验失败" in downloader_module._validate_download(
        bad, ext="wav", expected_duration=30, expected_rank=0, expected_size=0,
    )

    def raise_read(_path):
        raise RuntimeError("损坏")

    monkeypatch.setattr(downloader_module.AudioMetadataHelper, "read_tags", raise_read)
    assert "音频解析失败" in downloader_module._validate_download(
        path, ext="wav", expected_duration=30, expected_rank=0, expected_size=0,
    )

    monkeypatch.setattr(downloader_module.AudioMetadataHelper, "read_tags", lambda _path: None)
    assert downloader_module._validate_download(
        path, ext="wav", expected_duration=30, expected_rank=0, expected_size=0,
    ) == "无法读取音频元数据"

    monkeypatch.setattr(
        downloader_module.AudioMetadataHelper,
        "read_tags",
        lambda _path: SimpleNamespace(duration="bad", audio_lossless=True, bitrate=0),
    )
    assert downloader_module._validate_download(
        path, ext="wav", expected_duration=30, expected_rank=0, expected_size=0,
    ) == "无法读取真实音频时长"

    monkeypatch.setattr(
        downloader_module.AudioMetadataHelper,
        "read_tags",
        lambda _path: SimpleNamespace(duration=5, audio_lossless=True, bitrate=0),
    )
    assert "短于完整曲目" in downloader_module._validate_download(
        path, ext="wav", expected_duration=60, expected_rank=0, expected_size=0,
    )

    monkeypatch.setattr(
        downloader_module.AudioMetadataHelper,
        "read_tags",
        lambda _path: SimpleNamespace(duration=40, audio_lossless=True, bitrate=0),
    )
    assert "音频码率异常" in downloader_module._validate_download(
        path, ext="wav", expected_duration=60, expected_rank=0, expected_size=0,
    )

    monkeypatch.setattr(
        downloader_module.AudioMetadataHelper,
        "read_tags",
        lambda _path: SimpleNamespace(duration=2, audio_lossless=True, bitrate=0),
    )
    assert "与预期" in downloader_module._validate_download(
        path, ext="wav", expected_duration=10, expected_rank=0, expected_size=0,
    )

    path.write_bytes(b"RIFF\x00\x00\x00\x00WAVE" + b"\x00" * 400_000)
    monkeypatch.setattr(
        downloader_module.AudioMetadataHelper,
        "read_tags",
        lambda _path: SimpleNamespace(duration=60, audio_lossless=False, bitrate=128_000),
    )
    assert downloader_module._validate_download(
        path, ext="wav", expected_duration=30, expected_rank=3, expected_size=0,
    ) == "实际音质低于预检，已丢弃"

    monkeypatch.setattr(
        downloader_module.AudioMetadataHelper,
        "read_tags",
        lambda _path: SimpleNamespace(duration=60, audio_lossless=True, bitrate=0),
    )
    assert downloader_module._validate_download(
        path, ext="wav", expected_duration=30, expected_rank=4, expected_size=0,
    ) is None


def test_status_and_number_normalization() -> None:
    """历史中文状态、枚举与非法数值都按约定归一。"""
    assert downloader_module._normalize_status(None) is TorrentQueryStatus.ALL
    assert downloader_module._normalize_status("可转移") is TorrentQueryStatus.TRANSFER
    assert downloader_module._normalize_status("downloading") is TorrentQueryStatus.DOWNLOADING
    assert downloader_module._normalize_status("seeding") is TorrentQueryStatus.COMPLETED
    assert downloader_module._normalize_status("暂停") is TorrentQueryStatus.PAUSED
    assert downloader_module._normalize_status("unknown") is TorrentQueryStatus.ALL
    assert downloader_module._to_float("bad") == 0.0
    assert downloader_module._to_float("2.5") == 2.5
    assert downloader_module._to_int("bad") == 0
    assert downloader_module._to_int("3") == 3
