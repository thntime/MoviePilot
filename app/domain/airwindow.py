"""
订阅定时搜索的播出窗口判定。

定时搜索原本只按固定小时间隔执行；本模块提供纯函数，把「现在是否处在
播出之后的可搜索窗口内」这件事算清楚，供调度层在取到期订阅时过滤。
函数不读配置、不做 I/O，时间来源全部由调用方注入。
"""

from datetime import date, datetime, time, timedelta
from typing import Any, Optional, Sequence

# 触发点之后放开定时搜索的小时数：覆盖资源晚于播出数小时到一天才出现的常见情况，
# 又明显短于周更周期，避免整周空转
AIR_SEARCH_WINDOW_HOURS = 48

# 窗口内的默认重试间隔（分钟）：窗口只有 48 小时，按小时级间隔会把窗口耗在等下一次到期上，
# 取 15 分钟与调度器 5 分钟的扫描粒度对齐
AIR_SEARCH_RETRY_MINUTES = 15

# 周几兜底窗口（小时）：只在「一集都不缺」时用来兜住 TMDB 没及时更新的情况，
# 开得越短越不容易在同一集上反复空搜
AIR_SEARCH_WEEKDAY_WINDOW_HOURS = 2

# 播出时刻的合法形态：24 小时制两位数字
_AIR_TIME_SEPARATOR = ":"


def _local_naive(moment: datetime) -> datetime:
    """
    把带时区的时间换算到服务器本地时区，并去掉时区信息参与比较。

    播出日期只有日期语义，时刻由用户按本地时区填写，因此两侧必须落在同一本地时钟上。

    :param moment: 调用方给出的当前时间，可带时区也可不带
    :return: 服务器本地时区的朴素时间
    """
    if moment.tzinfo is None:
        return moment
    return moment.astimezone().replace(tzinfo=None)


def parse_air_time(value: Optional[str]) -> Optional[time]:
    """
    把 HH:MM 文本解析为时刻；空值或非法值返回 None。

    :param value: 订阅配置的播出时刻文本
    :return: 解析出的时刻，无法使用时为 None
    """
    if not value:
        return None
    text = value.strip()
    if len(text) != 5 or text[2] != _AIR_TIME_SEPARATOR:
        return None
    hours_text, minutes_text = text[:2], text[3:]
    if not (hours_text.isdecimal() and minutes_text.isdecimal()):
        return None
    hours, minutes = int(hours_text), int(minutes_text)
    if not (0 <= hours <= 23 and 0 <= minutes <= 59):
        return None
    return time(hour=hours, minute=minutes)


def parse_air_weekdays(value: Optional[str]) -> tuple[int, ...]:
    """
    把逗号分隔的 ISO 周号解析为去重升序元组；空值或非法值返回空元组。

    :param value: 订阅配置的兜底周几文本，1 为周一、7 为周日
    :return: 合法周号元组
    """
    if not value:
        return ()
    numbers: set[int] = set()
    for item in value.split(","):
        text = item.strip()
        if not text or not text.isdecimal():
            continue
        number = int(text)
        if 1 <= number <= 7:
            numbers.add(number)
    return tuple(sorted(numbers))


def season_air_dates(info: Any, season: Optional[int]) -> tuple[tuple[int, str], ...]:
    """
    取某一季各集的集号与播出日期。

    只读取识别结果里的分集事实，不做日期比较；未来集的过滤与「是否已入库」
    的差集都交给窗口判定，这样调用方拿到的是原样事实，判定口径集中在一处。

    :param info: 识别出的媒体信息，需要带 season_info
    :param season: 目标季号；为空时返回空元组
    :return: 该季各集的 (集号, air_date 文本)，缺集号或日期的集跳过
    """
    if season is None or info is None:
        return ()
    for season_info in getattr(info, "season_info", None) or ():
        if not isinstance(season_info, dict):
            continue
        number = season_info.get("season_number")
        try:
            if number is None or int(number) != int(season):
                continue
        except (TypeError, ValueError):
            continue
        episodes: list[tuple[int, str]] = []
        for episode in season_info.get("episodes") or ():
            if not isinstance(episode, dict):
                continue
            air_date = episode.get("air_date")
            episode_number = episode.get("episode_number")
            if not air_date or episode_number is None:
                continue
            try:
                episodes.append((int(episode_number), str(air_date)))
            except (TypeError, ValueError):
                continue
        return tuple(episodes)
    return ()


