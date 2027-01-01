"""
网盘搜索校验结果的持久索引。

索引独立存放在配置目录的 SQLite 文件中，不修改业务数据库，不保存账号凭据；
键由站点、分享标识、媒体身份与质量规则版本组成，过期或规则变化后自动失效。
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from concurrent.futures import Future
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Tuple

from app.foundation.environment import get_config_path

# 索引文件名；与业务数据库分离，部署时只需挂载 config 目录。
_INDEX_FILENAME = "netdisk_search_index.sqlite3"
# 有效结果、明确失效、无法确认、质量不符的默认保留时间（秒）。
VERIFIED_TTL_SECONDS = 1800
INVALID_TTL_SECONDS = 600
UNDECIDABLE_TTL_SECONDS = 120
QUALITY_TTL_SECONDS = 600
# 当前质量规则版本；规则变化时递增，旧记录自然不再命中。
QUALITY_RULE_VERSION = "pansou-quality-v1"


@dataclass(frozen=True)
class SearchIndexEntry:
    """
    一条持久校验记录。

    :param state: verified / invalid / undecidable / quality
    :param detail: 分享文件树摘要；不包含分享令牌与账号凭据
    :param title: 校验时的候选标题，标题变化时不复用旧结论
    :param confirmed_at: 最近确认时间（Unix 秒）
    :param expires_at: 过期时间（Unix 秒）
    """

    state: str
    detail: Optional[Dict[str, Any]]
    title: str
    confirmed_at: float
    expires_at: float


class NetdiskSearchIndex:
    """
    线程安全的 SQLite 搜索校验索引，支持跨进程重启复用与单飞校验。

    每个线程使用独立连接，避免校验线程池并发读写时共享连接；
    写操作依赖 SQLite 自身锁，索引文件启用 WAL 与忙等待。
    """

    def __init__(self, path: Optional[Path] = None) -> None:
        """
        初始化索引文件路径并建表。

        :param path: 索引文件路径；为空时放在当前配置目录
        """
        self.path = Path(path) if path is not None else get_config_path() / _INDEX_FILENAME
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._local = threading.local()
        self._init_lock = threading.Lock()
        self._inflight: Dict[str, Future[Any]] = {}
        self._inflight_lock = threading.Lock()
        self._initialize()

    def _connection(self) -> sqlite3.Connection:
        """
        返回当前线程的 SQLite 连接，并按需建表。
        """
        connection = getattr(self._local, "connection", None)
        if connection is None:
            connection = sqlite3.connect(str(self.path), timeout=30)
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute("PRAGMA synchronous=NORMAL")
            connection.execute("PRAGMA busy_timeout=30000")
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS netdisk_search_index (
                    site_id TEXT NOT NULL,
                    share_key TEXT NOT NULL,
                    media_key TEXT NOT NULL,
                    rule_version TEXT NOT NULL,
                    state TEXT NOT NULL,
                    detail_json TEXT,
                    title TEXT NOT NULL,
                    confirmed_at REAL NOT NULL,
                    expires_at REAL NOT NULL,
                    PRIMARY KEY (site_id, share_key, media_key, rule_version)
                )
                """
            )
            connection.execute(
                "CREATE INDEX IF NOT EXISTS idx_netdisk_search_expiry "
                "ON netdisk_search_index (expires_at)"
            )
            connection.commit()
            self._local.connection = connection
        return connection

    def _initialize(self) -> None:
        """
        在主线程先建一次表，避免首次并发写入时重复建表。
        """
        with self._init_lock:
            self._connection()

    def get(
        self,
        *,
        site_id: str,
        share_key: str,
        media_key: str,
        rule_version: str,
        title: str,
    ) -> Optional[SearchIndexEntry]:
        """
        读取未过期且标题一致的校验记录。
        """
        row = self._connection().execute(
            """
            SELECT state, detail_json, title, confirmed_at, expires_at
            FROM netdisk_search_index
            WHERE site_id = ? AND share_key = ? AND media_key = ? AND rule_version = ?
            """,
            (site_id, share_key, media_key, rule_version),
        ).fetchone()
        if row is None:
            return None
        state, detail_json, stored_title, confirmed_at, expires_at = row
        if expires_at <= time.time() or stored_title != title:
            return None
        detail = json.loads(detail_json) if detail_json else None
        return SearchIndexEntry(
            state=state,
            detail=detail,
            title=stored_title,
            confirmed_at=float(confirmed_at),
            expires_at=float(expires_at),
        )

    def put(
        self,
        *,
        site_id: str,
        share_key: str,
        media_key: str,
        rule_version: str,
        state: str,
        detail: Optional[Dict[str, Any]],
        title: str,
        ttl_seconds: float,
    ) -> None:
        """
        写入或更新一条校验记录；详情中的分享令牌在落盘前移除。
        """
        now = time.time()
        stored_detail = self._sanitize_detail(detail)
        self._connection().execute(
            """
            INSERT INTO netdisk_search_index
                (site_id, share_key, media_key, rule_version, state, detail_json,
                 title, confirmed_at, expires_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(site_id, share_key, media_key, rule_version) DO UPDATE SET
                state = excluded.state,
                detail_json = excluded.detail_json,
                title = excluded.title,
                confirmed_at = excluded.confirmed_at,
                expires_at = excluded.expires_at
            """,
            (
                site_id,
                share_key,
                media_key,
                rule_version,
                state,
                json.dumps(stored_detail, ensure_ascii=False, separators=(",", ":")) if stored_detail else None,
                title,
                now,
                now + ttl_seconds,
            ),
        )
        self._connection().commit()

    @staticmethod
    def _sanitize_detail(detail: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        """
        只保留校验/质量判断所需的文件树摘要，移除分享令牌。
        """
        if not isinstance(detail, dict):
            return None
        allowed = {"alive", "file_size", "file_names", "_files", "truncated"}
        return {key: value for key, value in detail.items() if key in allowed}

    def singleflight(self, key: str, loader: Callable[[], Any]) -> Any:
        """
        同一键的并发调用只执行一次 loader，其余等待同一结果。
        """
        with self._inflight_lock:
            future = self._inflight.get(key)
            leader = future is None
            if leader:
                future = Future()
                self._inflight[key] = future
        if leader:
            try:
                result = loader()
            except BaseException as error:  # noqa: BLE001 - 需要把失败同步给等待方
                future.set_exception(error)
                raise
            else:
                future.set_result(result)
                return result
            finally:
                with self._inflight_lock:
                    self._inflight.pop(key, None)
        return future.result()

    def clear(self) -> None:
        """
        清空索引记录，供测试和隔离基准使用。
        """
        self._connection().execute("DELETE FROM netdisk_search_index")
        self._connection().commit()


_shared_index: Optional[NetdiskSearchIndex] = None
_shared_lock = threading.Lock()


def get_search_index() -> NetdiskSearchIndex:
    """
    返回当前配置目录对应的共享索引。
    """
    global _shared_index
    expected_path = get_config_path() / _INDEX_FILENAME
    if _shared_index is None or _shared_index.path != expected_path:
        with _shared_lock:
            if _shared_index is None or _shared_index.path != expected_path:
                _shared_index = NetdiskSearchIndex()
    return _shared_index


def reset_search_index() -> None:
    """
    丢弃进程内共享索引引用；测试切换配置目录后调用。
    """
    global _shared_index
    with _shared_lock:
        _shared_index = None
