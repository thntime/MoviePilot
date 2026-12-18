"""
MusicDock 站的同步客户端与按站点缓存。

只封装登录、搜索、预检、曲目详情和整曲流，不落盘、不写 MusicDock 曲库。
"""

from __future__ import annotations

import threading
from contextlib import contextmanager
from typing import Any, Iterator, Optional
from urllib.parse import quote

from app.adapters.network.http import RequestUtils

_COVER_MAX_BYTES = 6 * 1024 * 1024


def _is_cover_image(data: bytes) -> bool:
    """
    按图片魔数确认响应确实是封面，拒绝 HTML 或错误页。
    """
    return (
        data.startswith(b"\xff\xd8\xff")
        or data.startswith(b"\x89PNG\r\n\x1a\n")
        or (data[:4] == b"RIFF" and data[8:12] == b"WEBP")
    )


class MusicDockError(Exception):
    """
    MusicDock 请求失败；消息可以直接展示给用户。
    """


class MusicDockClient:
    """
    一个 MusicDock 站点实例的同步客户端。

    使用持久的 requests.Session 保存登录 Cookie。所有请求串行执行，避免
    requests.Session 的 Cookie 容器被并发修改；下载流在上下文退出前持锁。
    """

    def __init__(
        self,
        base_url: str,
        username: str,
        password: str,
        timeout: float = 90,
    ) -> None:
        """
        保存站点地址和登录凭据，不发起网络请求。

        :param base_url: MusicDock 根地址
        :param username: 管理用户名
        :param password: 管理密码
        :param timeout: 单次请求超时秒数
        """
        self.base_url = str(base_url or "").strip().rstrip("/")
        self.username = str(username or "").strip()
        self.password = str(password or "")
        self.timeout = max(1.0, float(timeout or 90))
        self._lock = threading.RLock()
        self._logged_in = False
        self._http = RequestUtils(
            use_session=True,
            timeout=self.timeout,
            content_type="application/json",
            accept_type="application/json",
        )

    @staticmethod
    def _error_message(response: Any) -> str:
        """
        从错误响应中提取简短中文原因；没有 JSON detail 时退回状态码。
        """
        try:
            payload = response.json()
        except Exception:  # noqa: BLE001 - 错误响应可能不是 JSON
            payload = None
        if isinstance(payload, dict):
            detail = payload.get("detail")
            if isinstance(detail, str) and detail.strip():
                return detail.strip()[:300]
        return f"HTTP {getattr(response, 'status_code', 0)}"

    def login(self) -> None:
        """
        使用账号密码登录并更新客户端会话。

        :raises MusicDockError: 网络失败、凭据错误或服务端拒绝登录
        """
        with self._lock:
            if not self.username or not self.password:
                raise MusicDockError("MusicDock 登录失败：未配置用户名或密码")
            response = self._http.post_res(
                f"{self.base_url}/api/auth/login",
                json={"username": self.username, "password": self.password},
                timeout=self.timeout,
            )
            if response is None:
                raise MusicDockError("MusicDock 连接失败，请检查站点地址")
            try:
                status = int(response.status_code)
                if status in (401, 403):
                    raise MusicDockError("MusicDock 登录失败：用户名或密码错误")
                if status >= 400:
                    raise MusicDockError(f"MusicDock 登录失败：{self._error_message(response)}")
                self._logged_in = True
            finally:
                response.close()

    def _ensure_login_locked(self) -> None:
        """
        调用方已持有锁时补齐登录态。
        """
        if not self._logged_in:
            self.login()

    def _request_json(
        self,
        method: str,
        path: str,
        *,
        params: Optional[dict[str, Any]] = None,
        json_body: Optional[dict[str, Any]] = None,
    ) -> dict[str, Any]:
        """
        发送 JSON 请求；401 时只重新登录并重试一次。

        :raises MusicDockError: 网络失败、认证失败或响应不是 JSON 对象
        """
        with self._lock:
            self._ensure_login_locked()
            for attempt in range(2):
                if method.upper() == "POST":
                    response = self._http.post_res(
                        f"{self.base_url}{path}",
                        json=json_body,
                        timeout=self.timeout,
                    )
                else:
                    response = self._http.get_res(
                        f"{self.base_url}{path}",
                        params=params,
                        timeout=self.timeout,
                    )
                if response is None:
                    raise MusicDockError("MusicDock 连接失败，请检查站点地址")
                status = int(response.status_code)
                if status in (401, 403) and attempt == 0:
                    response.close()
                    self.login()
                    continue
                try:
                    if status >= 400:
                        raise MusicDockError(self._error_message(response))
                    try:
                        payload = response.json()
                    except (ValueError, TypeError) as error:
                        raise MusicDockError("MusicDock 返回了无法解析的数据") from error
                    if not isinstance(payload, dict):
                        raise MusicDockError("MusicDock 返回的数据格式不正确")
                    return payload
                finally:
                    response.close()
            raise MusicDockError("MusicDock 登录状态失效")

    def search(self, keyword: str, limit: int = 30) -> dict[str, Any]:
        """
        按歌名或歌手关键词搜索，返回原始结果字典。
        """
        return self._request_json(
            "GET",
            "/api/search",
            params={"q": keyword, "limit": max(1, min(30, int(limit or 30)))},
        )

    def check(self, uids: list[str], quality: str = "lossless") -> list[dict[str, Any]]:
        """
        批量预检曲目，按 50 首一批发送。

        :return: 服务端 results 数组合并后的列表
        """
        results: list[dict[str, Any]] = []
        for start in range(0, len(uids), 50):
            chunk = uids[start:start + 50]
            payload = self._request_json(
                "POST",
                "/api/tracks/check",
                json_body={"uids": chunk, "quality": quality},
            )
            items = payload.get("results")
            if isinstance(items, list):
                results.extend(item for item in items if isinstance(item, dict))
        return results

    def get_track(self, uid: str) -> dict[str, Any]:
        """
        读取一首曲目的完整搜索信息。
        """
        payload = self._request_json(
            "GET",
            f"/api/track/{quote(str(uid), safe='')}",
        )
        track = payload.get("track")
        if not isinstance(track, dict):
            raise MusicDockError("MusicDock 曲目信息不完整")
        return track

    def get_lyrics(self, uid: str) -> str:
        """
        读取 MusicDock 当前搜索缓存中曲目的歌词正文。

        :param uid: MusicDock 曲目定位符
        :return: LRC 文本；曲目没有歌词时为空字符串
        """
        payload = self._request_json(
            "GET",
            f"/api/lyrics/{quote(str(uid), safe='')}",
        )
        lyrics = payload.get("lyrics")
        if not isinstance(lyrics, dict):
            return ""
        return str(lyrics.get("lrc") or "")

    def fetch_cover(self, url: str) -> bytes:
        """
        下载封面图片，限制体积并拒绝空响应或错误页。

        :param url: 曲目信息中的封面地址
        :return: 图片字节；无法取得封面时返回空字节
        """
        if not url.startswith(("http://", "https://")):
            return b""
        try:
            with RequestUtils(timeout=15, accept_type="image/*").get_stream(url) as response:
                if response is None or int(getattr(response, "status_code", 0) or 0) >= 400:
                    return b""
                data = bytearray()
                for chunk in response.iter_content(chunk_size=32 * 1024):
                    if not chunk:
                        continue
                    data.extend(chunk)
                    if len(data) > _COVER_MAX_BYTES:
                        return b""
                content = bytes(data)
                return content if _is_cover_image(content) else b""
        except Exception:  # noqa: BLE001 - 封面是可选增强，失败不能影响已完成的音频下载
            return b""

    @contextmanager
    def stream_track(
        self,
        uid: str,
        quality: str = "lossless",
    ) -> Iterator[Any]:
        """
        打开整曲流并交给调用方逐块读取；不保存服务端曲库。

        :raises MusicDockError: 网络失败、认证失败或服务端返回错误状态
        """
        with self._lock:
            self._ensure_login_locked()
            for attempt in range(2):
                with self._http.get_stream(
                    f"{self.base_url}/api/tracks/download",
                    params={"uid": uid, "quality": quality},
                    timeout=self.timeout,
                ) as response:
                    if response is None:
                        raise MusicDockError("MusicDock 下载连接失败")
                    status = int(response.status_code)
                    if status in (401, 403) and attempt == 0:
                        self.login()
                        continue
                    if status >= 400:
                        raise MusicDockError(self._error_message(response))
                    yield response
                    return
            raise MusicDockError("MusicDock 登录状态失效")

    def close(self) -> None:
        """
        释放持久 Session。
        """
        with self._lock:
            self._http.close()


