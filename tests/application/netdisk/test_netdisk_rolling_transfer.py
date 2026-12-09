"""
验证滚动转存的空间口径：按实际待转存文件求和，而不是最大单文件乘并发数。

生产基线来自 2026-12-09 对 thntime.fun 的只读核对：夸克 12 号账号剩余
137058232228 字节，任务 1282097e 共 83 个文件、最大单文件 10757598812 字节。
旧口径把最大单文件乘 12 并发再留 20% 余量，判成空间不足，整批降级直连。
"""

from types import SimpleNamespace

import pytest

from app.application.netdisk import selection
from app.application.netdisk.accounts import NetdiskAccountService
from app.application.netdisk.contract import NetdiskAccountView
from app.application.netdisk.resolve import NetdiskResolveService
from app.domain.netdisk import (
    LinkPolicy,
    NetdiskError,
    NetdiskErrorCode,
    NetdiskPlatform,
    NetdiskTuning,
    ShareFile,
)
from app.modules.netdisk import _limit_workers, _peak_transfer_bytes

# 生产实测：账号总容量、已用容量与最大单文件大小，单位为字节。
_PROD_TOTAL = 225485783040
_PROD_USED = 88427550812
_PROD_FREE = _PROD_TOTAL - _PROD_USED
_MAX_FILE = 10757598812
# 83 个文件总 286699431095 字节，去掉最大单文件后按均值补齐。
_AVG_FILE = (286699431095 - _MAX_FILE) // 82
# 滚动转存的并发窗口。
_WINDOW = 12


@pytest.fixture(autouse=True)
def _clear_selection_state():
    """
    每个用例前后清空进程内账号冷却状态，避免用例互相影响。
    """
    selection.clear_selection_state()
    yield
    selection.clear_selection_state()


def _view(account_id: int, *, used: int, total: int) -> NetdiskAccountView:
    """
    构造账号脱敏投影。

    :param account_id: 账号主键
    :param used: 已用字节数
    :param total: 总字节数
    :return: 账号视图
    """
    return NetdiskAccountView(
        id=account_id,
        platform="quark",
        name=f"账号{account_id}",
        is_primary=False,
        status="active",
        quota_used=used,
        quota_total=total,
    )


class _QuotaAdapter:
    """
    只提供配额与平台策略的最小适配器，供空间检查直接使用。
    """

    platform = NetdiskPlatform.QUARK
    link_policy = LinkPolicy.DIRECT_WITH_FALLBACK
    drive_capabilities = SimpleNamespace(quota=True, browse=True, delete=True)

    def __init__(self, free: int, total: int) -> None:
        """
        保存构造用的剩余空间与总容量。

        :param free: 剩余字节数
        :param total: 总字节数
        """
        self._free = free
        self._total = total

    def quota(self, account) -> SimpleNamespace:
        """
        按构造值返回配额。

        :param account: 账号记录，此处不参与计算
        :return: 含 total 与 used 的配额对象
        """
        del account
        return SimpleNamespace(total=self._total, used=max(self._total - self._free, 0))


def _service(views, records) -> NetdiskResolveService:
    """
    用最小仓储构造取链服务。

    :param views: 账号视图列表
    :param records: 账号主键到记录的映射
    :return: 取链服务
    """

    class Store:
        """
        最小账号仓储。
        """

        def list_accounts(self, platform=None):
            """
            返回预置账号视图。

            :param platform: 平台标识，此处忽略
            :return: 账号视图列表
            """
            del platform
            return views

        def get_record(self, account_id: int):
            """
            返回预置账号记录。

            :param account_id: 账号主键
            :return: 账号记录或 None
            """
            return records.get(account_id)

    return NetdiskResolveService(
        accounts=NetdiskAccountService(Store()),
        settings=NetdiskTuning(auto_transfer=True, transfer_first=True),
    )


def test_rolling_peak_fits_production_free_space() -> None:
    """
    127.6GB 剩余空间下，83 个文件的滚动峰值仍能转存，不降级直连。
    """
    sizes = [_MAX_FILE] + [_AVG_FILE] * 82
    peak = sum(sorted(sizes, reverse=True)[:_WINDOW])
    adapter = _QuotaAdapter(free=_PROD_FREE, total=_PROD_TOTAL)
    record = SimpleNamespace(id=12, platform=NetdiskPlatform.QUARK, status="active")
    service = _service(
        [_view(12, used=_PROD_USED, total=_PROD_TOTAL)], {12: record},
    )
    file = ShareFile(file_id="f", name="a.mkv", size=_MAX_FILE)

    _current, allow, strategy = service._select_transfer_target(  # pylint: disable=protected-access
        adapter, file, record, int(peak * 1.2), _WINDOW, None, peak_bytes=peak,
    )

    assert allow is True
    assert strategy == "transfer"
    # 旧口径确实会把同一组数据判成不足，这条锁住反向验证的前提。
    assert _MAX_FILE * _WINDOW * 1.2 > _PROD_FREE


def test_rolling_peak_rejects_when_truly_insufficient() -> None:
    """
    可用空间连单个文件都放不下时仍然抛 SPACE_INSUFFICIENT。
    """
    adapter = _QuotaAdapter(free=5_000_000_000, total=_PROD_TOTAL)
    service = _service([], {})
    record = SimpleNamespace(id=12, platform=NetdiskPlatform.QUARK, status="active")
    file = ShareFile(file_id="f", name="a.mkv", size=_MAX_FILE)

    with pytest.raises(NetdiskError) as error:
        service._ensure_space(  # pylint: disable=protected-access
            adapter, file, record, concurrency=_WINDOW, peak_bytes=_MAX_FILE,
        )

    assert error.value.code is NetdiskErrorCode.SPACE_INSUFFICIENT


def test_worker_limit_keeps_full_concurrency_when_space_allows() -> None:
    """
    200GB 可用时 12 个 10.76GB 文件仍按 12 并发转存。
    """
    workers = _limit_workers(_WINDOW, [_MAX_FILE] * _WINDOW, 200_000_000_000)

    assert workers >= _WINDOW


def test_worker_limit_shrinks_when_space_is_tight() -> None:
    """
    空间只够放几个时并发跟着收缩，但不小于 1。
    """
    workers = _limit_workers(_WINDOW, [_MAX_FILE] * _WINDOW, _MAX_FILE * 3)

    assert 1 <= workers < _WINDOW


def test_peak_transfer_bytes_uses_actual_sizes() -> None:
    """
    峰值预算取实际最大的几个文件之和，不是最大单文件乘并发数。
    """
    pending = [
        ShareFile(file_id=str(index), name=f"{index}.mkv", size=size)
        for index, size in enumerate([_MAX_FILE] + [_AVG_FILE] * 9)
    ]

    peak = _peak_transfer_bytes(pending, 3)

    assert peak == _MAX_FILE + _AVG_FILE * 2
    assert peak < _MAX_FILE * 3
