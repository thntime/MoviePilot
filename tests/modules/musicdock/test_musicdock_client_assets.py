"""
验证 MusicDock 客户端读取歌词与下载封面的边界。
"""

from contextlib import contextmanager
from typing import Iterator
from unittest.mock import Mock

import pytest

import app.adapters.musicdock.client as client_module
from app.adapters.musicdock.client import MusicDockClient


class _FakeResponse:
    """
    提供图片下载需要的最小响应字段。
    """

    def __init__(self, data: bytes, status_code: int = 200) -> None:
        self.data = data
        self.status_code = status_code

    def iter_content(self, chunk_size: int = 32 * 1024) -> Iterator[bytes]:
        """
        按块返回图片字节。
        """
        for start in range(0, len(self.data), chunk_size):
            yield self.data[start:start + chunk_size]


class _FakeRequestUtils:
    """
    记录封面请求地址并回放指定响应。
    """

    def __init__(self, response: _FakeResponse) -> None:
        self.response = response
        self.urls: list[str] = []

    @contextmanager
    def get_stream(self, url: str) -> Iterator[_FakeResponse]:
        """
        回放图片响应。
        """
        self.urls.append(url)
        yield self.response


def test_client_get_lyrics_reads_lrc_and_encodes_uid() -> None:
    """
    歌词接口返回 LRC 正文，uid 中的冒号必须按路径编码。
    """
    client = object.__new__(MusicDockClient)
    client._request_json = Mock(return_value={"lyrics": {"lrc": "[00:01.00]测试"}})

    assert client.get_lyrics("netease:1") == "[00:01.00]测试"
    client._request_json.assert_called_once_with("GET", "/api/lyrics/netease%3A1")


def test_client_fetch_cover_accepts_image_bytes(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    合法 JPEG 封面应原样返回，并请求曲目提供的封面 URL。
    """
    data = b"\xff\xd8\xff\xe0" + b"\x00" * 16
    http = _FakeRequestUtils(_FakeResponse(data))
    monkeypatch.setattr(client_module, "RequestUtils", lambda **_kwargs: http)
    client = object.__new__(MusicDockClient)

    assert client.fetch_cover("https://img.example/cover.jpg") == data
    assert http.urls == ["https://img.example/cover.jpg"]


def test_client_fetch_cover_rejects_html_and_oversize(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    非图片响应与超过上限的封面都必须丢弃，不能写入歌曲目录。
    """
    client = object.__new__(MusicDockClient)
    monkeypatch.setattr(
        client_module,
        "RequestUtils",
        lambda **_kwargs: _FakeRequestUtils(_FakeResponse(b"<html>not an image</html>")),
    )
    assert client.fetch_cover("https://img.example/cover.jpg") == b""

    monkeypatch.setattr(client_module, "_COVER_MAX_BYTES", 8)
    monkeypatch.setattr(
        client_module,
        "RequestUtils",
        lambda **_kwargs: _FakeRequestUtils(_FakeResponse(b"\xff\xd8\xff\xe0" + b"\x00" * 20)),
    )
    assert client.fetch_cover("https://img.example/cover.jpg") == b""
