"""STRM 直链播放源.

把媒体库里已入库的 ``.strm`` 文件读成上游地址, 交给主机 (Amane) 反向代理输出:
主机负责 Range 透传、断连收尾与同源下发, 浏览器因此不直接面对上游的 CORS 与混合内容限制.

本插件不输出字节, 也不转码: 地址指向 mp4 / mkv 等容器时能否播放取决于浏览器的解码能力,
指向 ``.m3u8`` 时按 HLS 交给主机改写清单并代理分片.

与内置的「本机文件」播放源并存: 那个插件只把磁盘上的真实视频当码流, ``.strm`` 在它那里
永远是不可播候选; 本插件只处理 ``.strm``.
"""

from __future__ import annotations

import asyncio
import base64
import json
from pathlib import Path
from urllib.parse import quote

from pydantic import BaseModel, ConfigDict, Field

from amane.plugin import (
    FailureReason,
    HlsPlaybackTarget,
    PlaybackOffer,
    PlaybackPlugin,
    PlaybackProvider,
    PlaybackQuery,
    PluginContext,
    RelativeHlsLocator,
    SourceCapability,
    SourceDescriptor,
    SourceError,
    SubtitleTrack,
    UpstreamPlaybackTarget,
)

SOURCE_ID = "strm.direct"

STRM_SUFFIX = ".strm"
SUBTITLE_SUFFIXES = (".srt", ".vtt")
HLS_SUFFIXES = (".m3u8", ".m3u")

#: 浏览器可直接解码的容器. 这里只用于列表展示与 UpstreamPlaybackTarget 的类型声明,
#: 真正放不放行由主机按上游实际返回的 Content-Type 判定.
CONTENT_TYPES: dict[str, str] = {
    ".mp4": "video/mp4",
    ".m4v": "video/mp4",
    ".mov": "video/quicktime",
    ".webm": "video/webm",
    ".mkv": "video/x-matroska",
    ".ogv": "video/ogg",
}

#: 地址可达但浏览器解不了, 列出来并说明原因, 比让它点下去黑屏好.
KNOWN_UNPLAYABLE: dict[str, str] = {
    ".avi": "浏览器无法解码 AVI",
    ".wmv": "浏览器无法解码 WMV",
    ".rmvb": "浏览器无法解码 RMVB",
    ".rm": "浏览器无法解码 RM",
    ".flv": "浏览器无法解码 FLV",
    ".ts": "浏览器无法解码 TS",
    ".m2ts": "浏览器无法解码 M2TS",
    ".mts": "浏览器无法解码 M2TS",
    ".mpg": "浏览器无法解码 MPEG",
    ".mpeg": "浏览器无法解码 MPEG",
}

HLS_CONTENT_TYPE = "application/vnd.apple.mpegurl"
DEFAULT_CONTENT_TYPE = "video/mp4"

#: ``.strm`` 正文正常只有一行地址, 超过这个长度视为异常文件, 不整份读进内存.
STRM_MAX_BYTES = 16384

_HEADER_ALIASES = {
    "referer": "Referer",
    "referrer": "Referer",
    "referrer-url": "Referer",
    "user-agent": "User-Agent",
    "useragent": "User-Agent",
    "cookie": "Cookie",
    "origin": "Origin",
}


