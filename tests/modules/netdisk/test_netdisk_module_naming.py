"""
网盘下载器的落盘命名、集数过滤与文件类型判断测试。
"""

import pytest

from app.domain.netdisk import NetdiskError, ShareFile
from app.modules.netdisk import NetdiskModule


def _file(name: str) -> ShareFile:
    """
    构造一个分享文件条目。
    """
    return ShareFile(file_id=name, name=name, size=1)


def test_episode_name_prefixes_bare_episode():
    """
    有目标季时裸集数文件名补 SxxExx 前缀，整理阶段才能识别；无季信息保持原样。
    """
    assert NetdiskModule._episode_name("164 4K.mkv", season=1) == "S01E164 164 4K.mkv"
    assert NetdiskModule._episode_name("01~4K.mp4", season=1) == "S01E001 01~4K.mp4"
    assert NetdiskModule._episode_name("164 4K.mkv") == "164 4K.mkv"


def test_episode_name_keeps_existing_marker_and_ambiguous_name():
    """
    已带季集标记或集数不唯一的文件名保持原样。
    """
    assert NetdiskModule._episode_name("仙逆 S01E164 4K.mkv") == "仙逆 S01E164 4K.mkv"
    assert NetdiskModule._episode_name("1917 2019 1080p.mkv") == "1917 2019 1080p.mkv"
    assert NetdiskModule._episode_name("花絮.mp4") == "花絮.mp4"


def test_collect_files_uses_trailing_number_in_season_directory():
    """
    三季分享里「少丨年B青天2/01.mp4」必须按目录季号补成 S02，不能丢在原文件名。
    """
    files = [
        ShareFile(
            file_id="s1",
            name="S01E01.mp4",
            size=10,
            path="[少年包青天][全1-3季]/少丨年B青天1/S01E01.mp4",
        ),
        ShareFile(
            file_id="s2",
            name="01.mp4",
            size=20,
            path="[少年包青天][全1-3季]/少丨年B青天2/01.mp4",
        ),
        ShareFile(
            file_id="s3",
            name="S03E001 x.mkv",
            size=30,
            path="[少年包青天][全1-3季]/少丨年B青天3/S03E001 x.mkv",
        ),
    ]

    selected = NetdiskModule()._collect_files(files, season=[1, 2, 3])

    assert [item.name for item in selected] == [
        "S01E01.mp4",
        "S02E001 01.mp4",
        "S03E001 x.mkv",
    ]
    assert len({item.name for item in selected}) == len(selected)


def test_collect_files_rejects_unresolved_multi_season_episode():
    """
    多季任务中无法从目录/文件名归季的裸集号必须失败，不能原样交给整理阶段。
    """
    files = [ShareFile(file_id="u", name="01.mp4", size=10, path="未知目录/01.mp4")]

    with pytest.raises(NetdiskError, match="01.mp4"):
        NetdiskModule()._collect_files(files, season=[1, 2, 3])


def test_season_from_path_reads_directory_number_but_rejects_year_and_resolution():
    """
    目录末尾的季号可识别；年份、分辨率等数字不能被误认成季号。
    """
    assert NetdiskModule._season_from_path("少丨年B青天2/01.mp4") == 2
    assert NetdiskModule._season_from_path("某剧 2/01.mp4") == 2
    assert NetdiskModule._season_from_path("2024/01.mp4") is None
    assert NetdiskModule._season_from_path("1080P/01.mp4") is None


def test_safe_filename_strips_leading_dot():
    """
    以点开头的文件名在 Linux 上是隐藏文件，落盘前必须去掉前导点并补下划线前缀，
    否则整理链路会按隐藏路径过滤掉整个任务。
    """
    from app.modules.netdisk import _safe_filename

    assert _safe_filename(".2024.2160p.BluRay.REMUX.HEVC.DTS-HD.MA.5.1.mkv") == (
        "_2024.2160p.BluRay.REMUX.HEVC.DTS-HD.MA.5.1.mkv"
    )
    assert _safe_filename("..hidden.mkv") == "_hidden.mkv"


