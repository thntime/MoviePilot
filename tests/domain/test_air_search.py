"""
播出窗口纯函数的边界测试。

时间基准：2026-11-27 是周五，2026-11-28 是周六（ISO 周号 6），2026-11-29 是周日。
"""

from datetime import date, datetime, time, timedelta

import pytest

from app.domain.airwindow import (
    AIR_SEARCH_RETRY_MINUTES,
    AIR_SEARCH_WEEKDAY_WINDOW_HOURS,
    AIR_SEARCH_WINDOW_HOURS,
    air_search_window_open,
    parse_air_time,
    parse_air_weekdays,
    pending_episode_dates,
)

SATURDAY = date(2026, 11, 28)
FRIDAY = date(2026, 11, 27)
SUNDAY = date(2026, 11, 29)


def _at(day: date, hour: int, minute: int = 0) -> datetime:
    """
    构造本地朴素时间。
    """
    return datetime.combine(day, time(hour=hour, minute=minute))


def test_week_baseline_matches_expected_weekday() -> None:
    """
    基准日期本身的周号必须与用例假设一致，否则整套边界数字都会错位。
    """
    assert FRIDAY.isoweekday() == 5
    assert SATURDAY.isoweekday() == 6
    assert SUNDAY.isoweekday() == 7


def test_window_constants() -> None:
    """
    窗口与重试常量是裁决值，改动需要同步文档。
    """
    assert AIR_SEARCH_WINDOW_HOURS == 48
    assert AIR_SEARCH_RETRY_MINUTES == 15
    assert AIR_SEARCH_WEEKDAY_WINDOW_HOURS == 2


@pytest.mark.parametrize(
    "air_time,expected",
    [("00:00", time(0, 0)), ("11:00", time(11, 0)), ("23:59", time(23, 59)), ("7:00", None), ("24:00", None), ("", None), (None, None)],
)
def test_parse_air_time(air_time, expected) -> None:
    """
    时刻解析只接受两位数字的 24 小时制 HH:MM。
    """
    assert parse_air_time(air_time) == expected


@pytest.mark.parametrize(
    "value,expected",
    [("6", (6,)), ("7,6", (6, 7)), ("1,1,3", (1, 3)), ("0,8", ()), ("a", ()), ("", ()), (None, ())],
)
def test_parse_air_weekdays(value, expected) -> None:
    """
    兜底周几解析去重升序，并丢掉越界与非数字项。
    """
    assert parse_air_weekdays(value) == expected


def test_no_air_time_disables_window() -> None:
    """
    没配播出时刻等于没启用播出窗口，任何时间都放行。
    """
    assert air_search_window_open(_at(SATURDAY, 3), [(1, "2026-11-28")], None, None)
    assert air_search_window_open(_at(SATURDAY, 3), None, "6", "")


def test_pending_episodes_exclude_downloaded() -> None:
    """
    待搜集等于已播出集减去已入库集，note 为空时按全部未入库处理。
    """
    air_dates = [(1, "2026-11-21"), (2, "2026-11-28"), (3, "2026-12-05")]

    assert pending_episode_dates(air_dates, SUNDAY) == ((1, date(2026, 11, 21)), (2, date(2026, 11, 28)))
    assert pending_episode_dates(air_dates, SUNDAY, downloaded_episodes=[1, 2]) == ()
    # note 为空不能当成「全部已入库」，否则新订阅永远不搜
    assert len(pending_episode_dates(air_dates, SUNDAY, downloaded_episodes=[])) == 2


def test_pending_episodes_prefer_authoritative_aired_set() -> None:
    """
    有权威已播出集号时按集号判断，不再退回日期比较。
    """
    air_dates = [(1, "2026-11-21"), (2, "2026-12-05")]

    # 集 2 的日期在未来，但权威已播出集号说明它已播出
    assert pending_episode_dates(air_dates, SATURDAY, aired_episodes=[1, 2]) == (
        (1, date(2026, 11, 21)),
        (2, date(2026, 12, 5)),
    )
    assert pending_episode_dates(air_dates, SATURDAY, aired_episodes=[1]) == ((1, date(2026, 11, 21)),)


def test_calendar_window_boundaries() -> None:
    """
    日历来源的窗口是左闭右开：起点当刻放行，起点前 1 分钟与满 48 小时都拦截。
    """
    air_dates = [(1, "2026-11-28")]
    downloaded = [1]

    def _open(moment: datetime) -> bool:
        # 只保留「待搜集非空」这一前提：已入库集从 note 里拿掉
        return air_search_window_open(moment, air_dates, None, "11:00", downloaded_episodes=[])

    assert not _open(_at(SATURDAY, 10, 59))
    assert _open(_at(SATURDAY, 11))
    assert _open(_at(SATURDAY, 23, 59))
    assert _open(_at(SATURDAY, 11) + timedelta(hours=47, minutes=59))
    assert not _open(_at(SATURDAY, 11) + timedelta(hours=48))
    # 已入库后同一时刻立刻关窗
    assert not air_search_window_open(
        _at(SATURDAY, 12), air_dates, None, "11:00", downloaded_episodes=downloaded
    )