class StrmConfig(BaseModel):
    """插件设置."""

    model_config = ConfigDict(extra="forbid")

    follow_redirect: bool = Field(
        default=True,
        title="播放前跟随跳转",
        description="网盘直链常先返回 302. Amane 的播放代理不跟随跳转, 会直接报错, 因此先在插件里跟到底再交给它. 地址是一次性签名、被探测即作废时关掉此项.",
    )
    require_media_type: bool = Field(
        default=True,
        title="核对上游媒体类型",
        description="Amane 的播放代理只放行 video/* 与 audio/*. 上游回 application/octet-stream 时在插件里就报出原因, 而不是让代理回一句笼统的 502.",
    )
    user_agent: str = Field(default="", title="User-Agent", description="留空则不覆盖, 使用 Amane 出站客户端自带的 UA.")
    referer: str = Field(default="", title="Referer", description="部分网盘直链校验来源页, 留空则不带.")
    extra_headers: str = Field(
        default="",
        title="附加请求头",
        description="每行一个, 形如 Cookie: xxx. 仅在服务端向上游取流时使用, 不会下发到浏览器.",
    )
    probe_timeout: float = Field(default=15.0, gt=0, le=120, title="探测超时 (秒)", description="跟随跳转与核对类型的那一次请求的超时.")
    cache_ttl: float = Field(
        default=0.0,
        ge=0,
        le=300,
        title="解析结果缓存 (秒)",
        description="0 表示每次播放都重新解析. 签名直链请勿设置超过其实际有效期.",
    )
    relay_base: str = Field(
        default="",
        title="中转服务地址",
        description="填了就把码流交给中转服务再进 Amane, 由它把上游的 application/octet-stream 改写成视频类型. 只填根地址, 形如 http://192.168.31.7:8025 (不要带 /p), 留空则直连上游. 注意: 若 Amane 配了全局网络代理, 中转必须用 host 网络运行, 否则代理连不上它的发布端口.",
    )
    relay_token: str = Field(default="", title="中转服务 token", description="中转服务用 --token 启动时填这里.")


def _stream_key(file_id: int) -> str:
    """流的标识: 只进路径, 因此用文件 id 而不是文件名."""
    return f"f{file_id}"


def _header_name(raw: str) -> str:
    """把 ``http-referrer`` / ``referer`` / ``User_Agent`` 归一成合法请求头名."""
    key = raw.strip().strip("\"'")
    lowered = key.casefold().replace("_", "-")
    if lowered.startswith("http-"):
        lowered = lowered[len("http-") :]
    alias = _HEADER_ALIASES.get(lowered)
    if alias is not None:
        return alias
    if not key or any(char in key for char in " \t:;,="):
        return ""
    return key


def _header_block(items: dict[str, object]) -> dict[str, str]:
    out: dict[str, str] = {}
    for raw_key, raw_value in items.items():
        name = _header_name(str(raw_key))
        value = str(raw_value).strip()
        if name and value:
            out[name] = value
    return out


def _split_inline_headers(line: str) -> tuple[str, dict[str, str]]:
    """拆 ``地址|Referer=...&User-Agent=...`` 这种 VLC 风格的写法.

    地址里本来就可能出现 ``|``, 因此只有右侧确实能解析出请求头才拆.
    """
    url, sep, rest = line.partition("|")
    if not sep or "://" not in url:
        return line, {}
    pairs: dict[str, str] = {}
    for part in rest.split("&"):
        key, has_value, value = part.partition("=")
        if not has_value:
            continue
        name = _header_name(key)
        if name and value.strip():
            pairs[name] = value.strip()
    if not pairs:
        return line, {}
    return url.strip(), pairs


def parse_strm(text: str) -> tuple[str, dict[str, str]]:
    """从 ``.strm`` 正文里取出地址与随行请求头.

    支持四种写法: 纯地址、``地址|头``、JSON 对象、VLC 的 ``#EXTVLCOPT:http-referrer=`` 行.
    取不到地址时返回空字符串, 由调用方给出原因.
    """
    body = text.lstrip("\ufeff").strip()
    if not body:
        return "", {}

    if body.startswith("{"):
        try:
            data = json.loads(body)
        except ValueError:
            data = None
        if isinstance(data, dict):
            url = str(data.get("url") or data.get("link") or data.get("path") or "").strip()
            headers: dict[str, str] = {}
            raw_headers = data.get("headers")
            if isinstance(raw_headers, dict):
                headers.update(_header_block(raw_headers))
            for key in ("referer", "referrer", "user_agent", "user-agent", "cookie"):
                value = data.get(key)
                if isinstance(value, str) and value.strip():
                    name = _header_name(key)
                    if name:
                        headers[name] = value.strip()
            return url, headers

    headers = {}
    target = ""
    for raw_line in body.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.upper().startswith("#EXTVLCOPT:"):
            option = line[len("#EXTVLCOPT:") :]
            key, has_value, value = option.partition("=")
            if has_value and value.strip():
                name = _header_name(key)
                if name:
                    headers[name] = value.strip()
            continue
        if line.startswith("#"):
            continue
        target = line
        break

    if not target:
        return "", headers
    url, inline = _split_inline_headers(target)
    inline.update(headers)
    return url, inline