_CLIENTS_LOCK = threading.RLock()
_CLIENTS: dict[int, tuple[tuple[Any, ...], MusicDockClient]] = {}


def _site_id(site: dict[str, Any]) -> Optional[int]:
    """
    从站点配置中取出整数主键；无效时返回 None。
    """
    raw_id = site.get("id")
    if raw_id is None:
        return None
    try:
        value = int(raw_id)
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def _site_key(site: dict[str, Any]) -> tuple[Any, ...]:
    """
    生成不影响日志和报告的配置指纹，配置变化时丢弃旧会话。
    """
    return (
        str(site.get("url") or "").strip().rstrip("/"),
        str(site.get("username") or "").strip(),
        str(site.get("password") or ""),
        int(site.get("timeout") or 90),
    )


def get_client(site: dict[str, Any]) -> MusicDockClient:
    """
    按站点主键复用已登录客户端；相同站的配置变化时重建。

    :raises MusicDockError: 站点缺主键、地址或账号凭据
    """
    site_id = _site_id(site)
    if site_id is None:
        raise MusicDockError("MusicDock 站点缺少标识")
    key = _site_key(site)
    if not key[0]:
        raise MusicDockError("MusicDock 站点缺少地址")
    if not key[1] or not key[2]:
        raise MusicDockError("MusicDock 站点缺少用户名或密码")
    with _CLIENTS_LOCK:
        cached = _CLIENTS.get(site_id)
        if cached and cached[0] == key:
            return cached[1]
        if cached:
            cached[1].close()
        client = MusicDockClient(
            base_url=key[0],
            username=key[1],
            password=key[2],
            timeout=key[3],
        )
        _CLIENTS[site_id] = (key, client)
        return client


def get_cached_client(site_id: int) -> Optional[MusicDockClient]:
    """
    返回本进程内已由搜索或连接测试建立的客户端。

    下载任务只从这里取会话，避免把密码写进候选内容或下载历史。
    """
    with _CLIENTS_LOCK:
        cached = _CLIENTS.get(int(site_id))
        return cached[1] if cached else None


def clear_clients() -> None:
    """
    释放所有站点客户端，供模块停止或测试隔离使用。
    """
    with _CLIENTS_LOCK:
        for _key, client in _CLIENTS.values():
            client.close()
        _CLIENTS.clear()
