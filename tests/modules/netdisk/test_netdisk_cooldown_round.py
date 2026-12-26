"""
账号冷却整轮中止：只排一次 retry_wait，不把待下载文件逐个记成失败。
"""

import time
from pathlib import Path
from typing import Optional

import pytest

import app.modules.netdisk as netdisk_module
from app.application.netdisk import selection
from app.application.netdisk.contract import NetdiskTuning
from app.application.netdisk.resolve import ResolvedShare
from app.domain.netdisk import (
    NetdiskError,
    NetdiskErrorCode,
    NetdiskPlatform,
    ShareDetail,
    ShareFile,
    ShareRef,
)
from app.modules.netdisk import NetdiskModule, store


@pytest.fixture(autouse=True)
def _isolate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """把任务存储指向临时目录并清空进程内选择状态。"""
    monkeypatch.setenv("CONFIG_DIR", str(tmp_path))
    selection.clear_selection_state()
    yield
    selection.clear_selection_state()


class _WalkResolver:
    """只提供 walk 的最小取链替身，真正取链由被替换的 _download_one 模拟。"""

    def __init__(self, files):
        """保存固定文件列表。"""
        self._files = files
        self.tuning = NetdiskTuning(threads=1, max_tasks=4, auto_transfer=False)

    def walk(self, url: str, password: Optional[str], platform: NetdiskPlatform,
             max_depth: int = 3, share_token: str = "") -> ResolvedShare:
        """返回固定分享内容。"""
        del url, max_depth, share_token
        return ResolvedShare(
            ref=ShareRef(platform=platform, share_id="abc", password=password),
            detail=ShareDetail(title="剧名"),
            files=tuple(self._files),
        )


def test_rate_limited_round_stops_once_without_mass_failed_files(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    """全账号冷却时整轮中止，只排一次 retry_wait，failed_files 不增加。"""
    files = [ShareFile(file_id=str(i), name=f"{i:03d}.mkv", size=1) for i in range(1, 105)]
    resolver = _WalkResolver(files)
    monkeypatch.setattr(netdisk_module, "NetdiskResolveService", lambda **kwargs: resolver)
    monkeypatch.setattr(netdisk_module, "_max_account_cooldown_remaining", lambda platform: 60.0)
    module = NetdiskModule()
    calls = []

    def fail_download(*args, **kwargs) -> None:
        """模拟账号冷却时每个取链请求都抛 RATE_LIMITED。"""
        del args, kwargs
        calls.append(1)
        raise NetdiskError(
            NetdiskErrorCode.RATE_LIMITED,
            "quark 账号 quark 账号 冷却中，约 1 分钟后可重试",
        )

    monkeypatch.setattr(module, "_download_one", fail_download)
    old_failed = [{"name": "keep", "reason": "old"}]
    store.upsert_task("t-cool", {
        "state": "downloading",
        "files": [{"name": item.name, "size": 1} for item in files],
        "size": 104,
        "failed_files": old_failed,
        "retry_count": 1,
        "retryable": True,
        "partial": True,
    })

    before = time.time()
    module._run_task(  # pylint: disable=protected-access
        "t-cool", NetdiskPlatform.QUARK, "https://pan.quark.cn/s/abc", "abc", "",
        tmp_path, None, tuning=NetdiskTuning(max_tasks=4, threads=1, auto_transfer=False),
    )
    after = time.time()

    record = store.get_task("t-cool") or {}
    assert record["state"] == "retry_wait"
    assert before + 60 <= record["next_retry_at"] <= after + 62
    assert record["failed_files"] == old_failed
    assert record["retry_count"] == 1
    assert "冷却" in record["error"]
    assert 0 < len(calls) <= 4
