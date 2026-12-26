"""
验证通用分片下载引擎的规划、续传、校验、多源轮换与直链刷新。
"""

import contextlib
import errno
import hashlib
import json
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import pytest

from app.domain.netdisk import DirectLink
from app.modules.netdisk import engine


class FakeStreamResponse:
    """
    模拟 206 流式响应。
    """

    def __init__(self, data: bytes, status_code: int = 206, content_range: str = "",
                 content_type: str = "video/mp4",
                 content_length: Optional[int] = None) -> None:
        """
        保存响应体与头部。
        """
        self._data = data
        self.status_code = status_code
        self.headers = {
            "Content-Range": content_range,
            "Content-Type": content_type,
        }
        if content_length is not None:
            self.headers["Content-Length"] = str(content_length)
        self.closed = False

    def iter_content(self, chunk_size: int = 8192):
        """
        按块返回响应体。
        """
        for start in range(0, len(self._data), chunk_size):
            yield self._data[start:start + chunk_size]

    def close(self) -> None:
        """
        标记响应已关闭。
        """
        self.closed = True


class FakeHttp:
    """
    按 Range 头返回对应字节的假网络适配器。

    ``status_by_url`` 可为特定地址指定状态码，用于模拟直链过期。
    """

    def __init__(self, payload: bytes, status_code: int = 206,
                 content_type: str = "video/mp4",
                 status_by_url: Optional[Dict[str, int]] = None,
                 truncate_first_full: int = 0,
                 fail_status: int = 0, fail_times: int = 0,
                 content_length: Optional[int] = None) -> None:
        """
        保存完整内容与响应行为。

        :param truncate_first_full: 首次 200 整文件响应只返回前 N 字节，模拟 CDN 提前断开；
                                    之后的 Range 请求按 206 正常返回。
        """
        self.payload = payload
        self.status_code = status_code
        self.content_type = content_type
        self.status_by_url = dict(status_by_url or {})
        self.calls: List[Dict[str, Any]] = []
        self._truncate = truncate_first_full
        self._fail_status = fail_status
        self._fail_times = fail_times
        self._content_length = content_length

    def get_stream(self, url: str, headers: Optional[Dict[str, str]] = None, **_: Any):
        """
        返回按 Range 截取的响应上下文。
        """
        headers = dict(headers or {})
        range_header = str(headers.get("Range") or "")
        self.calls.append({"url": url, "headers": headers, "range": range_header})
        if self._fail_times > 0:
            self._fail_times -= 1
            status = self._fail_status
            data = b""
            content_range = ""

            class _FailCtx:
                """返回失败状态的上下文。"""

                def __enter__(self_inner):
                    """返回响应对象。"""
                    return FakeStreamResponse(data, status, content_range, "video/mp4")

                def __exit__(self_inner, *args):
                    """结束时不做额外处理。"""
                    return False

            return _FailCtx()
        status = self.status_by_url.get(url, self.status_code)
        if status == 200 and self._truncate:
            data = self.payload[:self._truncate]
            self._truncate = 0
            content_range = ""
        elif status == 200 and range_header:
            start_text, end_text = range_header.replace("bytes=", "").split("-")
            start = int(start_text)
            end = int(end_text) if end_text else len(self.payload) - 1
            data = self.payload[start:end + 1]
            status = 206
            content_range = f"bytes {start}-{end}/{len(self.payload)}"
        elif status == 200:
            data = self.payload
            content_range = ""
        elif status in (401, 403, 412):
            data = b"<html>expired</html>"
            content_range = ""
        else:
            start_text, end_text = range_header.replace("bytes=", "").split("-")
            start, end = int(start_text), int(end_text)
            data = self.payload[start:end + 1]
            content_range = f"bytes {start}-{end}/{len(self.payload)}"

        class _Ctx:
            """最小上下文管理器。"""

            def __enter__(self_inner):
                """返回响应对象。"""
                return FakeStreamResponse(
                    data, status, content_range, self.content_type,
                    content_length=self._content_length,
                )

            def __exit__(self_inner, *args):
                """结束时不做额外处理。"""
                return False

        return _Ctx()

    @property
    def urls(self) -> List[str]:
        """
        按调用顺序返回请求地址。
        """
        return [call["url"] for call in self.calls]


class _HungFallbackResponse:
    """
    模拟单流回退中不返回任何字节、只有 close 才能唤醒的响应。
    """

    status_code = 200
    headers = {"Content-Type": "video/mp4"}

    def __init__(self, closed: threading.Event) -> None:
        """保存共享的关闭事件。"""
        self._closed = closed

    def iter_content(self, chunk_size: int = 8192):
        """阻塞到连接被关闭，再抛错模拟 requests 的中断行为。"""
        self._closed.wait(5.0)
        raise RuntimeError("连接已关闭")

    def close(self) -> None:
        """关闭连接并唤醒阻塞的读取。"""
        self._closed.set()


class _RangeFailsHungSingleStreamHttp:
    """
    Range 分片全部 503；不带 Range 的单流回退挂死等待 close。
    """

    def __init__(self) -> None:
        """初始化关闭事件与单流请求事件。"""
        self.closed = threading.Event()
        self.requested = threading.Event()
        self.calls = 0

    def get_stream(self, url: str, headers: Optional[Dict[str, str]] = None, **_: Any):
        """按是否带 Range 返回快速 503 或挂死的单流响应。"""
        del url
        self.calls += 1
        if str((headers or {}).get("Range") or ""):
            return contextlib.nullcontext(
                FakeStreamResponse(b"", 503, "", "video/mp4")
            )
        self.requested.set()
        return contextlib.nullcontext(_HungFallbackResponse(self.closed))


def install_http(monkeypatch: pytest.MonkeyPatch, http: FakeHttp) -> None:
    """
    用假网络适配器替换引擎内的 RequestUtils。
    """
    monkeypatch.setattr(engine, "RequestUtils", lambda **kwargs: http)


def _links(*urls: str) -> List[DirectLink]:
    """
    构造带独立请求头的直链集合。
    """
    return [
        DirectLink(url=url, headers={"Cookie": f"cookie-{index}"})
        for index, url in enumerate(urls)
    ]


def test_plan_chunk_count_follows_formula() -> None:
    """
    片数按大小档位、线程数与单片下限共同决定，小文件不分片。
    """
    assert engine.plan_chunk_count(4 * 1024 * 1024, 16) == 1
    assert engine.plan_chunk_count(40 * 1024 * 1024, 2) == 16
    assert engine.plan_chunk_count(40 * 1024 * 1024, 16) == 128
    assert engine.plan_chunk_count(600 * 1024 * 1024, 16) == 128
    assert engine.plan_chunk_count(200 * 1024 * 1024 * 1024, 512) == 512