def _parse_air_date(value: str) -> Optional[date]:
    """
    把 YYYY-MM-DD 文本解析为日期；非法值返回 None。

    :param value: 播出日期文本
    :return: 解析出的日期，无法使用时为 None
    """
    try:
        return date.fromisoformat(value.strip())
    except (AttributeError, ValueError):
        return None


def pending_episode_dates(
    air_dates: Optional[Sequence[tuple[int, str]]],
    today: date,
    aired_episodes: Optional[Sequence[int]] = None,
    downloaded_episodes: Optional[Sequence[int]] = None,
) -> tuple[tuple[int, date], ...]:
    """
    取「已播出但尚未入库」的集，返回 (集号, 播出日期)。

    已播出优先用权威的已播出集号（由识别结果按分集日期或 last_episode_to_air 推断）；
    拿不到时退回「播出日期不晚于今天」。已入库取订阅的 note（提交下载即记账）。
    note 为空表示一集都没入库，不能当成「全部已入库」，否则新订阅永远不搜。

    :param air_dates: 该季各集的 (集号, 播出日期文本)
    :param today: 本地今天
    :param aired_episodes: 已播出的集号；为空时按日期判断
    :param downloaded_episodes: 已入库（已提交下载）的集号
    :return: 待搜集的 (集号, 播出日期)
    """
    aired = {int(item) for item in (aired_episodes or ())}
    downloaded = {int(item) for item in (downloaded_episodes or ())}
    pending: list[tuple[int, date]] = []
    for item in air_dates or ():
        try:
            number, value = item
            number = int(number)
        except (TypeError, ValueError):
            continue
        parsed = _parse_air_date(str(value))
        if parsed is None:
            continue
        if aired:
            if number not in aired:
                continue
        elif parsed > today:
            continue
        if number in downloaded:
            continue
        pending.append((number, parsed))
    return tuple(pending)


def _has_usable_air_date(air_dates: Optional[Sequence[tuple[int, str]]]) -> bool:
    """
    判断分集日期里是否存在至少一个可解析的日期。

    用来区分「拿不到播出信息」与「拿到了但一集都不缺」：前者要放行，
    后者必须关窗，否则脏数据会让订阅永久不搜。

    :param air_dates: 该季各集的 (集号, 播出日期文本)
    :return: 是否有可用日期
    """
    for item in air_dates or ():
        try:
            _, value = item
        except (TypeError, ValueError):
            continue
        if _parse_air_date(str(value)) is not None:
            return True
    return False


def _parse_update_time(value: Optional[str]) -> Optional[datetime]:
    """
    把订阅的 last_update 文本解析为本地朴素时间。

    写入方用本地时钟格式化，历史值也可能带时区；统一换算到本地时钟再比较，
    无法解析时返回 None，由调用方按「还没搜到」处理。

    :param value: last_update 文本
    :return: 本地朴素时间，无法解析时为 None
    """
    if not value:
        return None
    try:
        return _local_naive(datetime.fromisoformat(value.strip()))
    except (AttributeError, TypeError, ValueError):
        return None


def _latest_weekday_trigger(
    now: datetime,
    weekdays: Sequence[int],
    air_time: time,
) -> Optional[datetime]:
    """
    取不晚于当前时间的最近一次「配置周几 + 播出时刻」触发点。

    今天就是配置的周几但还没到时刻时，触发点落在上一周的同一天。

    :param now: 本地朴素当前时间
    :param weekdays: 配置的 ISO 周号
    :param air_time: 播出时刻
    :return: 最近一次触发点，未配置周几时为 None
    """
    if not weekdays:
        return None
    today = now.date()
    for offset in range(0, 8):
        candidate_date = today - timedelta(days=offset)
        if candidate_date.isoweekday() not in weekdays:
            continue
        trigger = datetime.combine(candidate_date, air_time)
        if trigger <= now:
            return trigger
    return None


