"""
验证 MusicDock 客户端的登录、请求重试、流式下载和站点缓存边界。
"""

from contextlib import contextmanager
from typing import Any, Iterator

import pytest

import app.adapters.musicdock.client as client_module
from app.adapters.musicdock.client import (
    MusicDockClient,
    MusicDockError,
    _site_id,
    _site_key,
    clear_clients,
    get_cached_client,
    get_client,
)


class _FakeResponse:
    """提供客户端需要的最小 HTTP 响应字段。"""

    def __init__(
        self,
        status_code: int = 200,
        payload: Any = None,
        *,
        json_error: Exception | None = None,
        data: bytes = b"",
    ) -> None:
        self.status_code = status_code
        self._payload = payload
        self._json_error = json_error
        self.data = data
        self.closed = False

    def json(self) -> Any:
        """返回预设 JSON 或抛出解析错误。"""
        if self._json_error is not None:
            raise self._json_error
        return self._payload

    def close(self) -> None:
        """记录响应已关闭。"""
        self.closed = True

    def iter_content(self, chunk_size: int = 32 * 1024) -> Iterator[bytes]:
        """按块返回流数据。"""
        for start in range(0, len(self.data), chunk_size):
            yield self.data[start:start + chunk_size]


class _FakeHttp:
    """按调用顺序回放预设响应，并记录请求参数。"""

    def __init__(self, responses: list[Any] | None = None) -> None:
        self.responses = list(responses or [])
        self.calls: list[tuple[str, Any]] = []
        self.closed = False
        self.stream_error: Exception | None = None

    def _next(self, kind: str, url: str) -> Any:
        if not self.responses:
            raise AssertionError(f"没有为 {kind} {url} 准备响应")
        return self.responses.pop(0)

    def post_res(self, url: str, **kwargs: Any) -> Any:
        """回放 POST JSON 响应。"""
        self.calls.append(("post", kwargs))
        return self._next("post", url)

    def get_res(self, url: str, **kwargs: Any) -> Any:
        """回放 GET JSON 响应。"""
        self.calls.append(("get", kwargs))
        return self._next("get", url)

    @contextmanager
    def get_stream(self, url: str, **kwargs: Any) -> Iterator[Any]:
        """回放流式响应，或按测试要求抛出异常。"""
        if self.stream_error is not None:
            raise self.stream_error
        self.calls.append(("stream", kwargs))
        yield self._next("stream", url)

    def close(self) -> None:
        """记录连接池已关闭。"""
        self.closed = True


def _make_client(
    monkeypatch: pytest.MonkeyPatch,
    responses: list[Any] | None = None,
    *,
    username: str = "user",
    password: str = "pass",
) -> tuple[MusicDockClient, _FakeHttp]:
    """构造带假 HTTP 的客户端。"""
    http = _FakeHttp(responses)
    monkeypatch.setattr(client_module, "RequestUtils", lambda **_kwargs: http)
    return MusicDockClient(" https://md.example/ ", username, password, 30), http


def test_client_constructor_normalizes_and_closes(monkeypatch: pytest.MonkeyPatch) -> None:
    """站点地址与用户名去空白，超时至少一秒，close 释放连接池。"""
    client, http = _make_client(monkeypatch)
    assert client.base_url == "https://md.example"
    assert client.username == "user"
    assert client.timeout == 30
    assert client._logged_in is False
    client.close()
    assert http.closed is True


def test_error_message_extracts_detail_or_status() -> None:
    """错误响应优先取 detail，非 JSON 时回退状态码。"""
    assert MusicDockClient._error_message(_FakeResponse(500, {"detail": " 服务异常 "})) == "服务异常"
    assert MusicDockClient._error_message(
        _FakeResponse(502, json_error=ValueError("not json"))
    ) == "HTTP 502"


def test_login_validation_and_responses(monkeypatch: pytest.MonkeyPatch) -> None:
    """登录覆盖缺少凭据、连接失败、认证失败、服务端错误与成功。"""
    client, http = _make_client(monkeypatch, username="", password="")
    with pytest.raises(MusicDockError, match="未配置用户名或密码"):
        client.login()

    client, http = _make_client(monkeypatch, [None])
    with pytest.raises(MusicDockError, match="连接失败"):
        client.login()

    client, http = _make_client(monkeypatch, [_FakeResponse(401)])
    with pytest.raises(MusicDockError, match="用户名或密码错误"):
        client.login()
    assert http.responses == []

    client, http = _make_client(monkeypatch, [_FakeResponse(500, {"detail": "服务异常"})])
    with pytest.raises(MusicDockError, match="服务异常"):
        client.login()

    success = _FakeResponse(200)
    client, http = _make_client(monkeypatch, [success])
    client.login()
    assert client._logged_in is True
    assert success.closed is True


