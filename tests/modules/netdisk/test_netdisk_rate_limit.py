"""
验证全局限速由整个下载器共享，且速度上报不会长期停在旧值。
"""

import os
import threading
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, Iterator, List, Optional

import pytest

import app.modules.netdisk as netdisk_module
from app.domain.netdisk import DirectLink
from app.modules.netdisk import (
    _FileProgressWriter,
    _sample_task_speed,
    _schedule_limit_bytes,
    engine,
    store,
)

LIMIT = 1024 * 1024
RATE_TOLERANCE = 1.1


class _FakeHttp:
    """
    按地址返回内容：分片请求按 Range 截取并回 206，播放列表与 HLS 分片回 200。
    """

    def __init__(self, payload: bytes, playlist: str = "") -> None:
        """
        保存分片内容与播放列表文本。

        :param payload: 分片请求与 HLS 分片返回的字节
        :param playlist: m3u8 文本，地址以 .m3u8 结尾时返回
        """
        self.payload = payload
        self.playlist = playlist
        self.calls: List[str] = []

    def _reply(self, data: bytes, status: int, content_range: str):
        """
        构造最小上下文管理器，包住一个按块返回的响应。

        :param data: 响应体
        :param status: HTTP 状态码
        :param content_range: Content-Range 头，空表示不带
        :return: 上下文管理器
        """

        class _Response:
            """最小流式响应替身。"""

            status_code = status
            headers = {
                "Content-Type": "video/mp4",
                **({"Content-Range": content_range} if content_range else {}),
            }

            def iter_content(self_inner, chunk_size: int = 65536) -> Iterator[bytes]:
                """按块产出响应体。"""
                for start in range(0, len(data), chunk_size):
                    yield data[start:start + chunk_size]

            def close(self_inner) -> None:
                """关闭时不做额外处理。"""
                return

        class _Ctx:
            """最小上下文管理器。"""

            def __enter__(self_inner):
                """返回响应对象。"""
                return _Response()

            def __exit__(self_inner, *args):
                """退出时不做额外处理。"""
                return False

        return _Ctx()

    def get_stream(self, url: str, headers: Optional[Dict[str, str]] = None, **_: Any):
        """
        按地址与 Range 头返回对应响应。

        :param url: 请求地址
        :param headers: 请求头
        :return: 上下文管理器
        """
        headers = dict(headers or {})
        self.calls.append(url)
        if url.endswith(".m3u8"):
            return self._reply(self.playlist.encode("utf-8"), 200, "")
        range_header = str(headers.get("Range") or "")
        if not range_header:
            return self._reply(self.payload, 200, "")
        start_text, _, end_text = range_header.replace("bytes=", "").partition("-")
        start = int(start_text)
        end = int(end_text) if end_text else len(self.payload) - 1
        return self._reply(
            self.payload[start:end + 1], 206, f"bytes {start}-{end}/{len(self.payload)}"
        )


def _links(url: str = "https://cdn.example.com/video.mp4") -> List[DirectLink]:
    """
    构造单一直链。

    :param url: 直链地址
    :return: 直链列表
    """
    return [DirectLink(url=url, headers={"Cookie": "c=1"})]


