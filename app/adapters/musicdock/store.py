"""
MusicDock 直接下载任务的轻量持久记录。

任务记录保存在配置目录的 musicdock_download_tasks.json，供下载历史、
整理轮询和进程重启后的任务查询共用。这里不保存站点密码或 Cookie。
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any, Optional

from app.foundation.environment import get_config_path
from app.runtime.log import logger

_LOCK = threading.RLock()
_FILENAME = "musicdock_download_tasks.json"


def _store_path() -> Path:
    """
    返回任务索引在配置目录中的路径。
    """
    return get_config_path() / _FILENAME


def _load() -> dict[str, dict[str, Any]]:
    """
    读取全部任务；文件缺失或损坏时返回空字典。
    """
    path = _store_path()
    if not path.exists():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except Exception as error:  # noqa: BLE001 - 损坏的任务索引不能阻断启动
        logger.warning(f"MusicDock 下载任务索引读取失败，已忽略：{error}")
        return {}
    if not isinstance(payload, dict):
        return {}
    return {
        str(key): value
        for key, value in payload.items()
        if isinstance(value, dict)
    }


def _save(tasks: dict[str, dict[str, Any]]) -> None:
    """
    原子写入任务索引。
    """
    path = _store_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".tmp")
    temp.write_text(
        json.dumps(tasks, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    temp.replace(path)


def all_tasks() -> list[dict[str, Any]]:
    """
    返回全部任务记录的副本。
    """
    with _LOCK:
        return [dict(item) for item in _load().values()]


def get_task(task_hash: str) -> Optional[dict[str, Any]]:
    """
    按任务哈希读取一条记录。
    """
    with _LOCK:
        item = _load().get(str(task_hash))
        return dict(item) if item else None


def upsert_task(record: dict[str, Any]) -> None:
    """
    新增或覆盖任务记录并更新时间戳。
    """
    task_hash = str(record.get("hash") or "")
    if not task_hash:
        return
    with _LOCK:
        tasks = _load()
        value = dict(record)
        value["hash"] = task_hash
        value["updated_at"] = time.time()
        value.setdefault("created_at", value["updated_at"])
        tasks[task_hash] = value
        _save(tasks)


def update_task(task_hash: str, **changes: Any) -> Optional[dict[str, Any]]:
    """
    局部更新任务字段并返回更新后的记录。
    """
    with _LOCK:
        tasks = _load()
        record = tasks.get(str(task_hash))
        if record is None:
            return None
        record.update(changes)
        record["updated_at"] = time.time()
        _save(tasks)
        return dict(record)


def delete_task(task_hash: str) -> None:
    """
    删除一条任务记录。
    """
    with _LOCK:
        tasks = _load()
        if tasks.pop(str(task_hash), None) is not None:
            _save(tasks)