def test_request_json_success_and_retry(monkeypatch: pytest.MonkeyPatch) -> None:
    """GET/POST 成功、401 自动重新登录并重试一次。"""
    client, http = _make_client(monkeypatch, [_FakeResponse(200, {"ok": 1})])
    client._logged_in = True
    assert client.search("周杰伦", 0) == {"ok": 1}
    assert http.calls[-1][0] == "get"
    assert http.calls[-1][1]["params"] == {"q": "周杰伦", "limit": 30}

    client, http = _make_client(monkeypatch, [_FakeResponse(200, {"ok": 2})])
    client._logged_in = True
    assert client._request_json("POST", "/api/x", json_body={"a": 1}) == {"ok": 2}
    assert http.calls[-1][0] == "post"

    client, http = _make_client(
        monkeypatch,
        [_FakeResponse(401), _FakeResponse(200), _FakeResponse(200, {"ok": 3})],
    )
    client._logged_in = True
    assert client._request_json("GET", "/api/x") == {"ok": 3}
    assert [call[0] for call in http.calls] == ["get", "post", "get"]


def test_request_json_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    """网络失败、状态错误、非 JSON 与错误结构都转为 MusicDockError。"""
    for response, match in [
        (None, "连接失败"),
        (_FakeResponse(500, {"detail": "服务异常"}), "服务异常"),
        (_FakeResponse(200, json_error=ValueError("bad")), "无法解析"),
        (_FakeResponse(200, []), "数据格式不正确"),
    ]:
        client, _http = _make_client(monkeypatch, [response])
        client._logged_in = True
        with pytest.raises(MusicDockError, match=match):
            client._request_json("GET", "/api/x")


def test_check_chunks_and_filters_results(monkeypatch: pytest.MonkeyPatch) -> None:
    """预检按 50 首分批并过滤非对象结果。"""
    client, http = _make_client(
        monkeypatch,
        [
            _FakeResponse(200, {"results": [{"uid": "a"}, "bad"]}),
            _FakeResponse(200, {"results": [{"uid": "b"}]}),
        ],
    )
    client._logged_in = True
    uids = [f"u{i}" for i in range(51)]
    assert client.check(uids) == [{"uid": "a"}, {"uid": "b"}]
    assert len([call for call in http.calls if call[0] == "post"]) == 2


def test_track_and_lyrics_edge_cases(monkeypatch: pytest.MonkeyPatch) -> None:
    """曲目结构不完整报错，歌词结构不完整返回空串。"""
    client, _http = _make_client(monkeypatch, [_FakeResponse(200, {"track": {"uid": "x"}})])
    client._logged_in = True
    assert client.get_track("netease:1") == {"uid": "x"}

    client, _http = _make_client(monkeypatch, [_FakeResponse(200, {})])
    client._logged_in = True
    with pytest.raises(MusicDockError, match="曲目信息不完整"):
        client.get_track("netease:1")

    client, _http = _make_client(monkeypatch, [_FakeResponse(200, {"lyrics": "bad"})])
    client._logged_in = True
    assert client.get_lyrics("netease:1") == ""


def test_stream_track_retry_and_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    """流式下载支持 401 重试、空响应与状态错误。"""
    client, http = _make_client(
        monkeypatch,
        [_FakeResponse(401), _FakeResponse(200), _FakeResponse(200, data=b"abc")],
    )
    client._logged_in = True
    with client.stream_track("netease:1") as response:
        assert b"".join(response.iter_content()) == b"abc"
    assert [call[0] for call in http.calls] == ["stream", "post", "stream"]

    client, _http = _make_client(monkeypatch, [None])
    client._logged_in = True
    with pytest.raises(MusicDockError, match="下载连接失败"):
        with client.stream_track("netease:1"):
            pass

    client, _http = _make_client(monkeypatch, [_FakeResponse(500, {"detail": "服务异常"})])
    client._logged_in = True
    with pytest.raises(MusicDockError, match="服务异常"):
        with client.stream_track("netease:1"):
            pass


def test_fetch_cover_rejects_bad_urls_and_exceptions(monkeypatch: pytest.MonkeyPatch) -> None:
    """非法 URL、错误状态与网络异常都返回空封面。"""
    client, http = _make_client(monkeypatch)
    assert client.fetch_cover("ftp://example.com/cover.jpg") == b""
    assert http.calls == []

    http.responses = [_FakeResponse(404)]
    assert client.fetch_cover("https://example.com/cover.jpg") == b""

    http.stream_error = RuntimeError("network down")
    assert client.fetch_cover("https://example.com/cover.jpg") == b""


def test_site_helpers_and_client_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    """站点标识解析、配置变化重建客户端与清理缓存。"""
    assert _site_id({}) is None
    assert _site_id({"id": "bad"}) is None
    assert _site_id({"id": 0}) is None
    assert _site_id({"id": "7"}) == 7
    assert _site_key({"url": "https://md.example/", "username": "u", "password": "p"}) == (
        "https://md.example", "u", "p", 90,
    )

    clear_clients()
    with pytest.raises(MusicDockError, match="缺少标识"):
        get_client({})
    with pytest.raises(MusicDockError, match="缺少地址"):
        get_client({"id": 1, "username": "u", "password": "p"})
    with pytest.raises(MusicDockError, match="缺少用户名或密码"):
        get_client({"id": 1, "url": "https://md.example", "username": "u"})

    http = _FakeHttp()
    monkeypatch.setattr(client_module, "RequestUtils", lambda **_kwargs: http)
    site = {"id": 1, "url": "https://md.example", "username": "u", "password": "p"}
    first = get_client(site)
    assert get_client(dict(site)) is first
    assert get_cached_client(1) is first
    assert get_cached_client(999) is None

    changed = get_client({**site, "password": "new"})
    assert changed is not first
    clear_clients()
