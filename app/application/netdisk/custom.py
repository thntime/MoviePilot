"""
手动添加的网盘分享：把一条分享链接解析成与搜索结果同构的资源上下文。

与搜索链路不同，这里不做质量闸门：用户明确指定了这一条分享，只要链接可用、
平台已启用，就按分享真实内容生成候选，交给页面自行展示与下载。
"""

from typing import Any, Dict, List, Optional

from app.application.netdisk import candidates
from app.application.netdisk.resolve import NetdiskResolveService
from app.domain.context import Context, TorrentInfo
from app.domain.metainfo import MetaInfo
from app.domain.netdisk import NetdiskError, NetdiskErrorCode, parse_share_link

# 自定义资源的站点名与标签：前端据此展示「自定义」标记，后端据此与站点资源区分。
CUSTOM_SITE_NAME = "自定义资源"
CUSTOM_LABEL = "custom"
# 与下载链路的目录展开深度保持一致，避免深层分享只拿到第一层。
_MAX_WALK_DEPTH = 12


def build_custom_context(url: str, password: Optional[str] = None) -> Context:
    """
    解析网盘分享链接并生成一条自定义资源上下文。

    :param url: 网盘分享链接
    :param password: 分享提取码，可为空
    :return: 与搜索结果同构的资源上下文，`media_info` 为空
    :raises NetdiskError: 链接不是网盘分享、平台不支持或未启用、分享失效或为空
    """
    share_url = (url or "").strip()
    share_password = (password or "").strip() or None
    share_ref = parse_share_link(share_url, share_password)
    if share_ref is None or not share_ref.share_id:
        raise NetdiskError(NetdiskErrorCode.SHARE_INVALID, "不是有效的网盘分享链接")
    platform = share_ref.platform.value
    if not candidates.platform_supported(platform):
        raise NetdiskError(
            NetdiskErrorCode.UNSUPPORTED, f"暂不支持 {platform} 平台", platform=share_ref.platform
        )
    if not candidates.platform_enabled(platform):
        raise NetdiskError(
            NetdiskErrorCode.UNSUPPORTED, f"{platform} 平台未启用", platform=share_ref.platform
        )
    resolved = NetdiskResolveService().walk(
        share_url,
        share_password,
        platform,
        max_depth=_MAX_WALK_DEPTH,
    )
    files = _share_files(resolved.files)
    if not files:
        raise NetdiskError(NetdiskErrorCode.SHARE_INVALID, "分享里没有可下载的文件")
    share_size = _share_size(resolved.detail.size, files)
    detail = {
        "alive": True,
        "file_size": share_size,
        "stoken": resolved.detail.stoken,
        "_files": files,
        "truncated": bool(getattr(resolved, "truncated", False)),
    }
    torrent = TorrentInfo(
        site_name=CUSTOM_SITE_NAME,
        title=_share_title(resolved.detail.title, resolved.detail.files, platform, share_ref.share_id),
        description=None,
        enclosure=share_url,
        page_url=share_url,
        size=float(share_size or 0),
        download_type="netdisk",
        netdisk_platform=platform,
        share_password=share_password,
        labels=[CUSTOM_LABEL],
        # 网盘资源转存后本地下载不产生 PT 计费，与搜索链路的展示口径一致。
        uploadvolumefactor=1.0,
        downloadvolumefactor=0.0,
    )
    # 用真实文件树补齐大小、季集与集数标记，标题会改写成「片名 S01E01-E12」这类形式。
    candidates.apply_share_detail(torrent, detail, files)
    return Context(
        torrent_info=torrent,
        meta_info=MetaInfo(title=torrent.title or "", subtitle=torrent.description),
        resource_source="search",
        match_source="custom",
        match_status="custom",
        match_reason="用户手动添加的网盘分享",
    )


def _share_files(files: Any) -> List[Dict[str, Any]]:
    """
    把分享文件条目转成候选判定使用的字典列表。

    :param files: `ResolvedShare.files` 中的文件条目
    :return: 含名称、相对路径、大小与时长的字典列表
    """
    return [
        {
            "name": item.name,
            "path": item.path or item.name,
            "size": item.size,
            "duration": int(getattr(item, "duration", 0) or 0),
        }
        for item in files
    ]


def _share_size(detail_size: int, files: List[Dict[str, Any]]) -> int:
    """
    计算分享总大小：详情大小为 0（根目录是文件夹）时按文件求和兜底。

    :param detail_size: 分享详情返回的大小
    :param files: 分享文件列表
    :return: 字节数
    """
    return int(detail_size or 0) or sum(int(item.get("size") or 0) for item in files)


def _share_title(detail_title: str, root_files: Any, platform: str, share_id: str) -> str:
    """
    生成资源标题：优先分享标题，其次唯一的根条目名，最后用平台与分享码兜底。

    :param detail_title: 分享详情里的标题
    :param root_files: 分享根目录条目
    :param platform: 平台标识
    :param share_id: 分享码
    :return: 非空的资源标题
    """
    title = (detail_title or "").strip()
    if title:
        return title
    names = [str(getattr(item, "name", "") or "").strip() for item in (root_files or ())]
    names = [name for name in names if name]
    if len(names) == 1:
        return names[0]
    return f"{platform} 分享 {share_id}"