def test_plan_chunks_covers_main_pool_contiguously() -> None:
    """
    主池区间必须连续且覆盖约 70% 字节。
    """
    total = 100 * 1024 * 1024
    chunks = engine.plan_chunks(total, 16)
    assert chunks[0][0] == 0
    for previous, current in zip(chunks, chunks[1:]):
        assert current[0] == previous[1] + 1
    assert chunks[-1][1] < total
    assert chunks[-1][1] >= int(total * engine.MAIN_POOL_RATIO) - engine.MIN_CHUNK_SIZE


def test_inflight_limit_follows_memory_budget() -> None:
    """
    全局在飞上限随可用内存与读缓冲推导，并夹在固定区间内。
    """
    assert engine.inflight_limit(2 * 1024**3, 64 * 1024) == 4096
    assert engine.inflight_limit(64 * 1024**2, 64 * 1024) == 512
    assert engine.inflight_limit(1 * 1024**3, 64 * 1024) >= 64 * 32


def test_download_writes_full_content(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """
    分片下载应写出与源一致的完整文件，并清理计划文件。
    """
    payload = bytes(range(256)) * 4096  # 1MB
    http = FakeHttp(payload)
    install_http(monkeypatch, http)
    target = tmp_path / "video.mp4"

    downloader = engine.ChunkedDownloader(target, len(payload), _links("https://cdn/file"), threads=4)
    downloader.run(lambda refresh=False: _links("https://cdn/file"))

    assert target.read_bytes() == payload
    assert not downloader.plan_path.exists()
    assert all(call["range"].startswith("bytes=") for call in http.calls)


def test_download_requests_bypass_proxy(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """
    网盘 CDN 直链必须显式直连，不能被宿主的 HTTP_PROXY/HTTPS_PROXY 接管。
    """
    payload = bytes(range(256)) * 4096  # 1MB
    http = FakeHttp(payload)
    seen: List[Dict[str, Any]] = []

    def fake_request_utils(**kwargs: Any) -> FakeHttp:
        """记录构造参数并返回假网络适配器。"""
        seen.append(kwargs)
        return http

    monkeypatch.setattr(engine, "RequestUtils", fake_request_utils)
    target = tmp_path / "video.mp4"

    downloader = engine.ChunkedDownloader(target, len(payload), _links("https://cdn/file"), threads=2)
    downloader.run(lambda refresh=False: _links("https://cdn/file"))

    assert seen
    assert all(call.get("proxies") == {"http": "", "https": ""} for call in seen)


def test_multi_source_rotates_links_and_headers(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """
    多源模式下分片按序号轮换直链，每片使用所属源的请求头。
    """
    payload = b"m" * (6 * 1024 * 1024)
    http = FakeHttp(payload)
    install_http(monkeypatch, http)
    links = _links("https://cdn/a", "https://cdn/b")

    engine.ChunkedDownloader(tmp_path / "video.mp4", len(payload), links, threads=4).run(
        lambda refresh=False: links
    )

    assert set(http.urls) == {"https://cdn/a", "https://cdn/b"}
    for call in http.calls:
        expected = "cookie-0" if call["url"].endswith("/a") else "cookie-1"
        assert call["headers"]["Cookie"] == expected


def test_link_expired_refreshes_and_continues(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """
    直链过期时刷新取链，并用新直链继续未完成分片。
    """
    payload = b"r" * (2 * 1024 * 1024)
    old_url, new_url = "https://cdn/old", "https://cdn/new"
    http = FakeHttp(payload, status_by_url={old_url: 403})
    install_http(monkeypatch, http)
    refreshes: List[bool] = []

    def provider(refresh: bool = False):
        """首次返回旧直链，刷新后返回新直链。"""
        refreshes.append(bool(refresh))
        return _links(new_url) if refresh else _links(old_url)

    downloader = engine.ChunkedDownloader(
        tmp_path / "video.mp4", len(payload), _links(old_url), threads=1,
        refresh_seconds=0,
    )
    downloader.run(provider)

    assert target_bytes(tmp_path / "video.mp4") == payload
    assert True in refreshes
    assert new_url in http.urls


def target_bytes(path: Path) -> bytes:
    """
    读取目标文件内容。
    """
    return path.read_bytes()


def test_download_resumes_from_plan(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """
    已有计划与部分数据时只补缺失区间。
    """
    payload = b"abcdefghij" * 1000
    http = FakeHttp(payload)
    install_http(monkeypatch, http)
    target = tmp_path / "video.mp4"
    target.write_bytes(payload)
    digest = hashlib.sha256(payload).hexdigest()
    plan = {"total": len(payload), "chunks": 1, "done": [[0, len(payload) - 1, digest]]}
    target.with_suffix(target.suffix + ".plan.json").write_text(json.dumps(plan), encoding="utf-8")

    downloader = engine.ChunkedDownloader(target, len(payload), _links("https://cdn/file"), threads=2)
    downloader.run(lambda refresh=False: _links("https://cdn/file"))

    # 计划标记为全部完成时不再发起任何 Range 请求。
    assert http.calls == []


def test_range_ignored_falls_back_to_single_stream(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """
    服务端忽略 Range 返回 200 时整任务回退单流，文件内容仍正确。
    """
    payload = b"x" * (6 * 1024 * 1024)
    install_http(monkeypatch, FakeHttp(payload, status_code=200))
    target = tmp_path / "video.mp4"

    engine.ChunkedDownloader(target, len(payload), _links("https://cdn/file"), threads=2).run(
        lambda refresh=False: _links("https://cdn/file")
    )

    assert target.read_bytes() == payload


def test_fallback_single_stream_success_marks_full_coverage(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """
    分片与补缺都失败后单流回退成功，必须重建完整覆盖账本并写出正确文件。
    """
    payload = bytes(range(256)) * (24 * 1024)  # 6MB，主池覆盖约 70%
    http = FakeHttp(payload, status_code=200)
    range_attempts: List[str] = []

    def range_fails_but_single_stream_works(
        url: str, headers: Optional[Dict[str, str]] = None, **kwargs: Any,
    ):
        """Range 请求全部 503；不带 Range 的整文件请求返回完整视频。"""
        if str((headers or {}).get("Range") or ""):
            range_attempts.append(str(headers["Range"]))
            return contextlib.nullcontext(
                FakeStreamResponse(b"", 503, "", "video/mp4")
            )
        return FakeHttp.get_stream(http, url, headers, **kwargs)

    monkeypatch.setattr(http, "get_stream", range_fails_but_single_stream_works)
    install_http(monkeypatch, http)
    monkeypatch.setattr(engine.time, "sleep", lambda *_: None)
    target = tmp_path / "fallback-success.mp4"
    downloader = engine.ChunkedDownloader(
        target, len(payload), _links("https://cdn/file"), threads=1,
        retries=1, refresh_seconds=0,
    )

    downloader.run(lambda refresh=False: _links("https://cdn/file"))

    assert range_attempts
    assert target.read_bytes() == payload
    assert downloader.done_path.exists()
    assert not downloader.plan_path.exists()
    assert downloader._covered_end() == len(payload)  # pylint: disable=protected-access


def test_fallback_single_stream_failure_keeps_error(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """
    单流回退自身失败时仍须抛 DownloadError，不能把残缺文件当成功。
    """
    payload = b"f" * (6 * 1024 * 1024)
    http = FakeHttp(payload, fail_status=503, fail_times=100)
    install_http(monkeypatch, http)
    monkeypatch.setattr(engine.time, "sleep", lambda *_: None)
    target = tmp_path / "fallback-failure.mp4"

    with pytest.raises(engine.DownloadError):
        engine.ChunkedDownloader(
            target, len(payload), _links("https://cdn/file"), threads=1,
            retries=1, refresh_seconds=0,
        ).run(lambda refresh=False: _links("https://cdn/file"))

    assert not target.with_name(target.name + ".done").exists()


def test_fallback_single_stream_stalled_aborts_without_done(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """
    单流回退读永远阻塞时，无进展超时必须关闭响应并失败，不写 .done。
    """
    payload = b"s" * (6 * 1024 * 1024)
    http = _RangeFailsHungSingleStreamHttp()
    monkeypatch.setattr(engine, "RequestUtils", lambda **kwargs: http)
    monkeypatch.setattr(engine, "WATCHDOG_INTERVAL", 0.02)
    monkeypatch.setattr(engine.time, "sleep", lambda *_: None)
    target = tmp_path / "fallback-stalled.mp4"
    downloader = engine.ChunkedDownloader(
        target, len(payload), _links("https://cdn/file"), threads=1,
        retries=1, refresh_seconds=0, preempt_age_seconds=0.05,
    )
    errors: List[BaseException] = []

    def run() -> None:
        """在后台线程执行下载，模拟阻塞在单流读取上的线程。"""
        try:
            downloader.run(lambda refresh=False: _links("https://cdn/file"))
        except BaseException as err:  # noqa: BLE001
            errors.append(err)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    try:
        assert http.requested.wait(5.0)
        thread.join(2.0)
        assert not thread.is_alive(), "单流回退无进展挂死，看门狗没有终止下载线程"
        assert errors
        assert isinstance(errors[0], engine.DownloadError)
        assert "无进展" in str(errors[0]) or "超时" in str(errors[0])
        assert not target.with_name(target.name + ".done").exists()
        assert not target.exists()
        assert downloader.plan_path.exists()
    finally:
        http.closed.set()
        thread.join(2.0)


def test_fallback_single_stream_stop_event_aborts_hung(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """
    单流回退挂起时外部 stop_event 也必须经 watchdog 关闭响应并返回取消。
    """
    payload = b"t" * (6 * 1024 * 1024)
    http = _RangeFailsHungSingleStreamHttp()
    monkeypatch.setattr(engine, "RequestUtils", lambda **kwargs: http)
    monkeypatch.setattr(engine, "WATCHDOG_INTERVAL", 0.02)
    monkeypatch.setattr(engine.time, "sleep", lambda *_: None)
    target = tmp_path / "fallback-cancelled.mp4"
    stop = threading.Event()
    downloader = engine.ChunkedDownloader(
        target, len(payload), _links("https://cdn/file"), threads=1,
        retries=1, refresh_seconds=0, preempt_age_seconds=0.05,
        stop_event=stop,
    )
    errors: List[BaseException] = []

    def run() -> None:
        """在后台线程执行下载，等待外部取消挂死的单流回退。"""
        try:
            downloader.run(lambda refresh=False: _links("https://cdn/file"))
        except BaseException as err:  # noqa: BLE001
            errors.append(err)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    try:
        assert http.requested.wait(5.0)
        time.sleep(0.05)
        stop.set()
        thread.join(2.0)
        assert not thread.is_alive()
        assert errors and isinstance(errors[0], engine.DownloadCancelled)
        assert not target.with_name(target.name + ".done").exists()
    finally:
        http.closed.set()
        thread.join(2.0)


def test_watchdog_survives_internal_abort(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """
    内部异常中止会被补齐/回退清除，watchdog 不能因此退出后让单流回退失去超时保护。
    """
    monkeypatch.setattr(engine, "WATCHDOG_INTERVAL", 0.01)
    downloader = engine.ChunkedDownloader(
        tmp_path / "watchdog-abort.mp4", 1024, _links("https://cdn/file"),
        preempt_age_seconds=0.05,
    )
    thread = threading.Thread(target=downloader._watchdog, daemon=True)  # pylint: disable=protected-access
    downloader._abort.set()  # pylint: disable=protected-access
    thread.start()
    try:
        time.sleep(0.05)
        assert thread.is_alive()
        downloader._abort.clear()  # pylint: disable=protected-access
        time.sleep(0.03)
        assert thread.is_alive()
    finally:
        downloader._done_event.set()  # pylint: disable=protected-access
        thread.join(1.0)


def test_html_response_rejected(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """
    直链返回 HTML 页面时判失败，不落盘。
    """
    payload = b"<html>forbidden</html>"
    install_http(monkeypatch, FakeHttp(payload, content_type="text/html; charset=utf-8"))
    target = tmp_path / "video.mp4"

    with pytest.raises(engine.DownloadError):
        engine.ChunkedDownloader(
            target, len(payload), _links("https://cdn/file"), threads=2, retries=1,
            refresh_seconds=0,
        ).run(lambda refresh=False: _links("https://cdn/file"))


def test_partial_chunk_resume_seeds_digest(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """
    片内部分完成时，续传前必须把磁盘已有字节喂回摘要，否则整体校验必失败。
    """
    payload = bytes(range(256)) * 8192  # 2MB
    http = FakeHttp(payload)
    install_http(monkeypatch, http)
    target = tmp_path / "video.mp4"
    half = len(payload) // 2
    target.write_bytes(payload[:half])
    plan = {
        "total": len(payload),
        "chunks": 1,
        "done": [[0, half - 1, hashlib.sha256(payload[:half]).hexdigest()]],
    }
    target.with_suffix(target.suffix + ".plan.json").write_text(json.dumps(plan), encoding="utf-8")

    engine.ChunkedDownloader(target, len(payload), _links("https://cdn/file"), threads=1).run(
        lambda refresh=False: _links("https://cdn/file")
    )

    assert target.read_bytes() == payload
    assert [call["range"] for call in http.calls] == [f"bytes={half}-{len(payload) - 1}"]


def test_stale_plan_size_resets_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """
    计划与文件大小不符时重置旧数据，按新大小重新下载。
    """
    payload = b"z" * (2 * 1024 * 1024)
    install_http(monkeypatch, FakeHttp(payload))
    target = tmp_path / "video.mp4"
    target.write_bytes(b"x" * (3 * 1024 * 1024))
    target.with_suffix(target.suffix + ".plan.json").write_text(
        json.dumps({"total": 3 * 1024 * 1024, "chunks": 1, "done": []}), encoding="utf-8"
    )

    engine.ChunkedDownloader(target, len(payload), _links("https://cdn/file"), threads=1).run(
        lambda refresh=False: _links("https://cdn/file")
    )

    assert target.read_bytes() == payload


def test_cancel_does_not_report_success(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """
    外部取消时必须抛取消异常，不能静默完成。
    """
    payload = b"q" * (6 * 1024 * 1024)
    install_http(monkeypatch, FakeHttp(payload))
    target = tmp_path / "video.mp4"
    stop = __import__("threading").Event()
    downloader = engine.ChunkedDownloader(
        target, len(payload), _links("https://cdn/file"), threads=1, stop_event=stop
    )

    def on_progress(percent: float) -> None:
        """收到进度后立即取消。"""
        stop.set()

    downloader.on_progress = on_progress
    with pytest.raises(engine.DownloadCancelled):
        downloader.run(lambda refresh=False: _links("https://cdn/file"))


def test_max_concurrency_caps_threads() -> None:
    """
    平台并发上限不可被线程配置突破。
    """
    downloader = engine.ChunkedDownloader(
        Path("/tmp/video.mp4"), 100, _links("https://cdn/file"),
        threads=32, max_concurrency=4,
    )
    assert downloader.threads == 4


def test_single_stream_uses_one_connection(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """
    single_stream=True 时只发一次请求，且不带 Range 头。
    """
    payload = bytes(range(256)) * 4096  # 1MB
    http = FakeHttp(payload, status_code=200)
    install_http(monkeypatch, http)
    target = tmp_path / "video.mp4"
    progress: List[float] = []

    downloader = engine.ChunkedDownloader(
        target, len(payload), _links("https://cdn/file"), threads=8, single_stream=True,
        on_progress=progress.append,
    )
    downloader.run(lambda refresh=False: _links("https://cdn/file"))

    assert target.read_bytes() == payload
    assert len(http.calls) == 1
    assert http.calls[0]["range"] == ""
    assert not downloader.plan_path.exists()
    assert (tmp_path / "video.mp4.done").exists()
    assert max(progress) == 100.0
    assert progress[-1] >= 99.0


def test_single_stream_forces_one_thread() -> None:
    """
    单流模式无论配置多少线程都只使用一条连接。
    """
    downloader = engine.ChunkedDownloader(
        Path("/tmp/video.mp4"), 100, _links("https://cdn/file"),
        threads=32, single_stream=True,
    )
    assert downloader.threads == 1


def test_single_stream_cancel_closes_response(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """
    单流取消时响应被关闭，且不写完成标记。
    """
    payload = b"x" * 1024
    http = FakeHttp(payload, status_code=200)
    install_http(monkeypatch, http)
    target = tmp_path / "video.mp4"
    stop = __import__("threading").Event()
    stop.set()

    downloader = engine.ChunkedDownloader(
        target, len(payload), _links("https://cdn/file"), single_stream=True, stop_event=stop,
    )
    with pytest.raises(engine.DownloadCancelled):
        downloader.run(lambda refresh=False: _links("https://cdn/file"))
    assert not (tmp_path / "video.mp4.done").exists()


def test_single_stream_cancel_closes_hung_stream(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """
    服务端不返回数据时，取消必须由 watchdog 关闭在飞响应，run 才能及时返回。
    """
    closed = threading.Event()
    requested = threading.Event()

    class _HungResponse:
        """
        模拟挂死的单流响应，只有外部 close 才结束读取。
        """

        status_code = 200
        headers = {"Content-Type": "video/mp4"}

        def iter_content(self, chunk_size: int = 8192):
            """
            阻塞到连接被关闭，再抛错模拟 requests 的中断行为。
            """
            closed.wait(5.0)
            raise RuntimeError("连接已关闭")

        def close(self) -> None:
            """
            关闭连接并唤醒阻塞的读取。
            """
            closed.set()

    class _HungHttp:
        """
        只记录请求并返回挂死响应的假网络适配器。
        """

        def get_stream(self, url: str, headers: Optional[Dict[str, str]] = None, **_: Any):
            """
            登记请求后返回挂死响应。

            :param url: 请求地址
            :param headers: 请求头
            :return: 响应上下文
            """
            requested.set()
            return contextlib.nullcontext(_HungResponse())

    target = tmp_path / "video.mp4"
    stop = threading.Event()
    downloader = engine.ChunkedDownloader(
        target, 1024, _links("https://cdn/file"), single_stream=True, stop_event=stop,
    )
    monkeypatch.setattr(engine, "WATCHDOG_INTERVAL", 0.05)
    monkeypatch.setattr(engine, "RequestUtils", lambda **kwargs: _HungHttp())
    errors: List[BaseException] = []

    def _run() -> None:
        """在后台线程执行下载，模拟阻塞在读取上的下载线程。"""
        try:
            downloader.run(lambda refresh=False: _links("https://cdn/file"))
        except BaseException as err:  # noqa: BLE001
            errors.append(err)

    thread = threading.Thread(target=_run, daemon=True)
    thread.start()
    assert requested.wait(5.0)
    for _ in range(200):
        if downloader._chunks and downloader._chunks[0].response is not None:  # pylint: disable=protected-access
            break
        time.sleep(0.01)
    stop.set()
    thread.join(5.0)

    assert not thread.is_alive()
    assert closed.is_set()
    assert isinstance(errors[0], engine.DownloadCancelled)


def test_verify_detects_corruption(tmp_path: Path) -> None:
    """
    分片摘要不一致时校验失败。
    """
    target = tmp_path / "video.mp4"
    target.write_bytes(b"a" * 100)
    downloader = engine.ChunkedDownloader(target, 100, _links("https://cdn/file"), threads=1)
    downloader._chunks = [engine._Chunk(0, 0, 99)]  # pylint: disable=protected-access
    downloader._chunks[0].position = 100  # pylint: disable=protected-access
    downloader._chunks[0].expected_digest = hashlib.sha256(b"b" * 100).hexdigest()  # pylint: disable=protected-access

    with pytest.raises(engine.DownloadError):
        downloader._verify()  # pylint: disable=protected-access


def test_verify_accepts_contiguous_full_coverage(tmp_path: Path) -> None:
    """
    分片区间连续覆盖整个文件且摘要一致时校验通过。
    """
    payload = b"a" * 100
    target = tmp_path / "video.mp4"
    target.write_bytes(payload)
    downloader = engine.ChunkedDownloader(target, 100, _links("https://cdn/file"), threads=1)
    first = engine._Chunk(0, 0, 49)  # pylint: disable=protected-access
    first.position = 50
    first.expected_digest = hashlib.sha256(payload[:50]).hexdigest()
    second = engine._Chunk(1, 50, 99)  # pylint: disable=protected-access
    second.position = 100
    second.expected_digest = hashlib.sha256(payload[50:]).hexdigest()
    downloader._chunks = [first, second]  # pylint: disable=protected-access

    downloader._verify()  # pylint: disable=protected-access


def test_verify_rejects_uncovered_tail(tmp_path: Path) -> None:
    """
    尾部没有分片负责时校验失败，即使文件已被预分配成完整长度。

    这是尾段整段未下载的真实形态：长度对得上，内容全是零字节。
    """
    target = tmp_path / "video.mp4"
    target.write_bytes(b"\x00" * 100)
    downloader = engine.ChunkedDownloader(target, 100, _links("https://cdn/file"), threads=1)
    chunk = engine._Chunk(0, 0, 69)  # pylint: disable=protected-access
    chunk.position = 70
    chunk.expected_digest = hashlib.sha256(b"\x00" * 70).hexdigest()
    downloader._chunks = [chunk]  # pylint: disable=protected-access

    with pytest.raises(engine.DownloadError, match="未覆盖完整文件"):
        downloader._verify()  # pylint: disable=protected-access


def test_verify_rejects_unfinished_chunk(tmp_path: Path) -> None:
    """
    分片未下载完时校验失败，不能靠预分配出来的文件长度蒙混过关。
    """
    target = tmp_path / "video.mp4"
    target.write_bytes(b"\x00" * 100)
    downloader = engine.ChunkedDownloader(target, 100, _links("https://cdn/file"), threads=1)
    chunk = engine._Chunk(0, 0, 99)  # pylint: disable=protected-access
    chunk.position = 40
    downloader._chunks = [chunk]  # pylint: disable=protected-access

    with pytest.raises(engine.DownloadError, match="未完成"):
        downloader._verify()  # pylint: disable=protected-access


def test_single_stream_short_read_resumes(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """
    单流回退提前断开时应按已写字节续传，而不是从头重下或直接判失败。
    """
    import os

    payload = b"x" * (6 * 1024 * 1024)
    http = FakeHttp(payload, status_code=200, truncate_first_full=2 * 1024 * 1024)
    install_http(monkeypatch, http)
    target = tmp_path / "video.mp4"
    downloader = engine.ChunkedDownloader(
        target, len(payload), _links("https://cdn/file"), threads=1, retries=3,
        refresh_seconds=0,
    )
    downloader.links = tuple(_links("https://cdn/file"))
    downloader._fd = os.open(target, os.O_RDWR | os.O_CREAT, 0o644)  # pylint: disable=protected-access
    try:
        downloader._single_stream(  # pylint: disable=protected-access
            lambda refresh=False: _links("https://cdn/file")
        )
    finally:
        os.close(downloader._fd)  # pylint: disable=protected-access

    assert target.read_bytes() == payload
    assert any(call["range"] == "bytes=2097152-" for call in http.calls)


def test_transient_chunk_failure_refills_missing(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """
    单片重试耗尽后不应直接判整个文件失败，补齐缺失区间后仍应完成。
    """
    payload = b"r" * (2 * 1024 * 1024)
    http = FakeHttp(payload, fail_status=503, fail_times=4)
    install_http(monkeypatch, http)
    monkeypatch.setattr(engine.time, "sleep", lambda *_: None)
    target = tmp_path / "video.mp4"

    engine.ChunkedDownloader(
        target, len(payload), _links("https://cdn/file"), threads=1,
        retries=1, refresh_seconds=0,
    ).run(lambda refresh=False: _links("https://cdn/file"))

    assert target.read_bytes() == payload
    assert len(http.calls) > 4


def test_single_stream_rejects_error_page(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """
    单流回退拿到 JSON 错误页时必须拒绝，不能把错误页写成视频数据。
    """
    import os

    body = b'{"code":403,"msg":"forbidden"}'
    http = FakeHttp(body, status_code=200, content_type="application/json")
    install_http(monkeypatch, http)
    target = tmp_path / "video.mp4"
    downloader = engine.ChunkedDownloader(
        target, 2 * 1024 * 1024, _links("https://cdn/file"), threads=1,
    )
    downloader.links = tuple(_links("https://cdn/file"))
    downloader._fd = os.open(target, os.O_RDWR | os.O_CREAT, 0o644)  # pylint: disable=protected-access
    try:
        with pytest.raises(engine.DownloadError, match="非视频内容"):
            downloader._single_stream(  # pylint: disable=protected-access
                lambda refresh=False: _links("https://cdn/file")
            )
    finally:
        os.close(downloader._fd)  # pylint: disable=protected-access

    assert target.stat().st_size == 0


def test_single_stream_no_progress_fails_fast(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """
    单流回退每次都在同一位置拿到同样长度的响应时，必须尽快失败而不是重试到次数耗尽。
    """
    import os

    body = b"x" * 15131
    http = FakeHttp(body, status_code=200, content_type="application/octet-stream")
    install_http(monkeypatch, http)
    target = tmp_path / "video.mp4"
    downloader = engine.ChunkedDownloader(
        target, 2 * 1024 * 1024, _links("https://cdn/file"), threads=1, retries=5,
    )
    downloader.links = tuple(_links("https://cdn/file"))
    downloader._fd = os.open(target, os.O_RDWR | os.O_CREAT, 0o644)  # pylint: disable=protected-access
    try:
        with pytest.raises(engine.DownloadError, match="无进展"):
            downloader._single_stream(  # pylint: disable=protected-access
                lambda refresh=False: _links("https://cdn/file")
            )
    finally:
        os.close(downloader._fd)  # pylint: disable=protected-access


def test_single_stream_rejects_short_content_length(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """
    200 响应声明的 Content-Length 远小于目标大小时应快速失败，不写入短流。
    """
    import os

    body = b"x" * 1024
    http = FakeHttp(body, status_code=200, content_length=15340287)
    install_http(monkeypatch, http)
    target = tmp_path / "video.mp4"
    downloader = engine.ChunkedDownloader(
        target, 1_000_000_000, _links("https://cdn/file"), threads=1,
    )
    downloader.links = tuple(_links("https://cdn/file"))
    downloader._fd = os.open(target, os.O_RDWR | os.O_CREAT, 0o644)  # pylint: disable=protected-access
    try:
        with pytest.raises(engine.DownloadError, match="长度不足"):
            downloader._single_stream(  # pylint: disable=protected-access
                lambda refresh=False: _links("https://cdn/file")
            )
    finally:
        os.close(downloader._fd)  # pylint: disable=protected-access

    assert target.stat().st_size == 0


def test_emfile_maps_to_clear_error(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """
    文件描述符耗尽必须报成可操作的错误，而不是笼统的「网络不可达」。
    """
    class _EmfileHttp:
        """始终抛出 EMFILE 的假网络适配器。"""

        def get_stream(self, url: str, headers: Optional[Dict[str, str]] = None, **_: Any):
            """模拟容器 nofile 上限耗尽。"""
            raise ConnectionError(OSError(errno.EMFILE, "Too many open files"))

    monkeypatch.setattr(engine, "RequestUtils", lambda **kwargs: _EmfileHttp())
    monkeypatch.setattr(engine.time, "sleep", lambda *_: None)
    target = tmp_path / "video.mp4"

    with pytest.raises(engine.DownloadError, match="文件描述符不足"):
        engine.ChunkedDownloader(
            target, 2 * 1024 * 1024, _links("https://cdn/file"), threads=1, retries=1,
        ).run(lambda refresh=False: _links("https://cdn/file"))


def test_preallocated_file_without_marker_is_redownloaded(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """
    中断后文件已被预分配到目标大小但没有完成标记时，必须重新下载。
    """
    payload = b"y" * (1024 * 1024)
    target = tmp_path / "video.mp4"
    target.write_bytes(b"\0" * len(payload))
    http = FakeHttp(payload)
    install_http(monkeypatch, http)

    engine.ChunkedDownloader(
        target, len(payload), _links("https://cdn/file"), threads=1, retries=2,
    ).run(lambda refresh=False: _links("https://cdn/file"))

    assert http.calls
    assert target.read_bytes() == payload
    assert target.with_name(target.name + ".done").exists()


def test_completed_file_with_marker_skips_network(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """
    完成标记存在且大小匹配时不发起任何请求。
    """
    payload = b"z" * 1024
    target = tmp_path / "video.mp4"
    target.write_bytes(payload)
    target.with_name(target.name + ".done").write_text(str(len(payload)), encoding="utf-8")
    http = FakeHttp(payload)
    install_http(monkeypatch, http)

    engine.ChunkedDownloader(
        target, len(payload), _links("https://cdn/file"), threads=1,
    ).run(lambda refresh=False: _links("https://cdn/file"))

    assert http.calls == []


def test_chunk_retries_transient_5xx(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """
    CDN 返回 503 时退避重试，恢复后继续下载而不是整任务失败。
    """
    payload = b"q" * (1024 * 1024)
    http = FakeHttp(payload, fail_status=503, fail_times=2)
    install_http(monkeypatch, http)
    target = tmp_path / "video.mp4"

    engine.ChunkedDownloader(
        target, len(payload), _links("https://cdn/file"), threads=1, retries=1,
        refresh_seconds=0,
    ).run(lambda refresh=False: _links("https://cdn/file"))

    assert target.read_bytes() == payload
    assert len(http.calls) >= 3


def test_parse_m3u8_rejects_encrypted_playlist() -> None:
    """
    加密 HLS 无法保证产出可播放文件，必须明确失败。
    """
    text = (
        "#EXTM3U\n"
        '#EXT-X-KEY:METHOD=AES-128,URI="key.bin"\n'
        "#EXTINF:10,\nseg0.ts\n"
    )

    with pytest.raises(engine.DownloadError):
        engine.parse_m3u8(text, "https://cdn/index.m3u8")


def _range_of(header: str) -> "tuple[int, int]":
    """
    把 Range 请求头解析成闭区间。

    :param header: ``bytes=start-end`` 形式的请求头
    :return: (起点, 终点)
    """
    start_text, end_text = header.replace("bytes=", "").split("-")
    return int(start_text), int(end_text)


def _elastic_plan(payload: bytes, threads: int, elastic_done: int) -> "tuple[list, int, int]":
    """
    构造「主池全部完成 + 弹性区前 N 字节完成」的计划。

    :param payload: 完整文件内容
    :param threads: 每文件连接数，决定主池分片
    :param elastic_done: 弹性区已完成字节数
    :return: (计划 done 条目, 弹性区起点, 弹性区已完成终点)
    """
    total = len(payload)
    main = engine.plan_chunks(total, threads)
    elastic_start = main[-1][1] + 1
    done = [
        [start, end, hashlib.sha256(payload[start:end + 1]).hexdigest()]
        for start, end in main
    ]
    elastic_end = elastic_start + elastic_done - 1
    if elastic_done > 0:
        done.append([
            elastic_start,
            elastic_end,
            hashlib.sha256(payload[elastic_start:elastic_end + 1]).hexdigest(),
        ])
    return done, elastic_start, elastic_end


def test_elastic_resume_skips_completed_ranges(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """
    续传时弹性区已校验通过的区间不再请求，只补剩余字节。
    """
    payload = bytes(range(256)) * (32 * 1024)  # 8MB
    total = len(payload)
    threads = 2
    done, elastic_start, elastic_end = _elastic_plan(payload, threads, 1024 * 1024)
    target = tmp_path / "video.mp4"
    target.write_bytes(payload)
    target.with_suffix(target.suffix + ".plan.json").write_text(
        json.dumps({"total": total, "chunks": len(done), "done": done}), encoding="utf-8"
    )
    http = FakeHttp(payload)
    install_http(monkeypatch, http)

    engine.ChunkedDownloader(target, total, _links("https://cdn/file"), threads=threads).run(
        lambda refresh=False: _links("https://cdn/file")
    )

    assert target.read_bytes() == payload
    ranges = [_range_of(call["range"]) for call in http.calls]
    assert ranges
    # 已完成的主池与弹性区区间都不应再被请求。
    assert all(start > elastic_end for start, _ in ranges)
    assert all(start >= elastic_start for start, _ in ranges)
    requested = sum(end - start + 1 for start, end in ranges)
    assert requested == total - elastic_end - 1
    # 区间两两不交，配合字节数守恒即可证明无缝覆盖、没有重复请求。
    ordered = sorted(ranges)
    assert all(
        later[0] > earlier[1] for earlier, later in zip(ordered, ordered[1:])
    )


def test_elastic_resume_rejects_corrupted_range(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """
    磁盘上的弹性区数据与计划摘要不符时不得跳过，必须重下该区间。
    """
    payload = bytes(range(256)) * (32 * 1024)  # 8MB
    total = len(payload)
    threads = 2
    done, elastic_start, _elastic_end = _elastic_plan(payload, threads, 1024 * 1024)
    corrupted = bytearray(payload)
    corrupted[elastic_start + 100] ^= 0xFF
    target = tmp_path / "video.mp4"
    target.write_bytes(bytes(corrupted))
    target.with_suffix(target.suffix + ".plan.json").write_text(
        json.dumps({"total": total, "chunks": len(done), "done": done}), encoding="utf-8"
    )
    http = FakeHttp(payload)
    install_http(monkeypatch, http)

    engine.ChunkedDownloader(target, total, _links("https://cdn/file"), threads=threads).run(
        lambda refresh=False: _links("https://cdn/file")
    )

    # 摘要不符的区间被重新请求，损坏字节被覆盖为正确内容。
    ranges = [_range_of(call["range"]) for call in http.calls]
    assert any(start <= elastic_start for start, _ in ranges)
    assert target.read_bytes() == payload


def test_restore_merges_adjacent_elastic_entries(tmp_path: Path) -> None:
    """
    相邻的弹性区条目在恢复时合并为一个已完成分片。
    """
    import os

    payload = b"m" * (8 * 1024 * 1024)
    total = len(payload)
    threads = 2
    main = engine.plan_chunks(total, threads)
    elastic_start = main[-1][1] + 1
    first_end = elastic_start + 256 * 1024 - 1
    second_end = first_end + 256 * 1024
    done = [
        [start, end, hashlib.sha256(payload[start:end + 1]).hexdigest()]
        for start, end in main
    ]
    done.append([
        elastic_start, first_end,
        hashlib.sha256(payload[elastic_start:first_end + 1]).hexdigest(),
    ])
    done.append([
        first_end + 1, second_end,
        hashlib.sha256(payload[first_end + 1:second_end + 1]).hexdigest(),
    ])
    target = tmp_path / "video.mp4"
    target.write_bytes(payload)
    target.with_suffix(target.suffix + ".plan.json").write_text(
        json.dumps({"total": total, "chunks": len(done), "done": done}), encoding="utf-8"
    )

    downloader = engine.ChunkedDownloader(
        target, total, _links("https://cdn/file"), threads=threads,
    )
    downloader._chunks = [  # pylint: disable=protected-access
        engine._Chunk(index, start, end)
        for index, (start, end) in enumerate(main)
    ]
    downloader._fd = os.open(target, os.O_RDWR)  # pylint: disable=protected-access
    try:
        downloader._restore()  # pylint: disable=protected-access
        assert downloader._restored == [(elastic_start, second_end)]  # pylint: disable=protected-access
        restored = [
            chunk for chunk in downloader._chunks  # pylint: disable=protected-access
            if chunk.done and chunk.start >= elastic_start
        ]
        assert len(restored) == 1
        # 合并区间不等于任何单条条目，摘要必须由合并范围重算。
        assert restored[0].expected_digest == hashlib.sha256(
            payload[elastic_start:second_end + 1]
        ).hexdigest()
    finally:
        os.close(downloader._fd)  # pylint: disable=protected-access


def test_elastic_resume_skips_network_when_tail_complete(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """
    主池与弹性区都已校验通过时不再发起任何请求，直接收尾。
    """
    payload = b"e" * (8 * 1024 * 1024)
    total = len(payload)
    threads = 2
    main = engine.plan_chunks(total, threads)
    elastic_start = main[-1][1] + 1
    done = [
        [start, end, hashlib.sha256(payload[start:end + 1]).hexdigest()]
        for start, end in main
    ]
    done.append([
        elastic_start,
        total - 1,
        hashlib.sha256(payload[elastic_start:total]).hexdigest(),
    ])
    target = tmp_path / "video.mp4"
    target.write_bytes(payload)
    target.with_suffix(target.suffix + ".plan.json").write_text(
        json.dumps({"total": total, "chunks": len(done), "done": done}), encoding="utf-8"
    )
    http = FakeHttp(payload)
    install_http(monkeypatch, http)

    engine.ChunkedDownloader(target, total, _links("https://cdn/file"), threads=threads).run(
        lambda refresh=False: _links("https://cdn/file")
    )

    assert http.calls == []
    assert target.read_bytes() == payload


def test_plan_roundtrip_keeps_elastic_progress(tmp_path: Path) -> None:
    """
    恢复后写回的计划仍包含弹性区进度，再次恢复时已完成字节数不变。
    """
    import os

    payload = b"r" * (8 * 1024 * 1024)
    total = len(payload)
    threads = 2
    main = engine.plan_chunks(total, threads)
    done, _elastic_start, _elastic_end = _elastic_plan(payload, threads, 512 * 1024)
    target = tmp_path / "video.mp4"
    target.write_bytes(payload)
    target.with_suffix(target.suffix + ".plan.json").write_text(
        json.dumps({"total": total, "chunks": len(done), "done": done}), encoding="utf-8"
    )

    def restore_once() -> int:
        """执行一次恢复并返回已完成字节数，成功后写回计划。"""
        downloader = engine.ChunkedDownloader(
            target, total, _links("https://cdn/file"), threads=threads,
        )
        downloader._chunks = [  # pylint: disable=protected-access
            engine._Chunk(index, start, end)
            for index, (start, end) in enumerate(main)
        ]
        downloader._fd = os.open(target, os.O_RDWR)  # pylint: disable=protected-access
        try:
            downloader._restore()  # pylint: disable=protected-access
            written = downloader._written  # pylint: disable=protected-access
            downloader._save_plan()  # pylint: disable=protected-access
        finally:
            os.close(downloader._fd)  # pylint: disable=protected-access
        return written

    first = restore_once()
    second = restore_once()

    assert second == first


def test_concurrent_response_close_is_serialized(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """watchdog 与读取线程并发 close 时串行化，不能再抛 NoneType.close 竞态。"""
    entered = threading.Event()
    release = threading.Event()
    errors: List[BaseException] = []

    class _RaceResponse:
        """模拟 HTTPResponse.close 非并发安全：第二个进入者会抛 NoneType.close。"""

        status_code = 206
        headers = {"Content-Range": "bytes 0-3/4", "Content-Type": "video/mp4"}

        def __init__(self) -> None:
            """初始化关闭状态。"""
            self.closed = False
            self._closing = False

        def close(self) -> None:
            """第一次关闭会等待竞态窗口，窗口内第二次关闭抛 AttributeError。"""
            if self.closed:
                return
            if self._closing:
                raise AttributeError("'NoneType' object has no attribute 'close'")
            self._closing = True
            entered.set()
            release.wait(2.0)
            self.closed = True
            self._closing = False

        def iter_content(self, chunk_size: int = 8192):
            """产出固定内容。"""
            del chunk_size
            yield b"abcd"

    response = _RaceResponse()

    class _Http:
        """返回一个在退出时调用 response.close 的流上下文。"""

        def get_stream(self, url: str, headers=None, **kwargs: Any):
            """构造与真实 get_stream 相同的最小上下文。"""
            del url, headers, kwargs

            @contextlib.contextmanager
            def stream():
                """模拟 requests 的 get_stream 退出时自动 close。"""
                try:
                    yield response
                finally:
                    response.close()

            return stream()

    monkeypatch.setattr(engine, "RequestUtils", lambda **kwargs: _Http())
    closer = getattr(engine, "_close_response", None)

    def watchdog_close() -> None:
        """模拟 watchdog 关闭响应，旧实现没有锁时直接调用 close。"""
        try:
            if closer is None:
                response.close()
            else:
                closer(response)
        except BaseException as err:  # noqa: BLE001
            errors.append(err)

    with engine._open_direct_stream("https://cdn/file", {}) as got:
        assert got is response
        thread = threading.Thread(target=watchdog_close)
        thread.start()
        assert entered.wait(2)
        threading.Timer(0.05, release.set).start()
    thread.join(2)

    assert not errors
    assert response.closed is True


def test_resolve_download_error_repeats_refill_before_single_stream(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """主池失败后补缺成功、弹性区又失败时必须继续补缺，三次不成功才回退单流。"""
    downloader = engine.ChunkedDownloader(
        tmp_path / "video.mp4", 100, _links("https://cdn/file"), threads=1,
    )
    downloader._chunks = [engine._Chunk(0, 0, 59)]  # pylint: disable=protected-access
    downloader._error = engine.DownloadError("主池失败")  # pylint: disable=protected-access
    events: List[str] = []

    def fake_refill(provider) -> None:
        """第一次补缺成功，后续补缺模拟再次失败。"""
        del provider
        events.append("refill")
        downloader._error = None
        if events.count("refill") == 1:
            downloader._chunks[0].position = 60
        else:
            downloader._error = engine.DownloadError("补缺仍失败")

    def fake_elastic(provider, cursor: int) -> None:
        """模拟补齐主池后弹性区再次失败。"""
        del provider
        events.append(f"elastic:{cursor}")
        downloader._chunks.append(engine._Chunk(1, cursor, 99))
        downloader._error = engine.DownloadError("弹性区失败")

    def fake_fallback(provider) -> None:
        """模拟最终单流回退成功。"""
        del provider
        events.append("fallback")
        downloader._error = None

    monkeypatch.setattr(downloader, "_refill_missing", fake_refill)
    monkeypatch.setattr(downloader, "_run_elastic", fake_elastic)
    monkeypatch.setattr(downloader, "_fallback_single_stream", fake_fallback)

    downloader._resolve_download_error(lambda refresh=False: _links("https://cdn/file"))  # pylint: disable=protected-access

    assert events == ["refill", "elastic:60", "refill", "refill", "fallback"]
    assert downloader._error is None  # pylint: disable=protected-access

def test_two_tasks_twelve_files_512_threads_stay_within_thread_cap(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """2 任务 × 12 文件 × 512 配置的慢流仍只允许进程级上限内的下载线程。"""
    from concurrent.futures import ThreadPoolExecutor

    # 用固定 96 的小上限验证信号量约束，避免默认 4096 让本用例真的创建几千线程。
    monkeypatch.setattr(engine, "_DOWNLOAD_THREAD_LIMIT", 96)
    monkeypatch.setattr(
        engine, "_DOWNLOAD_THREAD_SLOTS", threading.BoundedSemaphore(96),
    )
    payload = b"s" * (6 * 1024 * 1024)
    http = FakeHttp(payload)
    install_http(monkeypatch, http)
    original_iter = FakeStreamResponse.iter_content

    def slow_iter(self, chunk_size: int = 8192):
        """每 64KiB 慢一拍，让并发窗口真正重叠。"""
        for data in original_iter(self, chunk_size):
            time.sleep(0.001)
            yield data

    monkeypatch.setattr(FakeStreamResponse, "iter_content", slow_iter)
    stop_monitor = threading.Event()
    peak = {"total": threading.active_count(), "chunk": 0}
    baseline = peak["total"]

    def monitor() -> None:
        """持续采样活跃总线程与下载工作线程峰值。"""
        while not stop_monitor.is_set():
            active = list(threading.enumerate())
            peak["total"] = max(peak["total"], len(active))
            peak["chunk"] = max(
                peak["chunk"],
                sum(thread.name == "netdisk-download-chunk" for thread in active),
            )
            time.sleep(0.002)

    watcher = threading.Thread(target=monitor, daemon=True)
    watcher.start()
    targets = []
    try:
        def download(path: Path) -> None:
            """一个文件的 512 线程配置下载。"""
            engine.ChunkedDownloader(
                path, len(payload), _links("https://cdn/file"), threads=512,
                retries=1, refresh_seconds=0,
            ).run(lambda refresh=False: _links("https://cdn/file"))

        tasks = []
        for task in range(2):
            task_dir = tmp_path / f"task{task}"
            task_dir.mkdir()
            files = [task_dir / f"{index:02d}.mp4" for index in range(12)]
            targets.extend(files)
            pool = ThreadPoolExecutor(max_workers=12)
            tasks.append(pool)
            for path in files:
                pool.submit(download, path)
        for pool in tasks:
            pool.shutdown(wait=True)
    finally:
        stop_monitor.set()
        watcher.join(1.0)

    assert peak["chunk"] <= engine._DOWNLOAD_THREAD_LIMIT  # pylint: disable=protected-access
    assert engine._DOWNLOAD_THREAD_LIMIT <= 256
    assert peak["total"] <= 256
    assert peak["total"] > baseline
    assert all(path.stat().st_size == len(payload) for path in targets)
    assert all(path.with_name(path.name + ".done").exists() for path in targets)


def test_download_thread_limit_env_override(monkeypatch: pytest.MonkeyPatch) -> None:
    """调优覆盖只影响进程级上限，非法值回退默认公式，避免无界线程。"""
    monkeypatch.setenv("MOVIEPILOT_NETDISK_DOWNLOAD_THREAD_LIMIT", "512")
    assert engine.download_thread_limit() == 512
    monkeypatch.setenv("MOVIEPILOT_NETDISK_DOWNLOAD_THREAD_LIMIT", "99999")
    assert engine.download_thread_limit() == engine._DOWNLOAD_THREAD_OVERRIDE_MAX
    monkeypatch.setenv("MOVIEPILOT_NETDISK_DOWNLOAD_THREAD_LIMIT", "1")
    assert engine.download_thread_limit() == 8
    monkeypatch.setenv("MOVIEPILOT_NETDISK_DOWNLOAD_THREAD_LIMIT", "bad")
    assert 8 <= engine.download_thread_limit() <= engine._DOWNLOAD_THREAD_MAX
    monkeypatch.delenv("MOVIEPILOT_NETDISK_DOWNLOAD_THREAD_LIMIT")
    assert 8 <= engine.download_thread_limit() <= engine._DOWNLOAD_THREAD_MAX


def test_download_thread_limit_default_formula(monkeypatch: pytest.MonkeyPatch) -> None:
    """默认公式在4核/24GB可用内存的压测机上推导出最优4096，并受CPU/内存约束。"""
    monkeypatch.delenv("MOVIEPILOT_NETDISK_DOWNLOAD_THREAD_LIMIT", raising=False)
    monkeypatch.setattr(engine.os, "cpu_count", lambda: 4)
    monkeypatch.setattr(
        engine.psutil, "virtual_memory",
        lambda: SimpleNamespace(available=24 * 1024 ** 3),
    )
    assert engine.download_thread_limit() == 4096
    assert engine.download_thread_limit() == engine._DOWNLOAD_THREAD_MAX

    monkeypatch.setattr(
        engine.psutil, "virtual_memory",
        lambda: SimpleNamespace(available=6 * 1024 ** 3),
    )
    assert engine.download_thread_limit() == 1024
    monkeypatch.setattr(engine.os, "cpu_count", lambda: 2)
    monkeypatch.setattr(
        engine.psutil, "virtual_memory",
        lambda: SimpleNamespace(available=24 * 1024 ** 3),
    )
    assert engine.download_thread_limit() == 2048

    monkeypatch.setattr(
        engine.psutil, "virtual_memory",
        lambda: SimpleNamespace(available=48 * 1024 ** 2),
    )
    assert engine.download_thread_limit() == 8
