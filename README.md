# Amane STRM 直链播放

让 Amane 媒体库里的 `.strm` 文件（115 / 阿里云盘 / 夸克 / 任何 HTTP 直链）能在网页端直接播放。

Amane 自带的「本机文件」播放源只认磁盘上的真实视频，`.strm` 在它那里永远是不可播候选。这个仓库提供两件东西：

| 组件 | 作用 | 形态 |
|------|------|------|
| **strm.direct** | Amane 播放源插件，把 `.strm` 里的地址解析成可播的播放目标 | 单文件插件 `plugin.py` |
| **strm-relay** | 可选的中转服务，把 `application/octet-stream` 改写成 `video/*` | 单文件 Python，标准库，零依赖 |

两者可以只用前者（上游已经返回正确 `video/*` 类型时），也可以一起用（网盘 CDN 基本都需要）。

---

## 它解决什么问题

浏览器直接播网盘直链会撞三堵墙：CORS、混合内容、签名过期。Amane 的设计是**由主机反向代理输出码流**，浏览器只跟主机打交道，所以前两堵墙本来就不存在。

插件要做的只是把 `.strm` 里的上游地址交给主机。但主机播放代理有一条硬规则：

```python
# amane 播放代理（简化）
if not content_type.startswith(("video/", "audio/")):
    return Response(status_code=502)   # 播放来源不是可播放的媒体
```

而 115 等网盘的 CDN 回的是 `Content-Type: application/octet-stream`——字节是对的，头不对，于是 502。

插件里改不了这件事：`UpstreamPlaybackTarget.content_type` 不参与代理判定，代理只看上游真实响应头。所以需要 `relay.py` 补这一层：不改内容、不缓存、不转码，只把 `Content-Type` 改成视频类型并透传 `Range`。

---

## 安装插件

1. 从 [Releases](../../releases) 下载 `strm.direct-x.y.z.zip`
2. Amane → 设置 → 插件 → 上传插件
3. 启用「STRM 直链」播放源

安装后位于数据目录 `plugins/sources/strm.direct/`。

## 部署中转（可选，但网盘直链基本必需）

```bash
cd relay
docker compose up -d
curl http://127.0.0.1:8025/health   # -> ok
```

然后在插件设置里把「中转服务地址」填成 `http://<NAS-IP>:8025`。

> **必须用 `network_mode: host`。** 用 bridge + 端口映射会出现「浏览器打开 `/health` 正常，一点播放就报播放来源失败，且中转日志里一条请求都没有」。
>
> 原因：Amane 取流会走全局网络代理（源码 `StreamClient(proxy=hot.network.proxy)`），代理跑在宿主网络命名空间里，去连「本机 IP + docker 发布端口」时撞上 hairpin NAT，直接返回空 502。

实测对照：

| 目标 | 网络 | 经代理 |
|------|------|--------|
| 中转 8025 | host | ✅ |
| 中转 8025 | bridge 发布 | ❌ 502 |
| 宿主原生服务 | 宿主进程 | ✅ |

---

## 支持的 `.strm` 写法

| 写法 | 例子 |
|------|------|
| 纯地址 | `http://host/ABP-123.mp4` |
| VLC 风格带头 | `http://host/a.mp4\|Referer=https://site/&User-Agent=UA` |
| JSON | `{"url": "http://host/a.mp4", "headers": {"Referer": "https://site/"}}` |
| VLC 选项行 | `#EXTVLCOPT:http-referrer=https://site/` |

地址以 `.m3u8` 结尾时按 HLS 处理（`HlsPlaybackTarget` + `RelativeHlsLocator`），由主机改写清单并代理分片。

## 设置项

| 项 | 默认 | 说明 |
|----|------|------|
| 中转服务地址 | 空 | 填了就走中转；留空则直连上游 |
| 中转服务 token | 空 | 中转用 `--token` 启动时填这里 |
| 播放前跟随跳转 | 开 | 网盘直链常先返回 302，主机播放代理不跟随跳转。仅直连模式生效 |
| 核对上游媒体类型 | 开 | 类型不对时在插件里就报出原因，而不是让代理回笼统的 502。仅直连模式生效 |
| User-Agent / Referer | 空 | 覆盖出站请求头；经中转时由中转带上 |
| 附加请求头 | 空 | 每行一个，如 `Cookie: xxx` |
| 探测超时 | 15 秒 | 直连模式下跟随跳转那一次请求的超时 |
| 解析结果缓存 | 0 | 0 = 每次播放都重新解析；签名直链不要超过其有效期 |

---

## 已知边界

- **不转码。** 指向 AVI / WMV / RMVB / TS 等容器时浏览器解不了，插件会把它们列为不可播并说明原因，而不是让你点下去黑屏。
- **中转是单进程同步 IO。** 一部片子一个线程在拷数据，家庭单路播放够用，不适合多路 4K 并发。
- **签名地址会变。** 115 的 CDN 地址每次请求都换，插件存的是你 `.strm` 里的稳定地址，中转每次都重新跟一次 302，这点不需要你操心。
- **倍速菜单。** Amane 前端（media-chrome 4.19.4）的倍速菜单项 `handleClick` 首行 `stopPropagation()` 会截断 React 委托事件，属上游 bug，与本插件无关；装了 Global Speed 之类的扩展时以扩展的控速为准。

## 目录结构

```
plugins/strm.direct/plugin.py     # 插件本体（单文件，无第三方依赖）
plugins/strm.direct/说明.md        # 面向使用者的详细说明
relay/relay.py                    # 中转服务（标准库）
relay/docker-compose.yml          # host 网络部署
dist/                             # 打包产物，供 Releases 上传
build.py                          # 一键打包
```

## 打包

```bash
python build.py        # 生成 dist/strm.direct-<ver>.zip 与 dist/strm-relay-<ver>.zip
```

## License

MIT