def _is_http_url(url: str) -> bool:
    lowered = url.casefold()
    if not lowered.startswith(("http://", "https://")):
        return False
    head, _, tail = lowered.partition("://")
    return bool(head and tail and not tail.startswith("/"))


def _url_suffix(url: str) -> str:
    """地址路径的扩展名 (忽略查询串与片段)."""
    path = url.split("#", 1)[0].split("?", 1)[0]
    name = path.rsplit("/", 1)[-1]
    if "." not in name:
        return ""
    return "." + name.rsplit(".", 1)[-1].casefold()


def _is_hls_url(url: str) -> bool:
    return _url_suffix(url) in HLS_SUFFIXES


def _seems_media_type(content_type: str) -> bool:
    lowered = content_type.casefold().split(";", 1)[0].strip()
    return lowered.startswith(("video/", "audio/"))


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _relay_url(base: str, url: str, content_type: str, headers: dict[str, str], token: str) -> str:
    """拼中转服务的地址; 上游地址与请求头都做 base64url, 避免二次编码问题."""
    parts = [f"u={_b64(url.encode('utf-8'))}", f"ct={quote(content_type, safe='')}"]
    if headers:
        payload = json.dumps(headers, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        parts.append(f"h={_b64(payload)}")
    if token:
        parts.append(f"k={quote(token, safe='')}")
    return base.rstrip("/") + "/p?" + "&".join(parts)


def _read_strm(path: Path) -> tuple[str, dict[str, str], str | None]:
    """同步读盘: 调用方负责放进线程池."""
    if not path.is_file():
        return "", {}, "文件不在磁盘上"
    try:
        with path.open("rb") as handle:
            raw = handle.read(STRM_MAX_BYTES)
    except OSError:
        return "", {}, "读取 .strm 失败"
    text = raw.decode("utf-8", errors="replace")
    url, headers = parse_strm(text)
    if not url:
        return "", {}, ".strm 内容里没有地址"
    if not _is_http_url(url):
        return "", {}, ".strm 里的地址不是 http(s)"
    return url, headers, None


def _subtitle_tracks(video: Path) -> tuple[SubtitleTrack, ...]:
    tracks: list[SubtitleTrack] = []
    for index, suffix in enumerate(SUBTITLE_SUFFIXES):
        candidate = video.with_suffix(suffix)
        if not candidate.is_file():
            continue
        tracks.append(
            SubtitleTrack(
                id=f"s{index}",
                label=candidate.name,
                language="zh" if suffix == ".srt" else None,
            )
        )
    return tuple(tracks)


def _srt_to_vtt(text: str) -> str:
    """把 SRT 转成 WebVTT: 只改时间戳分隔符并补文件头, 不解析样式标签."""
    body = text.replace("\r\n", "\n").replace("\r", "\n")
    lines: list[str] = []
    for line in body.split("\n"):
        stripped = line.strip()
        if "-->" in stripped and "," in stripped:
            before, _, after = stripped.partition("-->")
            lines.append(f"{before.strip().replace(',', '.')} --> {after.strip().replace(',', '.')}")
        else:
            lines.append(line)
    return "WEBVTT\n\n" + "\n".join(lines)


async def _close_quietly(response) -> None:  # noqa: ANN001 - curl_cffi 的应答对象
    """丢弃探测应答: 先中止传输再关闭.

    上游不支持 Range 时会忽略 ``Range`` 返回 200 并开始传整片正文; 只关闭不中止的话,
    ``aclose`` 要等正文传完, 一次探测就能吃掉几个 GB 内存.
    """
    quit_now = getattr(response, "quit_now", None)
    if quit_now is not None:
        try:
            quit_now.set()
        except Exception:  # noqa: BLE001 - 中止标志是尽力而为
            pass
    try:
        await response.aclose()
    except Exception:  # noqa: BLE001 - 收尾失败不影响结论
        pass


class StrmProvider(PlaybackProvider):
    """把条目里每个 ``.strm`` 列成一条直链码流."""

    def __init__(self, context: PluginContext, config: StrmConfig) -> None:
        self._web = context.web_client
        self._http = context.http_client
        self._config = config

    # -- 列表 ---------------------------------------------------------------

    async def probe(self, query: PlaybackQuery) -> tuple[PlaybackOffer, ...]:
        items = [item for item in query.files if Path(item.path).suffix.casefold() == STRM_SUFFIX]
        if not items:
            raise SourceError(FailureReason.NO_USABLE_METADATA, detail="条目里没有已入库的 .strm 直链")

        offers = await asyncio.to_thread(self._offers, items)
        return tuple(offers)

    def _offers(self, items) -> list[PlaybackOffer]:  # noqa: ANN001
        offers: list[PlaybackOffer] = []
        for item in items:
            path = Path(item.path)
            url, _headers, reason = _read_strm(path)
            suffix = _url_suffix(url) if url else ""
            unplayable = KNOWN_UNPLAYABLE.get(suffix)
            if reason is None and unplayable is not None:
                reason = unplayable
            offers.append(
                PlaybackOffer(
                    key=_stream_key(item.id),
                    name=path.stem or path.name,
                    content_type=HLS_CONTENT_TYPE if _is_hls_url(url) else CONTENT_TYPES.get(suffix, DEFAULT_CONTENT_TYPE),
                    seekable=True,
                    unavailable=reason,
                    subtitles=_subtitle_tracks(path) if reason is None else (),
                )
            )
        return offers

    # -- 取流 ---------------------------------------------------------------

    def _pick(self, query: PlaybackQuery):  # noqa: ANN001 - PlaybackMediaFile | None
        items = [item for item in query.files if Path(item.path).suffix.casefold() == STRM_SUFFIX]
        if not items:
            return None
        if query.selected_key is None:
            return items[0]
        for item in items:
            if _stream_key(item.id) == query.selected_key:
                return item
        return None

    def _config_headers(self) -> dict[str, str]:
        headers: dict[str, str] = {}
        if self._config.user_agent.strip():
            headers["User-Agent"] = self._config.user_agent.strip()
        if self._config.referer.strip():
            headers["Referer"] = self._config.referer.strip()
        for line in self._config.extra_headers.splitlines():
            name, has_value, value = line.partition(":")
            if not has_value or not value.strip():
                continue
            key = _header_name(name)
            if key:
                headers[key] = value.strip()
        return headers

    async def resolve(self, query: PlaybackQuery) -> UpstreamPlaybackTarget | HlsPlaybackTarget | None:
        item = self._pick(query)
        if item is None:
            raise SourceError(FailureReason.NO_USABLE_METADATA, detail="这条码流不在当前条目里")

        url, headers, reason = await asyncio.to_thread(_read_strm, Path(item.path))
        if reason is not None:
            raise SourceError(FailureReason.NO_USABLE_METADATA, detail=reason)

        merged = self._config_headers()
        merged.update(headers)

        if _is_hls_url(url):
            return HlsPlaybackTarget(
                RelativeHlsLocator(
                    url,
                    headers=merged or None,
                    http_client=self._http,
                ),
                cache_ttl=self._ttl(),
            )

        declared = CONTENT_TYPES.get(_url_suffix(url), DEFAULT_CONTENT_TYPE)
        relay = self._config.relay_base.strip()
        if relay:
            # 中转自己跟跳转、自己改 Content-Type, 因此这里不再多打一次探测请求.
            return UpstreamPlaybackTarget(
                url=_relay_url(relay, url, declared, merged, self._config.relay_token.strip()),
                headers={},
                content_type=declared,
                cache_ttl=self._ttl(),
            )

        return await self._upstream(url, merged, _url_suffix(url))

    def _ttl(self) -> float | None:
        return self._config.cache_ttl if self._config.cache_ttl > 0 else None

    async def _upstream(self, url: str, headers: dict[str, str], suffix: str) -> UpstreamPlaybackTarget:
        """跟随跳转并核对上游类型, 再把最终地址交给主机代理.

        主机的播放代理 ``follow_redirects=False``, 上游一个 302 就会变成 502, 因此跳转必须
        在这里跟到底. 探测失败不拦截播放: 原地址照交, 由代理报出它自己的原因.
        """
        declared = CONTENT_TYPES.get(suffix, DEFAULT_CONTENT_TYPE)
        if not self._config.follow_redirect:
            return UpstreamPlaybackTarget(url=url, headers=headers, content_type=declared, cache_ttl=self._ttl())

        probe_headers = {**headers, "Range": "bytes=0-0"}
        try:
            response = await self._web.request(
                "GET",
                url,
                headers=probe_headers,
                allow_redirects=True,
                max_attempts=1,
                timeout=self._config.probe_timeout,
                stream=True,
            )
        except Exception:  # noqa: BLE001 - 探测失败不阻止播放, 交给主机代理报原因
            return UpstreamPlaybackTarget(url=url, headers=headers, content_type=declared, cache_ttl=self._ttl())

        try:
            final_url = str(response.url) or url
            content_type = response.headers.get("content-type", "")
        finally:
            await _close_quietly(response)
        if self._config.require_media_type and not _seems_media_type(content_type):
            raise SourceError(
                FailureReason.NO_USABLE_METADATA,
                detail=(
                    f"上游返回 {content_type or '空 Content-Type'}, Amane 只代理 video/* 与 audio/*; "
                    "可关掉「核对上游媒体类型」看代理的原始报错, 或改用能给出正确类型的中转地址"
                ),
            )
        return UpstreamPlaybackTarget(
            url=final_url,
            headers=headers,
            content_type=content_type if _seems_media_type(content_type) else declared,
            cache_ttl=self._ttl(),
        )

    # -- 字幕 ---------------------------------------------------------------

    async def subtitle(self, query: PlaybackQuery, track_id: str) -> str | None:
        item = self._pick(query)
        if item is None:
            return None
        video = Path(item.path)
        for index, suffix in enumerate(SUBTITLE_SUFFIXES):
            if f"s{index}" != track_id:
                continue
            return await asyncio.to_thread(self._read_sidecar, video.with_suffix(suffix), suffix)
        return None

    @staticmethod
    def _read_sidecar(path: Path, suffix: str) -> str | None:
        if not path.is_file():
            return None
        text = path.read_text(encoding="utf-8", errors="replace")
        return text if suffix == ".vtt" else _srt_to_vtt(text)


class Plugin(PlaybackPlugin):
    """STRM 直链播放源插件."""

    config_model = StrmConfig

    @classmethod
    def descriptor(cls) -> SourceDescriptor:
        return SourceDescriptor(
            id=SOURCE_ID,
            name="STRM 直链",
            version="0.2.1",
            api_version="1",
            capabilities=frozenset({SourceCapability.PLAYBACK}),
        )

    def build_playback(self, context: PluginContext, config: StrmConfig) -> PlaybackProvider:
        return StrmProvider(context, config)
