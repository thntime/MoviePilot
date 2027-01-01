"""
网盘候选后台校验任务的内存协调器。

搜索请求先拿到待确认候选，后台线程把校验通过的候选逐条发布出来；
协调器只保存短生命周期的进度与结果，不访问网络、数据库或磁盘。
"""

from __future__ import annotations

import copy
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional
from uuid import uuid4

from app.domain.context import TorrentInfo

# 已完成任务保留一段时间，供慢速轮询方取走尾部结果。
_JOB_TTL_SECONDS = 300


@dataclass
class _VerificationJob:
    """
    一次网盘搜索的后台校验任务。

    :param job_id: 任务标识
    :param site_id: 站点配置标识
    :param site_name: 站点名称
    :param page: 触发校验的站点页码
    :param created_at: 创建时的单调时钟
    :param items: 尚未被轮询方取走的已确认候选
    :param done: 后台校验是否已经结束
    :param kept_count: 校验通过的总数
    """

    job_id: str
    site_id: Optional[int]
    site_name: Optional[str]
    page: int
    created_at: float = field(default_factory=time.monotonic)
    items: List[TorrentInfo] = field(default_factory=list)
    done: bool = False
    kept_count: int = 0


class NetdiskVerificationHub:
    """
    管理短生命周期的网盘候选校验任务，支持逐条发布与轮询取走。

    任务只存在于当前进程内。调用方必须在任务结束或过期后停止轮询；
    协调器会定期清理过期任务，避免异常断开时长期占用内存。
    """

    _shared: Optional["NetdiskVerificationHub"] = None
    _shared_lock = threading.Lock()

    def __init__(self) -> None:
        """
        初始化任务表与跨线程锁。
        """
        self._jobs: Dict[str, _VerificationJob] = {}
        self._lock = threading.RLock()

    @classmethod
    def shared(cls) -> "NetdiskVerificationHub":
        """
        返回进程级共享协调器。
        """
        if cls._shared is None:
            with cls._shared_lock:
                if cls._shared is None:
                    cls._shared = cls()
        return cls._shared

    def create(
        self,
        *,
        site_id: Optional[int],
        site_name: Optional[str],
        page: int,
    ) -> str:
        """
        创建校验任务并返回任务标识。
        """
        job_id = uuid4().hex
        with self._lock:
            self._prune_locked()
            self._jobs[job_id] = _VerificationJob(
                job_id=job_id,
                site_id=site_id,
                site_name=site_name,
                page=page,
            )
        return job_id

    def publish(self, job_id: str, torrent: TorrentInfo) -> None:
        """
        发布一条已确认有效的候选副本，等待轮询方取走。
        """
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return
            job.items.append(copy.copy(torrent))

    def finish(self, job_id: str, kept_count: int) -> None:
        """
        标记任务结束，保留尚未取走的尾部结果。
        """
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return
            job.done = True
            job.kept_count = kept_count

    def poll(self, job_id: str) -> Dict[str, Any]:
        """
        取走任务自上次轮询以来发布的候选，并返回任务状态。
        """
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return {"done": True, "items": [], "site_id": None, "site_name": None, "page": 0, "kept_count": 0}
            items = job.items
            job.items = []
            result = {
                "done": job.done,
                "items": items,
                "site_id": job.site_id,
                "site_name": job.site_name,
                "page": job.page,
                "kept_count": job.kept_count,
            }
            if job.done:
                self._jobs.pop(job_id, None)
            return result

    def _prune_locked(self) -> None:
        """
        清理已结束且超过保留时间的任务。
        """
        now = time.monotonic()
        expired = [
            job_id
            for job_id, job in self._jobs.items()
            if job.done and now - job.created_at > _JOB_TTL_SECONDS
        ]
        for job_id in expired:
            self._jobs.pop(job_id, None)