@pytest.fixture(autouse=True)
def windows_io(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    Windows 缺少 os.pwrite/os.pread 且 os.open 默认文本模式，用例内补垫片。

    Linux CI 上三个符号都存在，本夹具直接返回。
    """
    if hasattr(os, "pwrite") and hasattr(os, "pread"):
        return
    lock = threading.Lock()

    def _pwrite(fd: int, data: bytes, offset: int) -> int:
        """按偏移写文件。"""
        with lock:
            os.lseek(fd, offset, os.SEEK_SET)
            return os.write(fd, data)

    def _pread(fd: int, size: int, offset: int) -> bytes:
        """按偏移读文件。"""
        with lock:
            os.lseek(fd, offset, os.SEEK_SET)
            return os.read(fd, size)

    binary = int(getattr(os, "O_BINARY", 0))
    real_open = os.open

    def _open(path, flags: int, *args, **kwargs):
        """给 os.open 补上二进制标志，避免文本模式改写换行符。"""
        return real_open(path, flags | binary, *args, **kwargs)

    monkeypatch.setattr(os, "pwrite", _pwrite, raising=False)
    monkeypatch.setattr(os, "pread", _pread, raising=False)
    if binary:
        monkeypatch.setattr(os, "open", _open)


@pytest.fixture(autouse=True)
def reset_limiter() -> Iterator[None]:
    """
    每个用例前后都丢弃共享限速桶与配置来源，避免限速值在用例之间串味。
    """
    engine.configure_rate_limit_provider(None)
    engine._RateLimiter.reset_shared()
    yield
    engine.configure_rate_limit_provider(None)
    engine._RateLimiter.reset_shared()


def _install_http(monkeypatch: pytest.MonkeyPatch, http: _FakeHttp) -> None:
    """
    用假网络适配器替换引擎内的 RequestUtils。

    :param monkeypatch: pytest 补丁器
    :param http: 假网络适配器
    """
    monkeypatch.setattr(engine, "RequestUtils", lambda **kwargs: http)


def _provider(refresh: bool = False):
    """
    返回直链集合。

    :param refresh: 是否需要刷新直链
    :return: 直链列表
    """
    del refresh
    return _links()


def test_rate_limit_is_shared_by_all_concurrent_files(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """
    三个并发文件共用一个限速桶：合计吞吐不得超过设定值。

    历史实现每文件一个桶，3 文件各限 1MB/s 实测能跑到 3MB/s。
    """
    payload = b"\x5a" * (6 * 1024 * 1024)
    _install_http(monkeypatch, _FakeHttp(payload))
    errors: List[BaseException] = []

    def run(index: int) -> None:
        """下载一个文件。"""
        try:
            engine.ChunkedDownloader(
                tmp_path / f"part-{index}.bin",
                len(payload),
                _links(),
                threads=4,
                rate_limit_bytes=LIMIT,
                preempt=False,
            ).run(_provider)
        except BaseException as err:  # noqa: BLE001 - 用例内收集全部失败
            errors.append(err)

    started = time.monotonic()
    threads = [threading.Thread(target=run, args=(index,)) for index in range(3)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    elapsed = time.monotonic() - started

    assert not errors
    # 3 个 6MB 文件按 1MB/s 合计限速，理论最少 18 秒；每文件各建桶时只要 6 秒。
    assert elapsed >= 16.2, f"限速未共享：总耗时仅 {elapsed:.1f}s"
    assert 3 * len(payload) / elapsed <= RATE_TOLERANCE * LIMIT


def test_rate_limit_caps_512_way_contention() -> None:
    """
    512 路并发也只能按全局限速放行，不能靠线程数把总量放大。

    历史实现在锁外按每个调用各自 sleep(min(wait, 1.0))；线程一多就不再是
    一个共享预算，而是每个线程各自在 1 秒后继续读，吞吐随连接数增长。
    """
    limit = 5 * 1024 * 1024
    limiter = engine._RateLimiter.shared()
    limiter.set_limit(limit)
    workers = 512
    chunk = 64 * 1024
    start = threading.Barrier(workers + 1)
    total = [0]
    total_lock = threading.Lock()
    errors: List[BaseException] = []

    def consume() -> None:
        """并发读取一个分片，验证共享桶不会按线程数放大。"""
        try:
            start.wait()
            limiter.consume(chunk)
            with total_lock:
                total[0] += chunk
        except BaseException as error:  # noqa: BLE001 - 用例内收集全部失败
            errors.append(error)

    threads = [threading.Thread(target=consume) for _ in range(workers)]
    for thread in threads:
        thread.start()
    started = time.monotonic()
    start.wait()
    for thread in threads:
        thread.join()
    elapsed = max(time.monotonic() - started, 1e-6)
    throughput = total[0] / elapsed

    assert not errors
    # 512 × 64KiB = 32MiB 的队列在 5MiB/s 下约需 6.4 秒；旧实现约 1 秒就放完。
    assert throughput <= RATE_TOLERANCE * limit, f"高并发限速失守：{throughput / 1024 / 1024:.2f}MiB/s"
    assert total[0] >= 5 * 1024 * 1024, f"限速疑似死锁：只放行 {total[0]} 字节"


def test_rate_limit_holds_three_second_window_under_512_way_load() -> None:
    """
    512 路持续竞争时，3 秒窗口的总吞吐仍要落在限速值附近。
    """
    limit = 5 * 1024 * 1024
    limiter = engine._RateLimiter.shared()
    limiter.set_limit(limit)
    workers = 512
    chunk = 64 * 1024
    start = threading.Barrier(workers + 1)
    stop = threading.Event()
    total = [0]
    total_lock = threading.Lock()
    errors: List[BaseException] = []

    def consume() -> None:
        """持续下载分片，直到主线程结束采样窗口。"""
        try:
            start.wait()
            while not stop.is_set():
                limiter.consume(chunk, stop)
                if stop.is_set():
                    break
                with total_lock:
                    total[0] += chunk
        except BaseException as error:  # noqa: BLE001 - 用例内收集全部失败
            errors.append(error)

    threads = [threading.Thread(target=consume) for _ in range(workers)]
    for thread in threads:
        thread.start()
    started = time.monotonic()
    start.wait()
    time.sleep(3.0)
    stop.set()
    stopped = time.monotonic()
    for thread in threads:
        thread.join()
    elapsed = max(stopped - started, 1e-6)
    throughput = total[0] / elapsed

    assert not errors
    assert total[0] >= 5 * 1024 * 1024, f"3 秒窗口只放行 {total[0]} 字节"
    assert throughput <= RATE_TOLERANCE * limit, f"3 秒窗口限速失守：{throughput / 1024 / 1024:.2f}MiB/s"


def test_rate_limit_wait_can_be_cancelled() -> None:
    """
    限速等待必须响应停止信号，不能让暂停一直卡到额度排完。
    """
    limiter = engine._RateLimiter.shared()
    limiter.set_limit(LIMIT)
    stop = threading.Event()
    returned = threading.Event()
    errors: List[BaseException] = []

    def consume() -> None:
        """请求一个远超当前额度的块，等待外部取消。"""
        try:
            limiter.consume(8 * 1024 * 1024, stop)
            returned.set()
        except BaseException as error:  # noqa: BLE001 - 用例内收集全部失败
            errors.append(error)

    thread = threading.Thread(target=consume)
    thread.start()
    time.sleep(0.1)
    cancelled_at = time.monotonic()
    stop.set()
    thread.join(2.0)

    assert not thread.is_alive()
    assert returned.is_set()
    assert not errors
    assert time.monotonic() - cancelled_at < 2.0


def test_rate_limit_increase_applies_to_active_wait() -> None:
    """
    运行中提高全局限速，当前等待也要按新速率重算，不能等旧额度走完。
    """
    limiter = engine._RateLimiter.shared()
    limiter.set_limit(LIMIT)
    finished = threading.Event()

    def consume() -> None:
        """请求一个按旧速率需要四秒的块。"""
        limiter.consume(4 * 1024 * 1024)
        finished.set()

    thread = threading.Thread(target=consume)
    thread.start()
    time.sleep(0.2)
    changed_at = time.monotonic()
    limiter.set_limit(4 * LIMIT)
    thread.join(2.0)

    assert not thread.is_alive()
    assert finished.is_set()
    assert time.monotonic() - changed_at < 2.0


def test_rate_limit_caps_single_file(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """
    单文件下载同样受全局限速约束。
    """
    payload = b"\x5a" * (2 * 1024 * 1024)
    _install_http(monkeypatch, _FakeHttp(payload))
    started = time.monotonic()
    engine.ChunkedDownloader(
        tmp_path / "single.bin",
        len(payload),
        _links(),
        threads=2,
        rate_limit_bytes=LIMIT,
        preempt=False,
    ).run(_provider)
    elapsed = time.monotonic() - started

    assert len(payload) / elapsed <= RATE_TOLERANCE * LIMIT


def test_zero_rate_limit_does_not_throttle(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """
    限速为 0 表示不限速，吞吐应远高于 1MB/s。
    """
    payload = b"\x5a" * (4 * 1024 * 1024)
    _install_http(monkeypatch, _FakeHttp(payload))
    started = time.monotonic()
    engine.ChunkedDownloader(
        tmp_path / "free.bin",
        len(payload),
        _links(),
        threads=4,
        rate_limit_bytes=0,
        preempt=False,
    ).run(_provider)
    elapsed = max(time.monotonic() - started, 1e-6)

    assert len(payload) / elapsed > 5 * 1024 * 1024


def test_hls_download_obeys_rate_limit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """
    HLS 整段下载与分片下载共用限速桶，2MB 分片在 1MB/s 下不得提前跑完。
    """
    segment = b"\x5a" * (1024 * 1024)
    playlist = "#EXTM3U\n#EXTINF:1,\nseg0.ts\n#EXTINF:1,\nseg1.ts\n"
    http = _FakeHttp(segment, playlist)
    _install_http(monkeypatch, http)
    started = time.monotonic()
    engine.HlsDownloader(
        target=tmp_path / "hls.mp4",
        links=_links("https://cdn.example.com/index.m3u8"),
        rate_limit_bytes=LIMIT,
    ).run(_provider)
    elapsed = time.monotonic() - started

    assert (tmp_path / "hls.mp4").stat().st_size == 2 * len(segment)
    assert 2 * len(segment) / elapsed <= RATE_TOLERANCE * LIMIT


def test_hls_streaming_obeys_shared_limit_for_concurrent_files(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """
    两个 HLS 文件共用一个限速桶，且不能把整段先读进内存再一次性补睡。
    """
    segment = b"\x5a" * (4 * 1024 * 1024)
    playlist = "#EXTM3U\n#EXTINF:1,\nseg0.ts\n"
    http = _FakeHttp(segment, playlist)
    _install_http(monkeypatch, http)
    limit = 2 * 1024 * 1024
    errors: List[BaseException] = []
    start = threading.Barrier(3)

    def run(index: int) -> None:
        """并发下载一个 HLS 文件。"""
        try:
            start.wait()
            engine.HlsDownloader(
                target=tmp_path / f"hls-{index}.mp4",
                links=_links("https://cdn.example.com/index.m3u8"),
                rate_limit_bytes=limit,
            ).run(_provider)
        except BaseException as error:  # noqa: BLE001 - 用例内收集全部失败
            errors.append(error)

    threads = [threading.Thread(target=run, args=(index,)) for index in range(2)]
    for thread in threads:
        thread.start()
    started = time.monotonic()
    start.wait()
    for thread in threads:
        thread.join()
    elapsed = max(time.monotonic() - started, 1e-6)
    total = 2 * len(segment)

    assert not errors
    assert all((tmp_path / f"hls-{index}.mp4").stat().st_size == len(segment) for index in range(2))
    assert total / elapsed <= RATE_TOLERANCE * limit


def test_rate_limit_follows_config_provider(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """
    装配配置来源后，构造时传 0 也要按当前配置限速：改配置无需重开文件。

    历史实现只在构造下载器时写入限速值，正在跑的任务改配置后依旧全速。
    """
    payload = b"\x5a" * (2 * 1024 * 1024)
    _install_http(monkeypatch, _FakeHttp(payload))
    engine.configure_rate_limit_provider(lambda: LIMIT)
    started = time.monotonic()
    engine.ChunkedDownloader(
        tmp_path / "provider.bin",
        len(payload),
        _links(),
        threads=2,
        rate_limit_bytes=0,
        preempt=False,
    ).run(_provider)
    elapsed = time.monotonic() - started

    assert len(payload) / elapsed <= RATE_TOLERANCE * LIMIT


def test_rate_limit_provider_change_applies_after_refresh_window() -> None:
    """
    配置来源换值后，下一次刷新窗口内的消费必须采用新限速，不需要重开任务。
    """
    values = {"limit": LIMIT}
    engine.configure_rate_limit_provider(lambda: values["limit"])
    limiter = engine._RateLimiter.shared()
    limiter.set_limit(0)
    limiter._refreshed_at = 0.0
    limiter.consume(1)
    assert limiter.bytes_per_second == LIMIT

    values["limit"] = 4 * LIMIT
    limiter._refreshed_at = time.monotonic() - engine._RateLimiter._REFRESH_SECONDS
    limiter.consume(1)
    assert limiter.bytes_per_second == 4 * LIMIT
    assert engine._RateLimiter._REFRESH_SECONDS <= 2.0


def test_schedule_limit_hits_inside_window_and_skips_outside() -> None:
    """
    时段表命中时用时段限速，未命中时返回空，由调用方回落到常驻限速。
    """
    schedule = [{"start": "22:00", "end": "02:00", "limit": 5}]

    assert _schedule_limit_bytes(schedule, datetime(2026, 12, 7, 23, 30)) == 5 * 1024 * 1024
    # 跨零点：00:30 仍算命中
    assert _schedule_limit_bytes(schedule, datetime(2026, 12, 8, 0, 30)) == 5 * 1024 * 1024
    assert _schedule_limit_bytes(schedule, datetime(2026, 12, 7, 12, 0)) is None
    # 边界：结束时刻已不在时段内
    assert _schedule_limit_bytes(schedule, datetime(2026, 12, 8, 2, 0)) is None


def test_schedule_limit_ignores_bad_entries() -> None:
    """
    时间格式或限速值非法的条目直接跳过，不影响其他时段。
    """
    schedule = [
        {"start": "bad", "end": "02:00", "limit": 5},
        {"start": "20:00", "end": "23:00", "limit": 0},
        {"start": "20:00", "end": "23:00", "limit": 3},
    ]

    assert _schedule_limit_bytes(schedule, datetime(2026, 12, 7, 21, 0)) == 3 * 1024 * 1024


def test_current_rate_limit_respects_schedule_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    """关闭时段开关后实际限速源回落常驻值，缺字段时仍采用时段表。"""
    schedule = [
        {"start": "00:00", "end": "12:00", "limit": 1},
        {"start": "12:00", "end": "00:00", "limit": 2},
    ]
    base_kb = 4096
    monkeypatch.setattr(
        netdisk_module,
        "_downloader_config_snapshot",
        lambda: {"rate_limit": base_kb, "speed_schedule": schedule},
    )
    assert netdisk_module._current_rate_limit_bytes() in {1 * 1024 * 1024, 2 * 1024 * 1024}

    monkeypatch.setattr(
        netdisk_module,
        "_downloader_config_snapshot",
        lambda: {"rate_limit": base_kb, "speed_schedule": schedule, "schedule_enabled": False},
    )
    assert netdisk_module._current_rate_limit_bytes() == base_kb * 1024


def test_current_rate_limit_falls_back_to_system_when_schedule_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """关闭时段且没有下载器常驻值时，实际限速源回落系统设置。"""
    system_bytes = 3 * 1024 * 1024
    monkeypatch.setattr(
        netdisk_module,
        "_downloader_config_snapshot",
        lambda: {
            "speed_schedule": [{"start": "00:00", "end": "00:00", "limit": 1}],
            "schedule_enabled": False,
        },
    )
    monkeypatch.setattr(
        netdisk_module,
        "NetdiskResolveService",
        lambda: SimpleNamespace(tuning=SimpleNamespace(rate_limit=system_bytes)),
    )

    assert netdisk_module._current_rate_limit_bytes() == system_bytes


def test_progress_speed_skips_first_baseline_sample() -> None:
    """
    首帧只记基线：续传时累计字节里含磁盘已有数据，直接算会报出天文数字。
    """
    state: Dict[str, Any] = {
        "at": time.monotonic() - 2.0,
        "done": 0.0,
        "speed": 0.0,
    }

    assert _sample_task_speed(state, 1024 * 1024 * 1024, time.monotonic()) is None
    # 第二帧按增量给出正常速度
    later = time.monotonic() + 1.0
    speed = _sample_task_speed(state, 1024 * 1024 * 1024 + 12 * 1024 * 1024, later)
    assert speed is not None
    assert 10.8 * 1024 * 1024 <= speed <= 13.2 * 1024 * 1024


def test_progress_writer_reports_speed_on_every_write(
    monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    进度写入必须带上最近一次算出的速度：除首次外不得再传空值。

    历史实现只在「恰好跨过一秒」的回调里给速度，写库节流与采样节拍锁相后
    后续写入全部为空，store 会一直保留早期采样，界面速度就此停住。
    """
    writes: List[Optional[float]] = []

    def fake_update_progress(task_key: str, progress: float, state: Any = None,
                             size: Any = None, dlspeed: Optional[float] = None) -> None:
        """记录每次写库带上的速度。"""
        del task_key, progress, state, size
        writes.append(dlspeed)

    monkeypatch.setattr(store, "update_progress", fake_update_progress)

    files = 12
    per_file_rate = 1024 * 1024
    file_size = 100 * 1024 * 1024
    total = files * file_size
    state: Dict[str, Any] = {
        "completed": 0.0,
        "active": {},
        "at": time.monotonic(),
        "done": 0.0,
        "speed": 0.0,
        "write_at": 0.0,
        "percent": -100.0,
    }
    writer = _FileProgressWriter("task", total, state, threading.Lock())
    stop = threading.Event()

    def feed(index: int) -> None:
        """按固定速率推进单文件进度。"""
        name = f"p{index}.mp4"
        began = time.monotonic()
        while not stop.is_set():
            written = min((time.monotonic() - began) * per_file_rate, file_size)
            writer(name, written / file_size * 100.0, file_size)
            if written >= file_size:
                return
            time.sleep(0.01)

    threads = [threading.Thread(target=feed, args=(index,)) for index in range(files)]
    for thread in threads:
        thread.start()
    time.sleep(6.0)
    stop.set()
    for thread in threads:
        thread.join()

    first_speed = next((index for index, item in enumerate(writes) if item is not None), -1)
    assert first_speed >= 0, writes
    # 首次采样之前允许没有速度；一旦算出过，后续每次写入都必须带上它。
    assert all(item is not None for item in writes[first_speed:]), writes
    assert len(writes) - first_speed >= 3
    assert writes[-1] is not None
    assert 10.8 * 1024 * 1024 <= writes[-1] <= 13.2 * 1024 * 1024


def test_rate_limited_watchdog_does_not_preempt_slow_chunks(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """限速开启时不能按绝对 12KiB/s 阈值误杀正常连接。"""
    class _CloseCountingResponse:
        """记录 close 次数，用于断言限速期间 watchdog 不关正常连接。"""

        def __init__(self) -> None:
            """初始化关闭计数。"""
            self.closed = 0

        def close(self) -> None:
            """累加关闭次数。"""
            self.closed += 1

    monkeypatch.setattr(engine, "WATCHDOG_INTERVAL", 0.01)
    downloader = engine.ChunkedDownloader(
        tmp_path / "video.mp4", 100, _links(), threads=512, preempt=True,
        preempt_age_seconds=0.0,
    )
    chunk = engine._Chunk(0, 0, 99)
    chunk.started_at = time.monotonic() - 5
    response = _CloseCountingResponse()
    chunk.response = response
    downloader._chunks = [chunk]  # pylint: disable=protected-access
    limiter = engine._RateLimiter.shared()
    limiter.set_limit(5 * 1024 * 1024)
    thread = threading.Thread(target=downloader._watchdog, daemon=True)
    thread.start()
    try:
        time.sleep(0.15)
        assert chunk.preempts == 0
        assert response.closed == 0
        limiter.set_limit(0)
        deadline = time.monotonic() + 2.0
        while chunk.preempts == 0 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert chunk.preempts >= 1
    finally:
        downloader._done_event.set()  # pylint: disable=protected-access
        thread.join(1.0)

def test_speed_window_and_progress_stay_stable_across_events(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """稳定 10MiB/s 时穿插完成/失败/校验空档，速度仍在 8–12MiB/s 且进度只增。"""
    clock = {"now": 1000.0}
    monkeypatch.setattr(time, "monotonic", lambda: clock["now"])
    writes: List[Any] = []

    def fake_update_progress(task_key: str, progress: float, state: Any = None,
                             size: Any = None, dlspeed: Optional[float] = None) -> None:
        """记录每次落库的进度与速度。"""
        del task_key, state, size
        writes.append((clock["now"], progress, dlspeed))

    monkeypatch.setattr(store, "update_progress", fake_update_progress)
    files = [f"f{index}.mp4" for index in range(6)]
    size = 100 * 1024 * 1024
    total = size * len(files)
    state: Dict[str, Any] = {
        "completed": 0.0, "active": {}, "at": 1000.0, "done": 0.0,
        "speed": 0.0, "write_at": 0.0, "percent": -100.0,
    }
    writer = _FileProgressWriter("task", total, state, threading.Lock())
    written = {name: 0.0 for name in files}
    active = set(files)

    for step in range(80):
        clock["now"] = 1000.0 + step * 0.1
        if step == 10:
            active.discard("f0.mp4")
            writer.complete("f0.mp4", size)
        if step == 20:
            writer("f1.mp4", 0.0, size)  # 回退重置的假回调，不能让进度倒退
            writer.discard("f1.mp4")
            active.discard("f1.mp4")
        if step == 40:
            active.discard("f2.mp4")
            writer.complete("f2.mp4", size)
        if step == 50:
            writer("f3.mp4", 0.0, size)
            writer.discard("f3.mp4")
            active.discard("f3.mp4")
        if 30 <= step < 35:
            continue  # 0.5 秒校验空档
        if not active:
            break
        share = (1024 * 1024) / len(active)
        for name in sorted(active):
            written[name] += share
            writer(name, min(written[name] / size * 100.0, 100.0), size)

    progress_values = [item[1] for item in writes]
    assert all(b >= a for a, b in zip(progress_values, progress_values[1:])), writes
    steady = [item[2] for item in writes
              if item[2] is not None and 1005.0 <= item[0] < 1008.0]
    assert steady, writes
    assert all(8 * 1024 * 1024 <= speed <= 12 * 1024 * 1024 for speed in steady), steady

    # 3 秒没有任何新写入后，再回调一次应显示 0；总进度仍不倒退。
    clock["now"] = 1000.0 + 7.9 + 3.1
    before = progress_values[-1]
    name = sorted(active)[0]
    writer(name, written[name] / size * 100.0, size)
    assert writes[-1][2] == 0.0
    assert writes[-1][1] >= before

def test_rate_limited_watchdog_does_not_timeout_single_stream(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """限速时共享 FIFO 的等待可能超过 3 秒，单流无进展不能按固定 3 秒误杀。"""
    class _SingleResponse:
        """记录 close 次数的最小响应。"""

        def __init__(self) -> None:
            """初始化关闭计数。"""
            self.closed = 0

        def close(self) -> None:
            """累加关闭次数。"""
            self.closed += 1

    monkeypatch.setattr(engine, "WATCHDOG_INTERVAL", 0.01)
    downloader = engine.ChunkedDownloader(
        tmp_path / "video.mp4", 100, _links(), threads=512, preempt=True,
        preempt_age_seconds=15.0,
    )
    chunk = engine._Chunk(0, 0, 99)
    response = _SingleResponse()
    chunk.response = response
    downloader._chunks = [chunk]  # pylint: disable=protected-access
    downloader._single_stream_active = chunk  # pylint: disable=protected-access
    downloader._single_stream_progress_at = time.monotonic() - 100.0  # pylint: disable=protected-access
    limiter = engine._RateLimiter.shared()
    limiter.set_limit(5 * 1024 * 1024)
    thread = threading.Thread(target=downloader._watchdog, daemon=True)
    thread.start()
    try:
        time.sleep(0.15)
        assert downloader._single_stream_stalled.is_set() is False  # pylint: disable=protected-access
        assert response.closed == 0
        limiter.set_limit(0)
        deadline = time.monotonic() + 2.0
        while not downloader._single_stream_stalled.is_set() and time.monotonic() < deadline:  # pylint: disable=protected-access
            time.sleep(0.01)
        assert downloader._single_stream_stalled.is_set()  # pylint: disable=protected-access
    finally:
        downloader._done_event.set()  # pylint: disable=protected-access
        thread.join(1.0)