def test_safe_filename_keeps_normal_name():
    """
    普通文件名原样返回，前导点处理不能改动正常资源。
    """
    from app.modules.netdisk import _safe_filename

    assert _safe_filename("阿诺拉.2024.2160p.mkv") == "阿诺拉.2024.2160p.mkv"
    assert _safe_filename("a.mkv") == "a.mkv"


def test_safe_filename_rejects_dot_only_name():
    """
    全是点的名字去掉前导点后为空，仍按非法文件名返回空串。
    """
    from app.modules.netdisk import _safe_filename

    assert _safe_filename("..") == ""
    assert _safe_filename("...") == ""


def test_filter_episodes_keeps_only_target_names():
    """
    有精确命中时只保留目标集数文件，无法解析集数的文件不再兜底。
    """
    files = [_file("剧名.S01E27.mkv"), _file("剧名.S01E28.mkv"), _file("剧名.S01E01.mkv"), _file("剧名.mkv")]
    kept = NetdiskModule._filter_episodes(files, {27, 28})
    names = {item.name for item in kept}
    assert names == {"剧名.S01E27.mkv", "剧名.S01E28.mkv"}


def test_filter_episodes_keeps_ambiguous_when_no_exact_hit():
    """
    目标季没有任何精确命中时，无法解析集数的文件作为兜底保留，避免漏集。
    """
    files = [_file("剧名.S01E01.mkv"), _file("剧名.mkv")]
    kept = NetdiskModule._filter_episodes(files, {27})
    names = {item.name for item in kept}
    assert names == {"剧名.mkv"}


def test_filter_episodes_keeps_all_without_target():
    """
    没有目标集数时保留全部文件。
    """
    files = [_file("a.mkv"), _file("b.mp4")]
    assert NetdiskModule._filter_episodes(files, None) == files


def test_filter_episodes_logs_target_and_selected_count(monkeypatch):
    """
    过滤时输出目标集数、分享文件数与选中数，便于订阅链路排查。
    """
    from app.modules import netdisk as netdisk_module

    messages = []
    monkeypatch.setattr(netdisk_module.logger, "info", lambda message: messages.append(message))
    files = [_file("剧名.S01E27.mkv"), _file("剧名.S01E01.mkv")]
    NetdiskModule._filter_episodes(files, {27})
    assert any("目标集数" in message and "选中 1 个" in message for message in messages)


def test_wanted_accepts_video_only():
    """
    只下载视频文件，压缩包与图片都不下载。
    """
    assert NetdiskModule._wanted("a.mkv") is True
    assert NetdiskModule._wanted("a.zip") is False
    assert NetdiskModule._wanted("a.jpg") is False


def test_instance_tuning_clamps_threads_to_platform_cap():
    """
    实例线程数不能突破平台硬上限（迅雷 8），非法限速回落为 0。
    """
    from types import SimpleNamespace

    from app.domain.netdisk import NetdiskPlatform

    config = SimpleNamespace(config={"threads": 9999, "rate_limit": 1024, "preempt": False, "multi_source": True})
    tuning = NetdiskModule._instance_tuning(config, NetdiskPlatform.XUNLEI)
    assert tuning.threads == 8
    assert tuning.rate_limit == 1024 * 1024
    assert tuning.preempt_enabled is False
    assert tuning.multi_source is True


def test_instance_tuning_keeps_defaults_without_overrides():
    """
    实例没有覆盖项时沿用系统默认值。
    """
    from types import SimpleNamespace

    from app.application.netdisk.resolve import NetdiskResolveService
    from app.domain.netdisk import NetdiskPlatform

    base = NetdiskResolveService().tuning
    tuning = NetdiskModule._instance_tuning(SimpleNamespace(config={}), NetdiskPlatform.QUARK)
    assert tuning.threads == base.threads
    assert tuning.rate_limit == base.rate_limit
