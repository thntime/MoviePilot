"""
并发 Range 分片下载引擎。

单条 HTTP 连接会被网盘 CDN 限速，引擎把同一文件切成多段、用多条连接各取一段，
总带宽随连接数叠加。核心机制：分片规划、主池/弹性区、尾部收缩、慢连接抢占、
断点续传与四道完整性校验。

引擎只认识直链集合，不关心来源平台：分片按序号轮换直链源，每片使用所属源的
请求头；直链过期时通过 ``url_provider(refresh=True)`` 重新取链后继续未完成分片。
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import re
import threading
import time
from collections import deque
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import (
    Any,
    Callable,
    Dict,
    Iterator,
    List,
    Optional,
    Sequence,
    Tuple,
    cast,
)
from urllib.parse import urljoin, urlsplit, urlunsplit

import psutil
from requests import Response

from app.adapters.network.http import RequestUtils
from app.domain.netdisk import DirectLink
from app.runtime.log import logger

# 单片下限与片数上限。
MIN_CHUNK_SIZE = 256 * 1024
MAX_CHUNKS = 512
# 主池占比，其余为弹性区。
MAIN_POOL_RATIO = 0.7
# 弹性块大小范围与目标单 worker 耗时。
ELASTIC_MIN = 256 * 1024
ELASTIC_MAX = 4 * 1024 * 1024
ELASTIC_TARGET_SECONDS = 5.0
# 尾部收缩下限。
TAIL_MIN = 64 * 1024
# 看门狗采样周期、绝对阈值与相对阈值。
WATCHDOG_INTERVAL = 5.0
WATCHDOG_MIN_SPEED = 12 * 1024
# 抢占门槛与上限。
PREEMPT_MIN_ELAPSED = 15.0
PREEMPT_TAIL_ELAPSED = 3.0
PREEMPT_TAIL_INFLIGHT = 3
PREEMPT_MAX_PER_CHUNK = 3
PREEMPT_COOLDOWN = 10.0
PREEMPT_MAX_PER_ROUND = 2
# 一轮分片失败后最多补缺几次；仍不成功才回退单流。
REFILL_MAX_ROUNDS = 3
# Range 被忽略的容忍次数，超过后整任务回退单流。
RANGE_IGNORED_TOLERANCE = 3
# 读缓冲。
READ_BUFFER = 64 * 1024
# 小于该大小不分片。
MIN_SPLIT_SIZE = 5 * 1024 * 1024
# 网盘 CDN 直链走直连，避免宿主代理按域名/协议分流导致下载失败或 IPv6 解析异常。
_DIRECT_PROXIES = {"http": "", "https": ""}
# 全局在飞分片上限区间，实际值按可用内存与读缓冲推导。
_INFLIGHT_MIN = 512
_INFLIGHT_MAX = 4096


def inflight_limit(available_bytes: int, buffer_size: int = READ_BUFFER) -> int:
    """
    按可用内存与单连接读缓冲推导全局在飞分片上限。

    预算取可用内存的四分之一，每片最多占用一个读缓冲，结果夹在固定区间内。

    :param available_bytes: 系统可用内存字节数
    :param buffer_size: 单连接读缓冲字节数
    :return: 在飞分片上限
    """
    safe_buffer = max(int(buffer_size), 1)
    budget = int(int(available_bytes) * 0.25 // safe_buffer)
    return max(_INFLIGHT_MIN, min(_INFLIGHT_MAX, budget))


# 下载线程的进程级上限；还要给每文件 watchdog、文件池与任务线程留余量。
# 4 核/32GB 生产机阶梯实测：上限 4096 时稳定吞吐约 22MB/s，5120 档不再提升。
_DOWNLOAD_THREAD_MAX = 4096
# 每个下载线程按 6MiB 可用内存记账（远高于实测的每线程常驻内存），
# 避免小内存机器按 CPU 公式把线程数抬到不可承载。
_DOWNLOAD_THREAD_MEMORY_PER_THREAD = 6 * 1024 * 1024
# 运维/压测可在进程启动前覆盖推导值；默认公式保持生效。
_DOWNLOAD_THREAD_LIMIT_ENV = "MOVIEPILOT_NETDISK_DOWNLOAD_THREAD_LIMIT"
_DOWNLOAD_THREAD_OVERRIDE_MAX = 8192


def download_thread_limit() -> int:
    """
    按 CPU 与当前可用内存推导进程级下载线程上限。

    不读取用户配置：512 线程/文件是单文件参数，不能直接变成进程线程数。
    结果夹在 8–4096 之间，给 watchdog、文件池线程与任务线程留出余量。

    :return: 下载工作线程上限
    """
    override = str(os.getenv(_DOWNLOAD_THREAD_LIMIT_ENV) or "").strip()
    if override:
        try:
            return max(8, min(_DOWNLOAD_THREAD_OVERRIDE_MAX, int(override)))
        except ValueError:
            logger.warning(
                f"{_DOWNLOAD_THREAD_LIMIT_ENV} 不是整数，忽略线程上限覆盖：{override[:32]}"
            )
    try:
        cpu = max(int(os.cpu_count() or 4), 1)
    except Exception:  # noqa: BLE001 - CPU 信息不可用时按 4 核
        cpu = 4
    try:
        available = int(psutil.virtual_memory().available)
    except Exception:  # noqa: BLE001 - 内存信息不可用时只用 CPU 约束
        available = 0
    by_cpu = max(8, cpu * 1024)
    by_memory = (
        max(8, available // _DOWNLOAD_THREAD_MEMORY_PER_THREAD)
        if available > 0 else _DOWNLOAD_THREAD_MAX
    )
    return max(8, min(_DOWNLOAD_THREAD_MAX, by_cpu, by_memory))


_DOWNLOAD_THREAD_LIMIT = download_thread_limit()
_DOWNLOAD_THREAD_SLOTS = threading.BoundedSemaphore(_DOWNLOAD_THREAD_LIMIT)


def _start_download_thread(target: Callable[..., None], *args: Any) -> threading.Thread:
    """
    先取得进程级下载线程名额再启动线程，线程退出时归还名额。

    名额在 ``start()`` 之前获取，避免 12 文件 × 512 线程先创建 6000 个
    阻塞线程再靠信号量限流；同时保证真正活跃的下载线程不超过上限。

    :param target: 线程入口
    :param args: 传给入口的位置参数
    :return: 已启动的线程
    """
    _DOWNLOAD_THREAD_SLOTS.acquire()

    def run() -> None:
        """运行入口并在退出时释放进程级线程名额。"""
        try:
            target(*args)
        finally:
            _DOWNLOAD_THREAD_SLOTS.release()

    thread = threading.Thread(
        target=run, name="netdisk-download-chunk", daemon=True,
    )
    try:
        thread.start()
    except BaseException:
        _DOWNLOAD_THREAD_SLOTS.release()
        raise
    return thread


class _ChunkSlots:
    """
    全局在飞分片信号量，按可用内存惰性创建。

    首次进入时才读取系统可用内存，避免导入期阻塞与固定上限。
    """

    def __init__(self) -> None:
        """
        初始化惰性信号量占位。
        """
        self._lock = threading.Lock()
        self._semaphore: Optional[threading.BoundedSemaphore] = None

    def _get(self) -> threading.BoundedSemaphore:
        """
        返回进程级信号量，首次调用时按可用内存创建。

        :return: 在飞分片信号量
        """
        if self._semaphore is None:
            with self._lock:
                if self._semaphore is None:
                    available = psutil.virtual_memory().available
                    self._semaphore = threading.BoundedSemaphore(
                        inflight_limit(available)
                    )
        return self._semaphore

    def __enter__(self) -> None:
        """
        获取一个在飞名额。
        """
        self._get().acquire()

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        """
        释放一个在飞名额。
        """
        self._get().release()


# 全进程在飞分片上限：多任务、多文件各自开线程时，真正同时在飞的请求不超过该值。
_CHUNK_SLOTS = _ChunkSlots()


def _sanitize_url(url: str) -> str:
    """
    对直链中的方括号做最小转义，兼容 Python 3.14 更严格的 IPv6 URL 解析。

    合法 IPv6 主机（``[::1]``）保留；路径或查询中的方括号按 RFC 3986 编码。
    无法解析时方括号不可能是合法 IPv6 主机，直接编码后交给 HTTP 客户端重试。

    :param url: 原始直链
    :return: 可安全交给 requests 的直链
    """
    try:
        parts = urlsplit(url)
    except ValueError:
        logger.warning(
            f"网盘直链 URL 解析失败，按字面转义方括号后重试：{url.split('?', 1)[0][:120]}"
        )
        return url.replace("[", "%5B").replace("]", "%5D")
    if (
        "[" not in parts.path and "]" not in parts.path
        and "[" not in parts.query and "]" not in parts.query
    ):
        return url
    path = parts.path.replace("[", "%5B").replace("]", "%5D")
    query = parts.query.replace("[", "%5B").replace("]", "%5D")
    return urlunsplit((parts.scheme, parts.netloc, path, query, parts.fragment))


def _safe_urljoin(base_url: str, target: str) -> str:
    """
    安全拼接 HLS 地址，避免 Python 3.14 对未编码方括号抛出 IPv6 解析错误。

    :param base_url: 播放列表地址
    :param target: 相对或绝对子地址
    :return: 拼接后的地址
    """
    safe_base = _sanitize_url(base_url)
    safe_target = _sanitize_url(target)
    try:
        return urljoin(safe_base, safe_target)
    except ValueError:
        return urljoin(
            safe_base.replace("[", "%5B").replace("]", "%5D"),
            safe_target.replace("[", "%5B").replace("]", "%5D"),
        )


class DownloadError(Exception):
    """
    下载失败，异常消息为可直接展示的中文原因。
    """


class TransientFailure(Exception):
    """
    分片请求遇到可恢复的服务端错误（5xx / 429），应退避并刷新直链后重试。
    """


class RangeIgnored(Exception):
    """
    服务端忽略了 Range，需要回退单流。
    """


class DownloadCancelled(Exception):
    """
    下载被外部取消。
    """


class SingleStreamTimeout(DownloadError):
    """
    单流回退长时间没有新字节，看门狗已关闭挂死连接。
    """


class LinkExpired(Exception):
    """
    直链失效（403/412 或返回 HTML），需要刷新会话后重新取链。
    """


class NotHls(DownloadError):
    """
    直链被标记为 HLS，但返回内容不是 m3u8 播放列表。

    常见于网盘把视频预览地址直接返回为 MP4；调用方应回退普通分片下载。
    """


def _size_based_chunks(total: int) -> int:
    """
    按文件大小给出基础片数档位。

    :param total: 文件总字节数
    :return: 基础片数
    """
    if total < 50 * 1024 * 1024:
        return 8
    if total < 500 * 1024 * 1024:
        return 32
    return 64


def plan_chunk_count(total: int, threads: int) -> int:
    """
    计算分片数量。

    公式：min(max(按大小档位, 线程数×8), 总大小/256KB, 512)；小于 5MB 不分片。

    :param total: 文件总字节数
    :param threads: 并发连接数
    :return: 分片数量
    """
    if total <= MIN_SPLIT_SIZE:
        return 1
    by_size = _size_based_chunks(total)
    by_threads = max(int(threads), 1) * 8
    by_bytes = max(total // MIN_CHUNK_SIZE, 1)
    return max(min(max(by_size, by_threads), by_bytes, MAX_CHUNKS), 1)


def plan_chunks(total: int, threads: int) -> List[Tuple[int, int]]:
    """
    生成主池分片区间（闭区间）与弹性区起点。

    主池覆盖前 70% 字节并按固定块顺序下发，剩余 30% 由弹性区按需分配。

    :param total: 文件总字节数
    :param threads: 并发连接数
    :return: 主池区间列表，最后一项的结束位置即弹性区起点
    """
    if total <= MIN_SPLIT_SIZE:
        return [(0, total - 1)]
    count = plan_chunk_count(total, threads)
    main_count = max(int(count * MAIN_POOL_RATIO), 1)
    main_bytes = max(int(total * MAIN_POOL_RATIO), MIN_CHUNK_SIZE)
    chunk_size = max(main_bytes // main_count, MIN_CHUNK_SIZE)
    chunks: List[Tuple[int, int]] = []
    start = 0
    for _ in range(main_count):
        if start >= main_bytes:
            break
        end = min(start + chunk_size - 1, total - 1)
        chunks.append((start, end))
        start = end + 1
    if not chunks:
        chunks.append((0, total - 1))
    return chunks


class _Chunk:
    """
    单个分片的运行状态。
    """

    def __init__(self, index: int, start: int, end: int) -> None:
        """
        初始化分片状态。
        """
        self.index = index
        self.start = start
        self.end = end
        self.position = start
        self.response = None
        self.preempts = 0
        self.last_preempt = 0.0
        self.started_at = time.monotonic()
        self.last_bytes = start
        self.last_at = self.started_at
        self.speed = 0.0
        self.digest = hashlib.sha256()
        self.expected_digest = ""

    @property
    def size(self) -> int:
        """
        分片总字节数。
        """
        return self.end - self.start + 1

    @property
    def done(self) -> bool:
        """
        分片是否已完成。
        """
        return self.position > self.end


# 全局限速的实时来源：装配后限速队列按它刷新，配置改动无需重启任务即可生效。
_RATE_LIMIT_PROVIDER: Optional[Callable[[], int]] = None


def configure_rate_limit_provider(provider: Optional[Callable[[], int]]) -> None:
    """
    装配全局限速来源；未装配时沿用各下载器构造时传入的值。

    :param provider: 返回当前生效限速（字节/秒）的回调；None 表示解除装配
    """
    global _RATE_LIMIT_PROVIDER
    _RATE_LIMIT_PROVIDER = provider


@dataclass(slots=True)
class _RateWaiter:
    """
    一个等待全局限速预算的下载分片。

    :param size: 本次要放行的字节数
    :param event: 状态变化时唤醒等待线程
    :param stop_event: 调用方的停止信号
    :param state: queued、leading、granted 或 canceled
    :param deadline: 作为队首时的计划放行时刻
    :param generation: 预订时使用的限速代次
    """

    size: int
    event: threading.Event
    stop_event: Optional[threading.Event] = None
    state: str = "queued"
    deadline: float = 0.0
    generation: int = -1


class _RateLimiter:
    """
    进程级共享限速队列：整个下载器的所有任务、所有连接合计受同一个上限约束。

    历史实现由每个 ``ChunkedDownloader`` 自建一个桶，等于「每文件限速」，
    多文件并发时会成倍放大（3 文件各限 1MB/s 实测合计 3MB/s）；改成进程内
    单例后，任意任务与文件组合都受同一上限约束。装配了配置来源后，限速队列每
    两秒按当前配置刷新，改完限速不必等文件重开就生效。

    每个请求先进入 FIFO 队列，只有队首负责计时：它按当前限速等到自己的发送
    时段结束后，再把队首交给下一个请求。等待期间不占用调用线程去叠加
    ``sleep``，所以并发连接再多也只能按顺序领到自己的那一份预算，不会在
    1 秒后集体放行。
    """

    _shared: Optional["_RateLimiter"] = None
    _shared_lock = threading.Lock()
    # 配置刷新间隔：够快让改动几秒内生效，又不至于每个分片都读一次配置。
    _REFRESH_SECONDS = 2.0
    # 等待放行时检查停止信号的最长间隔。
    _WAIT_POLL_SECONDS = 0.25

    def __init__(self) -> None:
        """
        初始化空队列，限速值由使用方通过 ``set_limit`` 写入。
        """
        self._condition = threading.Condition()
        self._bytes_per_second = 0
        self._generation = 0
        self._active: Optional[_RateWaiter] = None
        self._queue: deque[_RateWaiter] = deque()
        self._closed = False
        self._refreshed_at = 0.0
        self._refresh_lock = threading.Lock()

    @classmethod
    def shared(cls) -> "_RateLimiter":
        """
        返回进程内共享桶。

        :return: 共享限速队列
        """
        if cls._shared is None:
            with cls._shared_lock:
                if cls._shared is None:
                    cls._shared = cls()
        return cls._shared

    @classmethod
    def reset_shared(cls) -> None:
        """
        丢弃共享桶，供测试隔离使用；生产路径不调用。
        """
        with cls._shared_lock:
            if cls._shared is not None:
                cls._shared.close()
            cls._shared = None

    @property
    def bytes_per_second(self) -> int:
        """
        当前生效的限速值，单位字节每秒；0 表示不限速。
        """
        return self._bytes_per_second

    def set_limit(self, limit_bytes: int) -> None:
        """
        更新限速值；变化时唤醒队首按新速率重算当前剩余等待。

        同一配置下的并发任务会写入相同值，此时不做任何重置。

        :param limit_bytes: 限速字节每秒，0 表示不限速
        """
        value = max(int(limit_bytes or 0), 0)
        with self._condition:
            if value == self._bytes_per_second:
                return
            self._bytes_per_second = value
            self._generation += 1
            if value <= 0:
                self._release_all_locked()
            self._condition.notify_all()

    def consume(self, size: int, stop_event: Optional[threading.Event] = None) -> None:
        """
        排队等待本次请求的发送时段，直到预算轮到它或收到停止信号。

        :param size: 本次写入的字节数
        :param stop_event: 外部停止信号；等待中置位时尽快返回
        """
        size = max(int(size or 0), 0)
        if size <= 0:
            return
        self._refresh_limit()
        with self._condition:
            if self._closed or self._bytes_per_second <= 0:
                return
            if stop_event is not None and stop_event.is_set():
                return
            waiter = _RateWaiter(size=size, event=threading.Event(), stop_event=stop_event)
            self._queue.append(waiter)
            if self._active is None:
                self._promote_next_locked()
        while waiter.state == "queued":
            waiter.event.wait()
        if waiter.state == "leading":
            self._lead(waiter)

    def _promote_next_locked(self) -> None:
        """
        把队首交给下一个未取消的请求；调用方必须持有条件锁。
        """
        while self._queue:
            waiter = self._queue.popleft()
            if waiter.state == "canceled":
                continue
            self._active = waiter
            waiter.state = "leading"
            waiter.event.set()
            return
        self._active = None

    def _lead(self, waiter: _RateWaiter) -> None:
        """
        由队首请求等待自己的发送时段，并在结束时把队首交给下一个请求。

        队首同时承担停止巡检：最多每 0.25 秒检查队首与队列里的停止信号，避免
        暂停任务还卡在长时间等待里。

        :param waiter: 当前队首请求
        """
        while True:
            with self._condition:
                if self._closed or waiter.state != "leading" or self._active is not waiter:
                    return
                self._cancel_stopped_locked()
                if waiter.state != "leading":
                    return
                rate = self._bytes_per_second
                if rate <= 0:
                    waiter.state = "granted"
                    self._active = None
                    self._promote_next_locked()
                    return
                now = time.monotonic()
                if waiter.deadline <= 0 or waiter.generation != self._generation:
                    waiter.deadline = now + waiter.size / rate
                    waiter.generation = self._generation
                remaining = waiter.deadline - now
                if remaining <= 0:
                    waiter.state = "granted"
                    self._active = None
                    self._promote_next_locked()
                    return
                self._condition.wait(timeout=min(remaining, self._WAIT_POLL_SECONDS))

    def _cancel_stopped_locked(self) -> None:
        """
        标记已停止的队首和排队请求；调用方必须持有条件锁。
        """
        if self._active is not None and self._active.stop_event is not None and self._active.stop_event.is_set():
            self._active.state = "canceled"
            self._active = None
            self._promote_next_locked()
        for waiter in self._queue:
            if waiter.state == "queued" and waiter.stop_event is not None and waiter.stop_event.is_set():
                waiter.state = "canceled"
                waiter.event.set()

    def _release_all_locked(self) -> None:
        """
        放行并清空全部等待者，用于关闭限速器或切换到不限速。
        """
        if self._active is not None:
            self._active.state = "granted"
            self._active = None
        while self._queue:
            waiter = self._queue.popleft()
            waiter.state = "granted"
            waiter.event.set()

    def close(self) -> None:
        """
        关闭限速器并放行所有等待者，供测试隔离与进程退出使用。
        """
        with self._condition:
            self._closed = True
            self._release_all_locked()
            self._condition.notify_all()

    def _refresh_limit(self) -> None:
        """
        按配置来源刷新限速值，最多每两秒一次。

        限速改动要能影响正在跑的下载，否则用户改完配置还得等文件重开才生效。
        """
        provider = _RATE_LIMIT_PROVIDER
        if provider is None:
            return
        with self._refresh_lock:
            now = time.monotonic()
            if now - self._refreshed_at < self._REFRESH_SECONDS:
                return
            self._refreshed_at = now
            try:
                value = int(provider() or 0)
            except Exception as error:  # noqa: BLE001 - 配置不可用时沿用当前值
                logger.warning(f"全局限速读取失败，沿用当前值：{type(error).__name__}")
                return
            if value != self._bytes_per_second:
                logger.info(f"全局限速调整为 {value / 1024 / 1024:.2f} MB/s（0 表示不限速）")
            self.set_limit(value)


def _is_too_many_files(error: BaseException) -> bool:
    """
    判断异常链里是否包含文件描述符耗尽（EMFILE）。

    容器默认 ``nofile=1024``，高并发时每个分片连接占一个 fd，超限后
    ``requests`` 会把它包成 ConnectionError，必须沿异常链识别。

    :param error: 原始异常
    :return: 命中 EMFILE 返回 True
    """
    seen: set[int] = set()
    current: Optional[BaseException] = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if getattr(current, "errno", None) == errno.EMFILE:
            return True
        if "too many open files" in str(current).lower():
            return True
        current = current.__cause__ or current.__context__
    return False


def _is_concurrent_close_error(error: BaseException) -> bool:
    """
    判断是否是并发关闭 response 触发的 ``NoneType.close`` 竞态。

    :param error: 待判断异常
    :return: 命中并发关闭竞态时返回 True
    """
    return isinstance(error, AttributeError) and "NoneType" in str(error) and "close" in str(error)


# watchdog 的抢占关闭与读取线程的 with 退出可能同时发生。http.client 的
# HTTPResponse.close 不是并发安全的：先拿 fp 再置 None，另一线程会拿到 None
# 并报 ``'NoneType' object has no attribute 'close'``。用一把锁让关闭串行。
_RESPONSE_CLOSE_LOCK = threading.Lock()


def _close_response(response: Any) -> None:
    """
    串行关闭流式响应，避免 watchdog 与读取线程并发 close。

    :param response: requests 响应对象
    """
    if response is None:
        return
    with _RESPONSE_CLOSE_LOCK:
        response.close()


@contextmanager
def _open_direct_stream(
    url: str, headers: Dict[str, str]
) -> Iterator[Optional[Response]]:
    """
    在全局分片配额内打开直连流式响应。

    :param url: 直链地址
    :param headers: 请求头
    :return: 流式响应上下文；请求失败时产出 None
    """
    with _CHUNK_SLOTS:
        try:
            stream = RequestUtils(timeout=30, proxies=_DIRECT_PROXIES).get_stream(
                _sanitize_url(url), headers=headers, raise_exception=True
            )
            response = stream.__enter__()
            try:
                yield response
            except BaseException as error:
                try:
                    with _RESPONSE_CLOSE_LOCK:
                        stream.__exit__(type(error), error, error.__traceback__)
                except Exception as close_error:  # noqa: BLE001
                    if not _is_concurrent_close_error(close_error):
                        raise
                    logger.debug(f"流式响应已被并发关闭：{close_error}")
                raise
            else:
                try:
                    with _RESPONSE_CLOSE_LOCK:
                        stream.__exit__(None, None, None)
                except Exception as close_error:  # noqa: BLE001
                    if not _is_concurrent_close_error(close_error):
                        raise
                    logger.debug(f"流式响应已被并发关闭：{close_error}")
        except Exception as error:  # noqa: BLE001
            if _is_too_many_files(error):
                raise DownloadError(
                    "文件描述符不足：请提高容器 nofile 上限或降低并发"
                ) from error
            raise


class ChunkedDownloader:
    """
    单文件分片下载器。

    使用绝对偏移写入目标文件，配合 ``<target>.plan.json`` 记录已完成区间，
    进程重启后从磁盘真实长度恢复。分片按序号轮换 ``links`` 中的直链源。
    """

    def __init__(self, target: Path, total: int, links: Sequence[DirectLink],
                 threads: int = 8, rate_limit_bytes: int = 0,
                 preempt: bool = True, buffer_size: int = READ_BUFFER,
                 retries: int = 3, preempt_bps: int = WATCHDOG_MIN_SPEED,
                 preempt_age_seconds: float = PREEMPT_MIN_ELAPSED,
                 refresh_seconds: int = 30, max_concurrency: int = 0,
                 on_progress: Optional[Callable[[float], None]] = None,
                 stop_event: Optional[threading.Event] = None,
                 single_stream: bool = False) -> None:
        """
        保存下载参数。

        :param target: 目标文件路径
        :param total: 文件总字节数
        :param links: 直链源集合，分片按序号轮换
        :param threads: 并发连接数
        :param rate_limit_bytes: 全局限速字节每秒
        :param preempt: 是否启用慢连接抢占
        :param buffer_size: 网络读缓冲大小
        :param retries: 分片重试次数
        :param preempt_bps: 慢连接判定阈值，单位字节每秒
        :param preempt_age_seconds: 慢连接判定时长
        :param refresh_seconds: 直链刷新节流，单位秒
        :param max_concurrency: 平台并发上限，0 表示不限制
        :param on_progress: 进度回调，参数为完成百分比
        :param stop_event: 外部停止信号
        :param single_stream: 是否整文件单流下载，为真时只用一条连接、不发 Range 分片请求
        """
        self.target = target
        self.total = total
        self.links: Tuple[DirectLink, ...] = tuple(links)
        self.threads = max(int(threads), 1)
        if max_concurrency > 0:
            self.threads = min(self.threads, int(max_concurrency))
        self.single_stream = bool(single_stream)
        if self.single_stream:
            # 单流平台不支持 Range 分片，整文件固定一条连接。
            self.threads = 1
        self.preempt = preempt
        self.buffer_size = max(int(buffer_size), 1024)
        self.retries = max(int(retries), 1)
        # 多分片并发写计划时共用一个临时文件，必须串行化，否则 rename 会互相覆盖。
        self._plan_lock = threading.Lock()
        self.preempt_bps = max(int(preempt_bps), 0)
        self.preempt_age = max(float(preempt_age_seconds), 0.0)
        self.refresh_seconds = max(int(refresh_seconds), 0)
        self.on_progress = on_progress
        self.stop_event = stop_event or threading.Event()
        # 单文件结束标记：只用于收尾看门狗，不能复用外部 stop_event，
        # 否则一个文件下完后会把任务级停止信号置位，导致下一个文件立刻被判为取消。
        self._done_event = threading.Event()
        # 内部异常中止信号：只用于让本文件其余分片停下，不能传给任务级暂停判断。
        self._abort = threading.Event()
        self.plan_path = target.with_suffix(target.suffix + ".plan.json")
        # 完成标记：预分配会让中断文件也等于目标大小，只有标记能证明真正下完。
        self.done_path = target.with_name(target.name + ".done")
        # 限速桶是进程级共享的：装配了配置来源时由它实时驱动，否则用本次构造值。
        self.limiter = _RateLimiter.shared()
        if _RATE_LIMIT_PROVIDER is None:
            self.limiter.set_limit(rate_limit_bytes)
        self._lock = threading.Lock()
        self._refresh_lock = threading.Lock()
        self._refreshed_at = 0.0
        self._link_generation = 0
        self._written = 0
        self._chunks: List[_Chunk] = []
        # 恢复得到的弹性区已完成区间（已排序、已合并），弹性区分配时按它跳过。
        self._restored: List[Tuple[int, int]] = []
        self._error: Optional[Exception] = None
        self._started_at = time.monotonic()
        self._fd: Optional[int] = None
        # 单流回退也要登记在飞响应并记录最后进展时间，供 watchdog 做无进展超时。
        self._single_stream_active: Optional[_Chunk] = None
        self._single_stream_progress_at = 0.0
        self._single_stream_stalled = threading.Event()

    # ---- 计划与恢复 ----

    def _load_plan(self) -> Dict[str, object]:
        """
        读取分片计划；文件大小不符时视为无效。
        """
        if not self.plan_path.exists():
            return {}
        try:
            plan = json.loads(self.plan_path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            return {}
        if not isinstance(plan, dict) or int(plan.get("total") or 0) != self.total:
            return {}
        return plan

    def _save_plan(self) -> None:
        """
        写回分片计划与已完成区间（含分片摘要，供恢复时校验）。
        """
        done = [
            [
                chunk.start,
                chunk.position - 1,
                chunk.expected_digest or chunk.digest.hexdigest(),
            ]
            for chunk in self._chunks
            if chunk.position > chunk.start
        ]
        payload = {"total": self.total, "chunks": len(self._chunks), "done": done}
        try:
            # 原子写：进程被杀时不会留下半截 JSON，避免恢复时把已下载数据清零。
            with self._plan_lock:
                temp = self.plan_path.with_suffix(".tmp")
                temp.write_text(json.dumps(payload), encoding="utf-8")
                temp.replace(self.plan_path)
        except Exception as err:  # noqa: BLE001
            logger.warn(f"写入下载计划失败：{err}")

    def _digest_range(self, start: int, end: int) -> str:
        """
        读取磁盘指定区间并计算 SHA-256。

        :param start: 起始偏移
        :param end: 结束偏移（含）
        :return: 十六进制摘要
        """
        handle = self._fd
        opened = None
        if handle is None:
            opened = os.open(self.target, os.O_RDONLY)
            handle = opened
        try:
            digest = hashlib.sha256()
            remaining = end - start + 1
            position = start
            while remaining > 0:
                data = os.pread(handle, min(self.buffer_size, remaining), position)
                if not data:
                    break
                digest.update(data)
                position += len(data)
                remaining -= len(data)
            return digest.hexdigest()
        finally:
            if opened is not None:
                os.close(opened)

    def _read_range(self, start: int, end: int) -> bytes:
        """
        读取磁盘指定区间的字节。

        :param start: 起始偏移
        :param end: 结束偏移（含）
        :return: 区间字节
        """
        if end < start:
            return b""
        fd = self._fd
        if fd is None:
            raise DownloadError("下载文件句柄已关闭")
        return os.pread(fd, end - start + 1, start)

    def _restore(self) -> None:
        """
        按计划与磁盘真实长度恢复已完成区间。

        只有磁盘上确实存在该区间的数据时才跳过；文件长度不足时先补齐到目标大小。
        """
        fd = self._fd
        if fd is None:
            raise DownloadError("下载文件句柄已关闭")
        disk_size = os.fstat(fd).st_size
        plan = self._load_plan()
        if not plan and disk_size:
            # 没有可用计划时，旧数据不可信，直接重置文件。
            os.ftruncate(fd, 0)
            disk_size = 0
        done = cast(List[Any], plan.get("done") or [])
        for chunk in self._chunks:
            for entry in done:
                start, end = int(entry[0]), int(entry[1])
                expected = str(entry[2]) if len(entry) > 2 else ""
                end = min(end, chunk.end)
                if start > chunk.end or end < chunk.start:
                    continue
                # 磁盘上没有这段数据、或摘要对不上时不能相信计划，必须重下。
                if disk_size < end + 1 or not expected:
                    continue
                digest = self._digest_range(start, end)
                if digest != expected:
                    continue
                chunk.position = max(chunk.position, end + 1)
                chunk.expected_digest = expected
                # 片内部分完成时，把磁盘上已有区间喂回增量摘要，续传后整体摘要才正确。
                if chunk.position <= chunk.end:
                    chunk.digest = hashlib.sha256()
                    chunk.digest.update(self._read_range(chunk.start, chunk.position - 1))
        if disk_size != self.total:
            os.ftruncate(fd, self.total)
        self._restore_elastic(done, disk_size)
        self._written = sum(chunk.position - chunk.start for chunk in self._chunks)

    def _restore_elastic(self, done: Sequence[Any], disk_size: int) -> None:
        """
        把计划中落在弹性区的已完成区间恢复为已完成分片。

        只有磁盘数据覆盖该区间、且摘要与计划记录一致时才采用；通过校验的相邻区间
        合并后生成一个已完成分片，供弹性区分配时跳过，避免重启后重下尾部字节。

        :param done: 计划中的已完成区间条目
        :param disk_size: 磁盘当前长度
        """
        if not self._chunks:
            return
        elastic_start = self._chunks[-1].end + 1
        if elastic_start >= self.total:
            return
        ranges: List[Tuple[int, int, str]] = []
        for entry in done:
            start, end = int(entry[0]), int(entry[1])
            expected = str(entry[2]) if len(entry) > 2 else ""
            if start < elastic_start:
                # 只处理完全落在弹性区的条目。跨边界条目由 _restore 按裁剪后的区间
                # 摘要校验（通常不匹配）后重下，这里保守跳过，避免误信半段数据。
                continue
            end = min(end, self.total - 1)
            if start > end or not expected or disk_size < end + 1:
                continue
            if self._digest_range(start, end) != expected:
                continue
            ranges.append((start, end, expected))
        if not ranges:
            return
        ranges.sort()
        merged: List[List[int]] = []
        for start, end, _expected in ranges:
            if merged and start <= merged[-1][1] + 1:
                merged[-1][1] = max(merged[-1][1], end)
                continue
            merged.append([start, end])
        digests = {(start, end): expected for start, end, expected in ranges}
        for start, end in merged:
            chunk = _Chunk(len(self._chunks), start, end)
            chunk.position = end + 1
            # 合并区间没有现成摘要：只有恰好等于单条条目时才能复用校验结果。
            chunk.expected_digest = digests.get((start, end)) or self._digest_range(start, end)
            self._chunks.append(chunk)
            self._restored.append((start, end))

    def _skip_restored(self, position: int) -> int:
        """
        跳过从当前位置开始的已完成弹性区区间。

        :param position: 当前分配位置
        :return: 不在任何已完成区间内的位置
        """
        for start, end in self._restored:
            if start > position:
                break
            if position <= end:
                return end + 1
        return position

    def _trim_before_restored(self, start: int, end: int) -> int:
        """
        把块尾裁剪到下一个已完成弹性区区间之前。

        :param start: 块起点
        :param end: 块终点（含）
        :return: 不与已完成区间重叠的块终点
        """
        for restored_start, _ in self._restored:
            if start < restored_start <= end:
                return restored_start - 1
        return end

    # ---- 下载 ----

    def run(self, url_provider: Callable[..., Sequence[DirectLink]]) -> None:
        """
        执行下载。

        :param url_provider: 返回直链集合的回调；传入 True 表示刷新会话后重新取链
        """
        if not self.links:
            self.links = tuple(url_provider())
        if not self.links:
            raise DownloadError("没有可用的下载直链")
        if self._already_complete():
            return
        self.target.parent.mkdir(parents=True, exist_ok=True)
        self._chunks = [
            _Chunk(index, start, end)
            for index, (start, end) in enumerate(plan_chunks(self.total, self.threads))
        ]
        if self.single_stream and self.total > 0:
            # 单流平台整文件一条连接，计划里只有一个覆盖全文件的区间。
            self._chunks = [_Chunk(0, 0, self.total - 1)]
        elastic_start = self._chunks[-1].end + 1 if self._chunks else self.total
        self._fd = os.open(self.target, os.O_RDWR | os.O_CREAT, 0o644)
        try:
            self._restore()
            self._report()
            watchdog = threading.Thread(target=self._watchdog, daemon=True)
            # 即使关闭慢连接抢占，也要有 watchdog 处理取消与单流回退挂死。
            watchdog.start()
            try:
                if self.single_stream:
                    self._run_single_stream(url_provider)
                else:
                    self._run_main(url_provider)
                    self._run_elastic(url_provider, elastic_start)
            except Exception:  # noqa: BLE001
                pass
            self._resolve_download_error(url_provider)
            if self._error is not None:
                raise self._error
            self._finalize_download()
        finally:
            # 任何退出路径都要停掉 watchdog，避免失败重试时累积后台线程。
            self._done_event.set()
            if self._fd is not None:
                os.close(self._fd)
                self._fd = None

    def _resolve_download_error(
        self, url_provider: Callable[..., Sequence[DirectLink]]
    ) -> None:
        """
        按单流/分片的失败语义收口下载错误：单流直接抛出，分片先补齐再回退单流。

        :param url_provider: 直链回调
        """
        if self.single_stream:
            return
        if isinstance(self._error, RangeIgnored):
            # 服务端忽略 Range：整任务回退单流，绝不为单个分片下载整文件。
            self._error = None
            self._abort.clear()
            self._fallback_single_stream(url_provider)
            return
        if self._error is None or isinstance(self._error, DownloadCancelled):
            return
        # 单片失败不再直接判整个文件失败：补缺一轮后可能恢复，也可能在弹性区
        # 再次失败；必须循环到成功或补缺轮数用尽，最后才回退单流。
        for _ in range(REFILL_MAX_ROUNDS):
            if self._error is None or isinstance(self._error, DownloadCancelled):
                return
            if isinstance(self._error, RangeIgnored):
                self._error = None
                self._abort.clear()
                self._fallback_single_stream(url_provider)
                return
            logger.warn(f"分片下载未完成，补齐缺失区间：{self._error}")
            self._refill_missing(url_provider)
            if self._error is None:
                covered = self._covered_end()
                if covered < self.total:
                    self._run_elastic(url_provider, covered)
            missing = [chunk for chunk in self._chunks if not chunk.done]
            if not missing and self._error is None:
                return
            if self._error is None:
                self._error = DownloadError(f"补齐缺失区间后仍有 {len(missing)} 个分片未完成")
        if isinstance(self._error, DownloadCancelled):
            return
        if self._error is not None:
            logger.warn(f"补齐缺失区间失败，回退单流：{self._error}")
            self._error = None
            self._abort.clear()
            self._fallback_single_stream(url_provider)

    def _finalize_download(self) -> None:
        """
        校验最终文件并落盘完成标记。

        :raises DownloadCancelled: 外部停止信号置位且仍有分片未完成
        """
        if self.stop_event.is_set() and any(not chunk.done for chunk in self._chunks):
            raise DownloadCancelled("下载已取消")
        try:
            self._verify()
        finally:
            self._done_event.set()
        self.done_path.write_text(str(self.total), encoding="utf-8")
        self._save_plan()
        self.plan_path.unlink(missing_ok=True)

    def _already_complete(self) -> bool:
        """
        判断任务是否已有可信任的完整文件。

        只有完成标记存在且文件长度匹配时才信任现有文件；预分配的中断文件不能跳过。

        :return: 文件已完整时返回 True
        """
        if self.total <= 0 or self.plan_path.exists() or not self.done_path.exists():
            return False
        try:
            if self.target.exists() and self.target.stat().st_size == self.total:
                if self.on_progress:
                    self.on_progress(100.0)
                return True
        except OSError:
            pass
        return False

    def _fallback_single_stream(
        self, url_provider: Callable[..., Sequence[DirectLink]]
    ) -> None:
        """
        以单流重试兜底 Range 被忽略或分片补齐失败的情况。

        :param url_provider: 直链回调
        """
        # 单流回退从文件头顺序重写整个文件，原主池/弹性区分片账本不再代表真实覆盖；
        # 重建为一个覆盖 [0,total) 的分片，成功后才能通过覆盖与摘要校验。
        self._chunks = (
            [_Chunk(0, 0, self.total - 1)] if self.total > 0 else []
        )
        self._restored = []
        self._written = 0
        chunk = self._chunks[0] if self._chunks else None
        attempts = 0
        while attempts < RANGE_IGNORED_TOLERANCE:
            attempts += 1
            try:
                self._single_stream(url_provider, chunk)
                self._error = None
                break
            except DownloadCancelled as err:
                self._error = err
                break
            except SingleStreamTimeout as err:
                self._error = err
                self._discard_stalled_single_stream()
                break
            except Exception as err:  # noqa: BLE001
                self._error = err
                self._abort.clear()

    def _run_single_stream(self, url_provider: Callable[..., Sequence[DirectLink]]) -> None:
        """
        以整文件单流方式下载，失败时记录异常由 ``run`` 统一抛出。

        单流平台不接受 Range 分片，整文件只保留一个覆盖全部字节的区间；
        重试与续传由 ``_single_stream`` 内部处理，这里的重试只兜底整体失败。

        :param url_provider: 直链回调
        """
        if not self._chunks:
            raise DownloadError("单流下载缺少下载区间")
        chunk = self._chunks[0]
        attempts = 0
        while attempts < RANGE_IGNORED_TOLERANCE:
            attempts += 1
            try:
                self._single_stream(url_provider, chunk)
                self._error = None
                return
            except DownloadCancelled as err:
                self._error = err
                return
            except SingleStreamTimeout as err:
                self._error = err
                self._discard_stalled_single_stream()
                return
            except Exception as err:  # noqa: BLE001
                self._error = err
                self._abort.clear()
            finally:
                # 响应已由上下文管理器关闭，清掉引用避免 watchdog 误判为在飞连接。
                chunk.response = None

    def _run_main(self, url_provider: Callable[..., Sequence[DirectLink]]) -> None:
        """
        下载主池分片。

        所有 worker 共享同一个待下载队列，谁先下完谁继续领下一个分片；
        不能先等首批全部结束再串行处理剩余分片，否则并发会掉到 1 路。
        """
        pending = [chunk for chunk in self._chunks if not chunk.done]
        if not pending:
            return
        workers = min(self.threads, len(pending))
        queue = list(pending)
        queue_lock = threading.Lock()

        def drain() -> None:
            """持续领取分片，直到队列取空或任务停止。"""
            while not self._halted:
                with queue_lock:
                    if not queue:
                        return
                    chunk = queue.pop(0)
                self._worker(chunk, url_provider)

        threads = [_start_download_thread(drain) for _ in range(workers)]
        for thread in threads:
            thread.join()

    def _run_elastic(self, url_provider: Callable[..., Sequence[DirectLink]], cursor: int) -> None:
        """
        下载弹性区：按剩余量动态切块，尾部收缩到 workers 均分。

        :param url_provider: 直链回调
        :param cursor: 弹性区起点
        """
        position = cursor
        while position < self.total and not self._halted:
            position = self._skip_restored(position)
            if position >= self.total:
                break
            remaining = self.total - position
            block = self._elastic_block()
            workers = min(self.threads, max(remaining // max(block, 1), 1))
            threads: List[threading.Thread] = []
            for _ in range(workers):
                position = self._skip_restored(position)
                left = self.total - position
                if left <= 0:
                    break
                size = min(block, left)
                if left < block * workers:
                    size = max(left // workers, TAIL_MIN)
                end = self._trim_before_restored(
                    position, min(position + size - 1, self.total - 1),
                )
                chunk = _Chunk(len(self._chunks), position, end)
                self._chunks.append(chunk)
                position = chunk.end + 1
                threads.append(_start_download_thread(self._worker, chunk, url_provider))
            for thread in threads:
                thread.join()

    def _elastic_block(self) -> int:
        """
        按当前实测吞吐估算弹性块大小：单 worker 约 5 秒的下载量。

        :return: 夹在 256KB–4MB 之间的块大小
        """
        elapsed = max(time.monotonic() - self._started_at, 1e-6)
        speed = self._written / elapsed if self._written else 0.0
        workers = max(self.threads, 1)
        block = int(speed / workers * ELASTIC_TARGET_SECONDS)
        return max(min(block, ELASTIC_MAX), ELASTIC_MIN)

    def _refill_missing(self, url_provider: Callable[..., Sequence[DirectLink]]) -> None:
        """
        对首轮失败后仍未完成的分片补下一轮。

        主池与弹性区共用同一个待办队列；任意分片再次失败会重新置位
        ``_abort``，本轮立即停止，由调用方决定是否回退单流。

        :param url_provider: 直链回调
        """
        missing = [chunk for chunk in self._chunks if not chunk.done]
        self._error = None
        self._abort.clear()
        if not missing:
            return
        queue = list(missing)
        queue_lock = threading.Lock()

        def drain() -> None:
            """持续领取缺失分片，直到补完或再次失败。"""
            while not self._halted:
                with queue_lock:
                    if not queue:
                        return
                    chunk = queue.pop(0)
                self._worker(chunk, url_provider)

        threads = [
            _start_download_thread(drain)
            for _ in range(min(self.threads, len(queue)))
        ]
        for thread in threads:
            thread.join()
        # 分片再次失败会让所有 drain 线程提前退出，队列里剩下的一并丢弃；
        # 补齐没做全必须显式判失败，否则会被当成已下载。
        still = [chunk for chunk in missing if not chunk.done]
        if still and self._error is None:
            self._error = DownloadError(f"补齐缺失区间后仍有 {len(still)} 个分片未完成")

    def _record_error(self, error: Exception) -> None:
        """
        记录首个分片异常并停止其余分片。

        :param error: 分片异常
        """
        with self._lock:
            if self._error is None:
                self._error = error
        # 内部中止只影响本文件的其余分片，不能置位任务级 stop_event，
        # 否则上层会把它当成用户暂停。
        self._abort.set()

    @property
    def _halted(self) -> bool:
        """
        外部暂停或内部异常中止，任一命中都需要停止分片循环。
        """
        return self.stop_event.is_set() or self._abort.is_set()

    def _worker(self, chunk: _Chunk, url_provider: Callable[..., Sequence[DirectLink]]) -> None:
        """
        下载单个分片，处理抢占与续传。
        """
        try:
            self._download_chunk(chunk, url_provider)
        except (RangeIgnored, DownloadCancelled) as err:
            self._record_error(err)
        except Exception as err:  # noqa: BLE001
            self._record_error(err)

    def _link_for(self, chunk: _Chunk) -> DirectLink:
        """
        按分片序号轮换直链源。

        :param chunk: 当前分片
        :return: 该分片使用的直链
        """
        if not self.links:
            raise DownloadError("没有可用的下载直链")
        return self.links[chunk.index % len(self.links)]

    def _refresh_links(self, url_provider: Callable[..., Sequence[DirectLink]],
                       force: bool = False,
                       seen_generation: Optional[int] = None) -> None:
        """
        节流刷新直链集合，同一任务在节流窗口内最多刷新一次。

        直链明确失效时必须绕过节流，否则在节流窗口内会反复重试同一条过期直链，
        最终把可恢复的失效误判为下载失败。多个分片同时失效时只刷新一次：
        ``seen_generation`` 与当前代际不一致说明其它分片已完成刷新。

        :param url_provider: 直链回调
        :param force: 是否绕过节流窗口
        :param seen_generation: 请求前看到的直链代际
        """
        with self._refresh_lock:
            if seen_generation is not None and seen_generation != self._link_generation:
                return
            now = time.monotonic()
            if not force and now - self._refreshed_at < self.refresh_seconds:
                return
            self._refreshed_at = now
            fresh = tuple(url_provider(True))
            if fresh:
                self.links = fresh
                self._link_generation += 1

    def _download_chunk(self, chunk: _Chunk, url_provider: Callable[..., Sequence[DirectLink]]) -> None:
        """
        执行分片下载循环。

        :param chunk: 当前分片
        :param url_provider: 直链回调
        """
        retries = 0
        while not chunk.done and not self._halted:
            generation = self._link_generation
            before = chunk.position
            link = self._link_for(chunk)
            headers = dict(link.headers)
            headers["Range"] = f"bytes={chunk.position}-{chunk.end}"
            try:
                with _open_direct_stream(link.url, headers) as response:
                    chunk.response = response
                    self._consume(chunk, response)
            except RangeIgnored:
                raise
            except LinkExpired as err:
                # 已经续传成功一段后再次失效，不应累计到旧连接的重试次数。
                retries = 1 if chunk.position > before else retries + 1
                if retries > self.retries:
                    raise DownloadError(f"分片 {chunk.index} 直链多次失效：{err}")
                # 直链与会话绑定，失效后必须刷新会话并重新取链，而不是重试旧 URL。
                self._refresh_links(url_provider, force=True, seen_generation=generation)
            except TransientFailure as err:
                retries = 1 if chunk.position > before else retries + 1
                limit = max(self.retries * 2, self.retries + 2)
                if retries > limit:
                    raise DownloadError(f"分片 {chunk.index} 重试次数超限：{err}")
                # 5xx/429 多为 CDN 节点或风控问题：退避并周期性换一条直链。
                if retries % 2 == 0:
                    self._refresh_links(url_provider, force=True, seen_generation=generation)
                time.sleep(min(0.5 * retries, 5.0))
            except Exception as err:  # noqa: BLE001
                if self._halted:
                    return
                retries = 1 if chunk.position > before else retries + 1
                if retries > self.retries:
                    raise DownloadError(f"分片 {chunk.index} 重试次数超限：{err}")
                logger.debug(f"分片 {chunk.index} 中断，从 {chunk.position} 续传：{err}")
                time.sleep(0.5 * retries)
            finally:
                chunk.response = None

    @staticmethod
    def _response_error(status: int, content_type: str) -> Optional[BaseException]:
        """
        按响应状态与内容类型判定分片请求的失败类型。

        :param status: HTTP 状态码
        :param content_type: 响应内容类型
        :return: 需要抛出的异常；正常分片响应返回 None
        """
        if "text/html" in content_type.lower():
            return LinkExpired("下载直链返回 HTML 页面")
        if status in (401, 403, 412):
            return LinkExpired(f"直链返回 HTTP {status}")
        if status == 200:
            return RangeIgnored()
        if status == 429 or 500 <= status < 600:
            return TransientFailure(f"分片请求失败：HTTP {status}")
        if status != 206:
            return DownloadError(f"分片请求失败：HTTP {status}")
        return None

    def _consume(self, chunk: _Chunk, response: Any) -> None:
        """
        读取响应并写入目标文件。

        :param chunk: 当前分片
        :param response: 流式响应
        """
        if response is None:
            raise DownloadError("下载请求失败：网络不可达")
        status = int(getattr(response, "status_code", 0) or 0)
        content_type = str(getattr(response, "headers", {}).get("Content-Type") or "")
        error = self._response_error(status, content_type)
        if error is not None:
            raise error
        headers = cast(Dict[str, Any], getattr(response, "headers", {}) or {})
        content_range = str(headers.get("Content-Range") or "")
        if not content_range or f"bytes {chunk.position}-" not in content_range:
            raise DownloadError(f"分片 {chunk.index} 的 Content-Range 不匹配：{content_range or '缺失'}")
        for data in response.iter_content(chunk_size=self.buffer_size):
            if self._halted:
                # 内部异常中止由首个错误负责上报，这里静默退出，避免把真实错误伪装成用户暂停。
                if self.stop_event.is_set():
                    raise DownloadCancelled("下载已取消")
                return
            if not data:
                continue
            if chunk.position + len(data) - 1 > chunk.end:
                data = data[: chunk.end - chunk.position + 1]
            fd = self._fd
            if fd is None:
                raise DownloadError("下载文件句柄已关闭")
            os.pwrite(fd, data, chunk.position)
            chunk.position += len(data)
            chunk.digest.update(data)
            with self._lock:
                self._written += len(data)
            self.limiter.consume(len(data), self.stop_event)
            self._report()
            if chunk.done:
                chunk.expected_digest = chunk.digest.hexdigest()
                self._save_plan()
                return
        if not chunk.done:
            raise DownloadError(f"分片 {chunk.index} 提前结束，剩余 {chunk.end - chunk.position + 1} 字节")

    def _single_stream(self, url_provider: Callable[..., Sequence[DirectLink]],
                       chunk: Optional[_Chunk] = None) -> None:
        """
        整文件单流下载，服务端忽略 Range 时的回退路径也复用它。

        连接提前断开时按已写字节续传（带 Range），避免整文件重下；只有重试次数
        耗尽仍不足目标大小时才判失败。

        :param url_provider: 直链回调
        :param chunk: 需要登记在飞响应的整文件区间；为 None 表示不参与 watchdog 抢占
        """
        self._begin_single_stream(chunk)
        retries = 0
        position = 0
        last_max = -1
        try:
            while True:
                if self._halted:
                    # 挂死连接被 watchdog 关闭或外部取消后，不要在下一轮重新发起请求。
                    if self.stop_event.is_set():
                        raise DownloadCancelled("下载已取消")
                    raise DownloadError("单流回退被内部异常中止")
                link = self.links[0] if self.links else None
                if link is None:
                    raise DownloadError("单流回退失败：没有可用直链")
                try:
                    position = self._stream_attempt(link, position, chunk)
                    if chunk is not None:
                        chunk.response = None
                    if self._single_stream_stalled.is_set():
                        raise SingleStreamTimeout("单流回退无进展超时")
                    if position >= self.total:
                        break
                    if position <= last_max:
                        # 同一位置反复拿到同样长度的错误页，继续重试只会写坏文件。
                        raise DownloadError(
                            f"单流回退无进展：{position}/{self.total} 字节"
                        )
                    last_max = max(last_max, position)
                    retries += 1
                    if retries > self.retries:
                        raise DownloadError("单流回退下载长度不足")
                    logger.warn(
                        f"单流回退提前结束：已写 {position}/{self.total} 字节，准备续传"
                    )
                    self._refresh_links(url_provider)
                except (DownloadCancelled, DownloadError):
                    raise
                except Exception as err:  # noqa: BLE001
                    if self._single_stream_stalled.is_set():
                        raise SingleStreamTimeout("单流回退无进展超时") from err
                    retries += 1
                    if retries > self.retries:
                        raise DownloadError(f"单流回退失败：{err}")
                    logger.warn(f"单流回退异常，准备续传：{type(err).__name__}")
                    self._refresh_links(url_provider)
            for item in self._chunks:
                item.position = item.end + 1
                item.expected_digest = self._digest_range(item.start, item.end)
        finally:
            self._finish_single_stream(chunk)

    def _begin_single_stream(self, chunk: Optional[_Chunk]) -> None:
        """
        初始化单流回退登记与无进展计时状态。

        :param chunk: 需要登记在飞响应的整文件区间；为 None 表示不参与 watchdog 抢占
        """
        if chunk is not None:
            chunk.position = 0
            chunk.response = None
            chunk.expected_digest = ""
            chunk.digest = hashlib.sha256()
            chunk.preempts = 0
            chunk.last_preempt = 0.0
            chunk.started_at = time.monotonic()
            chunk.last_bytes = 0
            chunk.last_at = chunk.started_at
            chunk.speed = 0.0
            self._single_stream_active = chunk
            self._single_stream_progress_at = chunk.started_at
        self._single_stream_stalled.clear()

    def _finish_single_stream(self, chunk: Optional[_Chunk]) -> None:
        """
        清理单流回退的飞响应登记，不改变已写入文件。

        :param chunk: 本次单流回退使用的整文件区间
        """
        if chunk is not None:
            chunk.response = None
            if self._single_stream_active is chunk:
                self._single_stream_active = None

    def _discard_stalled_single_stream(self) -> None:
        """
        单流无进展超时后保留 .plan 证据，清理残缺目标与 .done，下次重试重新取链。
        """
        self._save_plan()
        for path in (self.target, self.done_path):
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass

    def _stream_attempt(self, link: DirectLink, position: int,
                        chunk: Optional[_Chunk]) -> int:
        """
        发起一次整文件流式请求并写入已收到的字节。

        :param link: 本次使用的直链
        :param position: 已写字节数，即本次请求的起始偏移
        :param chunk: 需要登记在飞响应的整文件区间；为 None 表示不参与 watchdog 抢占
        :return: 写入后的最新偏移
        """
        headers = dict(link.headers)
        headers.pop("Range", None)
        if position > 0:
            headers["Range"] = f"bytes={position}-"
        with _open_direct_stream(link.url, headers) as response:
            if response is None:
                raise DownloadError("单流回退失败：响应异常")
            if chunk is not None:
                # 登记在飞响应：watchdog 才能关闭挂死的连接并触发续传。
                chunk.response = response
                self._single_stream_progress_at = time.monotonic()
            position = self._validate_stream_response(response, position)
            return self._write_stream_body(response, position, chunk)

    def _validate_stream_response(self, response: Any, position: int) -> int:
        """
        校验单流响应状态与内容类型，必要时截断旧尾部并从头写入。

        :param response: 流式响应
        :param position: 已写字节数
        :return: 校验后的写入起始偏移
        """
        status = int(getattr(response, "status_code", 0) or 0)
        if position > 0 and status == 200:
            # 服务端忽略 Range，只能从头覆盖写；必须截断旧尾部，
            # 否则会得到「新前半 + 旧后半」的损坏文件。
            logger.info("单流续传被忽略 Range，截断后从头下载")
            fd = self._fd
            if fd is None:
                raise DownloadError("下载文件句柄已关闭")
            os.ftruncate(fd, 0)
            position = 0
        elif status not in (200, 206):
            raise DownloadError("单流回退失败：响应异常")
        response_headers = cast(Dict[str, Any], getattr(response, "headers", {}) or {})
        content_type = str(response_headers.get("Content-Type") or "").lower()
        if any(
            marker in content_type
            for marker in ("text/html", "application/json", "text/plain",
                           "text/xml", "application/xml")
        ):
            raise DownloadError(f"单流回退失败：直链返回非视频内容（{content_type}）")
        # 200 只说明服务端忽略了 Range；先写入已收到的字节，再用
        # Range 续传。若下一轮仍在同一位置（错误页/截断流），由
        # 下面的「无进展」检查快速失败，避免把错误页反复写进文件。
        try:
            content_length = int(response_headers.get("Content-Length") or 0)
        except (TypeError, ValueError):
            content_length = 0
        if position == 0 and content_length and content_length < self.total * 0.5:
            raise DownloadError(
                f"单流回退直链长度不足：Content-Length "
                f"{content_length}/{self.total}，疑似预览/试看流"
            )
        self._written = position
        return position

    def _write_stream_body(self, response: Any, position: int,
                           chunk: Optional[_Chunk]) -> int:
        """
        顺序写入流式响应体，并同步已写偏移与进度。

        :param response: 流式响应
        :param position: 起始写入偏移
        :param chunk: 需要同步进度的整文件区间
        :return: 写入后的最新偏移
        """
        for data in response.iter_content(chunk_size=self.buffer_size):
            if self._halted:
                if self.stop_event.is_set():
                    raise DownloadCancelled("下载已取消")
                raise DownloadError("单流回退被内部异常中止")
            if not data:
                continue
            fd = self._fd
            if fd is None:
                raise DownloadError("下载文件句柄已关闭")
            os.pwrite(fd, data, position)
            position += len(data)
            if chunk is not None:
                # watchdog 按区间进度计算速度，必须同步已写位置。
                chunk.position = position
                self._single_stream_progress_at = time.monotonic()
            with self._lock:
                self._written = position
            self.limiter.consume(len(data), self.stop_event)
            self._report()
        return position

    # ---- 监控与校验 ----

    def _report(self) -> None:
        """
        回调下载进度。
        """
        if not self.on_progress or not self.total:
            return
        self.on_progress(min(self._written / self.total * 100, 100.0))

    def _watchdog(self) -> None:
        """
        周期性采样分片速度并抢占慢连接。
        """
        while not self._done_event.wait(WATCHDOG_INTERVAL):
            if self.stop_event.is_set():
                # 单流只有一条连接：取消时必须主动关闭挂死的响应，否则 run 无法返回。
                self._close_inflight_responses()
                return
            if self._abort.is_set():
                # 内部异常中止会被 _refill_missing / _fallback_single_stream 清除，
                # watchdog 不能像外部取消那样退出，否则回退单流会失去无进展超时保护。
                continue
            now = time.monotonic()
            rate_limited = self.limiter.bytes_per_second > 0
            single = self._single_stream_active
            if (
                not rate_limited
                and single is not None
                and single.response is not None
                and not single.done
            ):
                timeout = (
                    min(PREEMPT_TAIL_ELAPSED, self.preempt_age)
                    if self.preempt_age > 0 else PREEMPT_TAIL_ELAPSED
                )
                if now - self._single_stream_progress_at >= timeout:
                    if not self._single_stream_stalled.is_set():
                        self._single_stream_stalled.set()
                        logger.warning(
                            f"单流回退无进展超时，关闭挂死连接："
                            f"{self.target.name}（{timeout:g}s 未推进）"
                        )
                    self._close_inflight_responses()
                    continue
            if not self.preempt:
                # 单流也会启动 watchdog 以便取消时关闭挂死连接，但不做慢连接抢占。
                continue
            if rate_limited:
                # 全局限速由整个进程的 FIFO 队列分配预算：分片会被 12KiB/s 的绝对线
                # 误杀，单流的 3 秒无进展也可能只是排队等预算，不是连接挂死。
                # 限速期间不做这些超时判断，只保留 stop_event 的取消关闭；恢复不限速后恢复。
                continue
            active = [
                chunk for chunk in self._chunks
                if chunk.response is not None and not chunk.done
            ]
            speeds = self._sample_chunk_speeds(active, now)
            if not speeds:
                continue
            average = sum(speeds) / len(speeds)
            threshold = max(self.preempt_bps, average / 2)
            tail = len(active) <= PREEMPT_TAIL_INFLIGHT
            min_elapsed = (
                min(PREEMPT_TAIL_ELAPSED, self.preempt_age) if tail else self.preempt_age
            )
            self._preempt_slow_chunks(active, threshold, min_elapsed, now)

    def _close_inflight_responses(self) -> None:
        """
        关闭全部在飞响应，让挂死的连接立即返回。
        """
        for chunk in self._chunks:
            response = chunk.response
            if response is None:
                continue
            try:
                _close_response(response)
            except Exception:  # noqa: BLE001
                pass

    @staticmethod
    def _sample_chunk_speeds(active: Sequence[_Chunk], now: float) -> List[float]:
        """
        按上次采样位置计算各分片的瞬时速度。

        :param active: 在飞分片
        :param now: 本次采样时间
        :return: 各分片的瞬时速度，单位字节每秒
        """
        speeds = []
        for chunk in active:
            delta = chunk.position - chunk.last_bytes
            elapsed = max(now - chunk.last_at, 1e-6)
            chunk.speed = delta / elapsed
            chunk.last_bytes = chunk.position
            chunk.last_at = now
            speeds.append(chunk.speed)
        return speeds

    def _preempt_slow_chunks(self, active: Sequence[_Chunk], threshold: float,
                             min_elapsed: float, now: float) -> None:
        """
        关闭低于阈值且已过冷却期的慢连接，交由重试路径重新取链。

        :param active: 在飞分片
        :param threshold: 本轮抢占的判定速度，单位字节每秒
        :param min_elapsed: 分片最小已运行时长，单位秒
        :param now: 本次采样时间
        """
        preempted = 0
        for chunk in active:
            if preempted >= PREEMPT_MAX_PER_ROUND:
                break
            if chunk.preempts >= PREEMPT_MAX_PER_CHUNK:
                continue
            if now - chunk.started_at < min_elapsed:
                continue
            if now - chunk.last_preempt < PREEMPT_COOLDOWN:
                continue
            if chunk.speed >= threshold:
                continue
            chunk.preempts += 1
            chunk.last_preempt = now
            preempted += 1
            # 只置标志位对挂住的连接无效，必须主动关闭在飞响应。
            response = chunk.response
            if response is not None:
                try:
                    _close_response(response)
                except Exception:  # noqa: BLE001
                    pass

    def _covered_end(self) -> int:
        """
        计算已登记分片从文件头起连续覆盖到的位置。

        预分配会把文件长度撑到目标大小，长度不能证明内容完整；只有分片区间首尾
        相接覆盖到文件末尾，才说明每个字节都有分片负责写入。

        :return: 连续覆盖到的结束位置（不含），从 0 起算
        """
        covered = 0
        for chunk in sorted(self._chunks, key=lambda item: item.start):
            if chunk.start > covered:
                break
            covered = max(covered, chunk.end + 1)
        return covered

    def _verify(self) -> None:
        """
        校验最终文件：长度、区间覆盖、分片摘要与写入完整性。

        :raises DownloadError: 长度不符、区间未连续覆盖整个文件、分片未完成或摘要不一致
        """
        if os.path.getsize(self.target) != self.total:
            raise DownloadError("下载文件长度与预期不一致")
        covered = 0
        ordered = sorted(self._chunks, key=lambda item: item.start)
        for chunk in ordered:
            if chunk.start != covered:
                raise DownloadError(f"下载区间不连续，{covered} 起的字节没有分片负责")
            if not chunk.done or not chunk.expected_digest:
                # 预分配让文件长度始终等于目标大小，未写入的区域读出来是零字节；
                # 不按分片状态判定的话，尾部空洞会被当成已下载而任务照常完成。
                raise DownloadError(f"分片 {chunk.index} 未完成，拒绝标记下载完成")
            covered = chunk.end + 1
        if covered != self.total:
            raise DownloadError(f"下载区间未覆盖完整文件，缺少 {self.total - covered} 字节")
        count = len(ordered) or 1
        for index, chunk in enumerate(ordered):
            actual = self._digest_range(chunk.start, chunk.end)
            if actual != chunk.expected_digest:
                raise DownloadError(f"分片 {chunk.index} 校验失败")
            # 大文件校验可能持续数十秒，按分片回报进度，避免任务卡在 99% 无反馈。
            if self.on_progress and index % 32 == 0:
                self.on_progress(99.0 + 1.0 * index / count)


# ---- HLS（m3u8）下载 ----
# 只做「解析播放列表 → 按序下载分片 → 按序合并为单文件」，不转码。
# 断点以分片序号记录：``<target>.hls.json`` 保存已完成片数与每片字节长度，
# ``<target>.hls.part`` 保存已合并的数据，恢复时按记录长度截断后继续。

_BANDWIDTH_PATTERN = re.compile(r"BANDWIDTH=(\d+)", re.IGNORECASE)
_MAP_PATTERN = re.compile(r'#EXT-X-MAP:.*?URI="([^"]+)"', re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class HlsPlaylist:
    """
    m3u8 播放列表的解析结果。

    :param segments: 媒体分片地址，已解析为绝对地址
    :param init_segments: 初始化分片地址（``EXT-X-MAP``），fMP4 流需要
    :param variant_url: 主播放列表选中的子播放列表地址；本身就是媒体列表时为空
    """

    segments: Tuple[str, ...] = ()
    init_segments: Tuple[str, ...] = ()
    variant_url: str = ""


def parse_m3u8(text: str, base_url: str) -> HlsPlaylist:
    """
    解析 m3u8 文本，支持相对地址与主播放列表。

    主播放列表存在多个 ``EXT-X-STREAM-INF`` 时按 BANDWIDTH 选最高码率子列表。

    :param text: m3u8 文本
    :param base_url: 播放列表地址，用于解析相对地址
    :return: 解析结果
    """
    lines = [line.strip() for line in str(text or "").splitlines()]
    variant = _pick_variant(lines, base_url)
    if variant:
        return HlsPlaylist(variant_url=variant)

    init_segments: List[str] = []
    segments: List[str] = []
    for line in lines:
        if not line:
            continue
        map_match = _MAP_PATTERN.match(line)
        if map_match:
            init_segments.append(_safe_urljoin(base_url, map_match.group(1)))
            continue
        if line.startswith("#EXT-X-KEY"):
            raise DownloadError("暂不支持加密 HLS（EXT-X-KEY），请改用其他分享")
        if line.startswith("#"):
            continue
        segments.append(_safe_urljoin(base_url, line))
    return HlsPlaylist(
        segments=tuple(segments),
        init_segments=tuple(init_segments),
    )


def _pick_variant(lines: Sequence[str], base_url: str) -> str:
    """
    从主播放列表中选择码率最高的子列表。

    :param lines: 去除首尾空白后的文本行
    :param base_url: 播放列表地址
    :return: 子播放列表绝对地址；不是主播放列表时为空
    """
    best_url = ""
    best_bandwidth = -1
    for index, line in enumerate(lines):
        if not line.upper().startswith("#EXT-X-STREAM-INF"):
            continue
        bandwidth_match = _BANDWIDTH_PATTERN.search(line)
        bandwidth = int(bandwidth_match.group(1)) if bandwidth_match else 0
        target = next(
            (item for item in lines[index + 1:] if item and not item.startswith("#")),
            "",
        )
        if not target:
            continue
        if bandwidth > best_bandwidth:
            best_bandwidth = bandwidth
            best_url = _safe_urljoin(base_url, target)
    return best_url


class HlsDownloader:
    """
    顺序下载并合并 HLS 分片。

    分片按序号轮换直链源，每片使用所属源的请求头；直链过期时通过
    ``url_provider(refresh=True)`` 重新取链。
    """

    def __init__(self, target: Path, links: Sequence[DirectLink],
                 retries: int = 3, buffer_size: int = READ_BUFFER,
                 rate_limit_bytes: int = 0,
                 on_progress: Optional[Callable[[float], None]] = None,
                 stop_event: Optional[threading.Event] = None) -> None:
        """
        保存下载参数。

        :param target: 目标文件路径
        :param links: 直链源集合
        :param retries: 单个分片的重试次数
        :param buffer_size: 网络读缓冲大小
        :param rate_limit_bytes: 全局限速字节每秒，与分片下载共用同一个桶
        :param on_progress: 进度回调，参数为完成百分比
        :param stop_event: 外部停止信号
        """
        self.target = target
        self.links: Tuple[DirectLink, ...] = tuple(links)
        self.retries = max(int(retries), 1)
        self.buffer_size = max(int(buffer_size), 1024)
        self.limiter = _RateLimiter.shared()
        if _RATE_LIMIT_PROVIDER is None:
            self.limiter.set_limit(rate_limit_bytes)
        self.on_progress = on_progress
        self.stop_event = stop_event or threading.Event()
        self.plan_path = target.with_suffix(target.suffix + ".hls.json")
        self.part_path = target.with_suffix(target.suffix + ".hls.part")
        self.done_path = target.with_name(target.name + ".done")

    def run(self, url_provider: Optional[Callable[..., Sequence[DirectLink]]] = None) -> None:
        """
        执行 HLS 下载并合并为单文件。

        :param url_provider: 返回直链集合的回调；传入 True 表示刷新后重新取链
        """
        if not self.links:
            raise DownloadError("没有可用的 HLS 直链")
        playlist = self._load_playlist(url_provider)
        segments = playlist.init_segments + playlist.segments
        if not segments:
            raise DownloadError("m3u8 中没有可下载的分片")
        done, sizes = self._load_plan(len(segments))
        offset = sum(sizes[:done])
        self.target.parent.mkdir(parents=True, exist_ok=True)
        if done and self.part_path.exists() and self.part_path.stat().st_size >= offset:
            mode = "r+b"
        else:
            done, sizes, offset = 0, [], 0
            mode = "wb"
        with open(self.part_path, mode) as handle:
            handle.truncate(offset)
            handle.seek(offset)
            for index in range(done, len(segments)):
                self._check_stop()
                data = self._fetch_segment(index, segments[index], url_provider)
                handle.write(data)
                handle.flush()
                sizes.append(len(data))
                done = index + 1
                self._save_plan(len(segments), done, sizes)
                self._report(done, len(segments))
        os.replace(self.part_path, self.target)
        self.done_path.write_text(str(self.target.stat().st_size), encoding="utf-8")
        self.plan_path.unlink(missing_ok=True)

    def _load_playlist(self, url_provider: Optional[Callable[..., Sequence[DirectLink]]]) -> HlsPlaylist:
        """
        下载并解析播放列表；主列表会继续下载选中的子列表。

        :param url_provider: 直链回调
        :return: 媒体播放列表
        """
        link = self.links[0]
        text = self._fetch_text(link, link.url, url_provider)
        if not text.lstrip().startswith("#EXTM3U"):
            raise NotHls("HLS 直链返回非 m3u8 内容")
        playlist = parse_m3u8(text, link.url)
        if playlist.variant_url:
            text = self._fetch_text(link, playlist.variant_url, url_provider)
            if not text.lstrip().startswith("#EXTM3U"):
                raise NotHls("HLS 子列表返回非 m3u8 内容")
            playlist = parse_m3u8(text, playlist.variant_url)
        return playlist

    def _link_for(self, index: int) -> DirectLink:
        """
        按分片序号轮换直链源。

        :param index: 分片序号
        :return: 该分片使用的直链
        """
        if not self.links:
            raise DownloadError("没有可用的 HLS 直链")
        return self.links[index % len(self.links)]

    def _fetch_text(self, link: DirectLink, url: str,
                    url_provider: Optional[Callable[..., Sequence[DirectLink]]]) -> str:
        """
        下载播放列表文本，直链失效时刷新一次。

        :param link: 当前直链
        :param url: 播放列表地址
        :param url_provider: 直链回调
        :return: 播放列表文本
        """
        data = self._fetch(link, url, url_provider)
        return data.decode("utf-8", errors="replace")

    def _fetch_segment(self, index: int, url: str,
                       url_provider: Optional[Callable[..., Sequence[DirectLink]]]) -> bytes:
        """
        下载单个分片，失败时按配置重试。

        :param index: 分片序号
        :param url: 分片地址
        :param url_provider: 直链回调
        :return: 分片字节
        """
        retries = 0
        while True:
            self._check_stop()
            link = self._link_for(index)
            try:
                return self._fetch(link, url, url_provider)
            except LinkExpired as err:
                retries += 1
                if retries > self.retries:
                    raise DownloadError(f"HLS 分片 {index} 直链多次失效：{err}") from err
                if url_provider is not None:
                    fresh = tuple(url_provider(True))
                    if fresh:
                        self.links = fresh
                time.sleep(0.2 * retries)
            except DownloadError:
                retries += 1
                if retries > self.retries:
                    raise
                time.sleep(0.5 * retries)

    def _fetch(self, link: DirectLink, url: str,
               url_provider: Optional[Callable[..., Sequence[DirectLink]]]) -> bytes:
        """
        发起一次 GET 并读取完整响应体。

        :param link: 当前直链
        :param url: 请求地址
        :param url_provider: 直链回调，未使用时保留统一签名
        :return: 响应体
        """
        del url_provider
        headers = dict(link.headers)
        with RequestUtils(timeout=30, proxies=_DIRECT_PROXIES).get_stream(
            _sanitize_url(url), headers=headers
        ) as response:
            if response is None:
                raise DownloadError("HLS 请求失败：网络不可达")
            status = int(getattr(response, "status_code", 0) or 0)
            content_type = str(getattr(response, "headers", {}).get("Content-Type") or "")
            if "text/html" in content_type.lower():
                raise LinkExpired("HLS 直链返回 HTML 页面")
            if status in (401, 403, 412):
                raise LinkExpired(f"HLS 直链返回 HTTP {status}")
            if status != 200:
                raise DownloadError(f"HLS 请求失败：HTTP {status}")
            chunks: List[bytes] = []
            for data in response.iter_content(chunk_size=self.buffer_size):
                if not data:
                    continue
                # HLS 与分片下载共用同一个限速桶；按块排队，不能整段读完再补睡。
                self.limiter.consume(len(data), self.stop_event)
                self._check_stop()
                chunks.append(data)
        data = b"".join(chunks)
        return data

    def _check_stop(self) -> None:
        """
        外部取消时抛出取消异常。
        """
        if self.stop_event.is_set():
            raise DownloadCancelled("下载已取消")

    def _load_plan(self, total: int) -> Tuple[int, List[int]]:
        """
        读取断点计划；分片总数或数据长度不匹配时重新开始。

        :param total: 本次分片总数
        :return: 已完成片数与每片字节长度
        """
        if not self.plan_path.exists() or not self.part_path.exists():
            return 0, []
        try:
            plan = json.loads(self.plan_path.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            return 0, []
        if not isinstance(plan, dict) or int(plan.get("total") or 0) != total:
            return 0, []
        done = max(int(plan.get("done") or 0), 0)
        sizes = [max(int(value), 0) for value in plan.get("sizes") or []]
        if done > total or len(sizes) < done:
            return 0, []
        return done, sizes[:done]

    def _save_plan(self, total: int, done: int, sizes: Sequence[int]) -> None:
        """
        原子写回断点计划。

        :param total: 分片总数
        :param done: 已完成片数
        :param sizes: 每片字节长度
        """
        payload = {"total": total, "done": done, "sizes": list(sizes)}
        try:
            temp = self.plan_path.with_suffix(".tmp")
            temp.write_text(json.dumps(payload), encoding="utf-8")
            temp.replace(self.plan_path)
        except Exception as err:  # noqa: BLE001
            logger.warn(f"写入 HLS 断点计划失败：{err}")

    def _report(self, done: int, total: int) -> None:
        """
        回报按片数计算的进度。

        :param done: 已完成片数
        :param total: 分片总数
        """
        if self.on_progress and total > 0:
            self.on_progress(min(done / total * 100.0, 100.0))