def test_window_closes_once_latest_episode_is_downloaded() -> None:
    """
    最新一集入库后待搜集为空，窗口必须关——这就是「搜到就停」。
    """
    air_dates = [(1, "2026-11-21"), (2, "2026-11-28")]
    assert air_search_window_open(
        _at(SATURDAY, 12), air_dates, None, "11:00", downloaded_episodes=[1]
    )
    assert not air_search_window_open(
        _at(SATURDAY, 12), air_dates, None, "11:00", downloaded_episodes=[1, 2]
    )


def test_window_reopens_when_next_episode_aired() -> None:
    """
    下一集播出并进入已播出集后，窗口重新打开。
    """
    air_dates = [(1, "2026-11-21"), (2, "2026-11-28"), (3, "2026-12-05")]
    downloaded = [1, 2]

    # 12-05 之前：203 还没播出，窗口关
    assert not air_search_window_open(
        _at(SATURDAY, 12), air_dates, None, "11:00", aired_episodes=[1, 2], downloaded_episodes=downloaded
    )
    # 12-05 11:00 之后：203 已播出，窗口开
    assert air_search_window_open(
        datetime(2026, 12, 5, 11, 0),
        air_dates,
        None,
        "11:00",
        aired_episodes=[1, 2, 3],
        downloaded_episodes=downloaded,
    )


def test_weekday_fallback_opens_only_without_pending() -> None:
    """
    周几兜底只在待搜集为空时开短窗，且触发点之后已入库就关。
    """
    # 待搜集为空 + 周六 11:30 + 没有 last_update：开
    assert air_search_window_open(_at(SATURDAY, 11, 30), [], "6", "11:00")
    # 触发点之后已经入库：关
    assert not air_search_window_open(
        _at(SATURDAY, 11, 30), [], "6", "11:00", last_update="2026-11-28 11:21:30"
    )
    # 入库时间在触发点之前：说明这一轮还没搜到，开
    assert air_search_window_open(
        _at(SATURDAY, 11, 30), [], "6", "11:00", last_update="2026-11-21 11:10:00"
    )
    # 超过 2 小时短窗：关
    assert not air_search_window_open(_at(SATURDAY, 13, 1), [], "6", "11:00")


def test_weekday_fallback_ignored_when_pending_exists() -> None:
    """
    还有待搜集时按日历口径判定，周几兜底不参与，避免绕过 48 小时止损。
    """
    air_dates = [(1, "2026-11-14")]
    # 日历触发点已过 48 小时，但周几刚好在短窗内：仍应关
    assert not air_search_window_open(
        _at(SATURDAY, 11, 30), air_dates, "6", "11:00", downloaded_episodes=[]
    )


def test_without_any_evidence_allow_search() -> None:
    """
    既没有任何分集日期、也没配周几时放行，宁可多搜不可漏搜。
    """
    assert air_search_window_open(_at(SATURDAY, 3), None, None, "11:00")
    assert air_search_window_open(_at(SATURDAY, 3), [], "", "11:00")
    assert air_search_window_open(_at(SATURDAY, 3), [(1, "not-a-date")], "9", "11:00")


def test_aware_now_is_converted_to_local_clock() -> None:
    """
    带时区的当前时间按服务器本地时钟参与比较。
    """
    local_tz = datetime.now().astimezone().tzinfo
    assert local_tz is not None
    air_dates = [(1, "2026-11-28")]
    aware = datetime.combine(SATURDAY, time(12, 0), tzinfo=local_tz)
    assert air_search_window_open(aware, air_dates, None, "11:00")
    earlier = datetime.combine(SATURDAY, time(10, 0), tzinfo=local_tz)
    assert not air_search_window_open(earlier, air_dates, None, "11:00")


def test_production_scenario_stops_idle_search() -> None:
    """
    生产复现：202 集全部入库、203 还没播出时，周日中午必须关窗。

    修复前这里返回 True，导致 11-28 11:21 入库后仍每 20 分钟空搜一轮、持续 23 小时。
    """
    air_dates = tuple((number, "2026-11-21") for number in range(1, 202)) + ((202, "2026-11-28"),)
    aired = tuple(range(1, 203))
    downloaded = tuple(range(1, 203))

    assert not air_search_window_open(
        _at(SUNDAY, 12),
        air_dates,
        "6",
        "11:00",
        aired_episodes=aired,
        downloaded_episodes=downloaded,
        last_update="2026-11-28 11:21:30",
    )
    # 同一时刻如果 202 还没入库，则仍应放行
    assert air_search_window_open(
        _at(SATURDAY, 11, 30),
        air_dates,
        "6",
        "11:00",
        aired_episodes=aired,
        downloaded_episodes=tuple(range(1, 202)),
        last_update="2026-11-21 11:10:00",
    )