def _within_window(now: datetime, trigger: Optional[datetime], window_hours: int) -> bool:
    """
    判断当前时间是否落在触发点之后、窗口长度之内。

    :param now: 本地朴素当前时间
    :param trigger: 触发点；为空表示该来源没有证据
    :param window_hours: 窗口长度（小时）
    :return: 是否在窗口内
    """
    if trigger is None:
        return False
    return trigger <= now < trigger + timedelta(hours=window_hours)


def _weekday_window_open(
    now: datetime,
    trigger: Optional[datetime],
    last_update: Optional[str],
) -> bool:
    """
    判断周几兜底窗口是否打开。

    周几兜底只在「一集都不缺」时用来兜住 TMDB 没及时更新的情况，因此窗口很短；
    触发点之后已经入库过就关掉，否则会在同一集上反复空搜。

    :param now: 本地朴素当前时间
    :param trigger: 最近一次周几触发点；为空表示未配置周几
    :param last_update: 订阅最后入库时间文本
    :return: 是否允许本轮搜索
    """
    if not _within_window(now, trigger, AIR_SEARCH_WEEKDAY_WINDOW_HOURS):
        return False
    updated = _parse_update_time(last_update)
    if updated is None:
        # 还没入库过，或时间不可解析：按「还没搜到」放行，漏集代价高于多搜
        return True
    assert trigger is not None
    return updated < trigger


def air_search_window_open(
    now: datetime,
    air_dates: Optional[Sequence[tuple[int, str]]],
    weekdays: Optional[str],
    air_time: Optional[str],
    window_hours: int = AIR_SEARCH_WINDOW_HOURS,
    aired_episodes: Optional[Sequence[int]] = None,
    downloaded_episodes: Optional[Sequence[int]] = None,
    last_update: Optional[str] = None,
) -> bool:
    """
    判断定时搜索此刻是否允许放行。

    规则按「宁可多搜、不可漏搜」排序：

    1. 没配播出时刻，说明订阅没启用播出窗口，直接放行。
    2. 日历来源：只看「已播出但尚未入库」的集，取其中最新的播出日期作为触发点。
       这一条就是「搜到就停」——这一集入库后待搜集为空，窗口立刻关。
    3. 周几来源：仅在待搜集为空时兜底，用来兜住 TMDB 没及时更新的情况；
       窗口只有 2 小时，且触发点之后已入库就关。
    4. 完全拿不到播出信息（没有任何分集日期、也没配周几）时放行，避免永久不搜。

    :param now: 当前时间，可带时区；带时区时按服务器本地时区换算
    :param air_dates: 该季各集的 (集号, 播出日期文本)
    :param weekdays: 兜底周几文本，逗号分隔的 ISO 周号 1-7
    :param air_time: 播出日当天的更新时刻 HH:MM
    :param window_hours: 日历触发点之后放开搜索的小时数
    :param aired_episodes: 已播出的集号；为空时按播出日期判断
    :param downloaded_episodes: 已入库（已提交下载）的集号
    :param last_update: 订阅最后入库时间文本，用于判断周几触发点之后是否已搜到
    :return: 是否允许本轮定时搜索
    """
    parsed_time = parse_air_time(air_time)
    if parsed_time is None:
        return True

    local_now = _local_naive(now)
    today = local_now.date()
    pending = pending_episode_dates(air_dates, today, aired_episodes, downloaded_episodes)
    latest_date = max((day for _, day in pending), default=None)
    calendar_trigger = datetime.combine(latest_date, parsed_time) if latest_date else None
    weekday_trigger = _latest_weekday_trigger(local_now, parse_air_weekdays(weekdays), parsed_time)

    if not _has_usable_air_date(air_dates) and weekday_trigger is None:
        # 没有任何可用播出信息：拿不到证据时放行，漏集代价高于多搜
        return True

    if _within_window(local_now, calendar_trigger, window_hours):
        return True
    # 周几兜底只在「一集都不缺」时生效：还有待搜集时按日历口径判定，避免绕过 48 小时止损
    return not pending and _weekday_window_open(local_now, weekday_trigger, last_update)
