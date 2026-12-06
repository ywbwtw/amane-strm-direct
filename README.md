# Amane STRM 直链播放

让 Amane 媒体库里已经入库的 `.strm` 文件（115 / 阿里云盘 / 夸克 / WebDAV / 任意 HTTP 直链）在网页端直接播放。

Amane 自带的「本机文件」播放源只认磁盘上的真实视频，`.strm` 在它那里永远是「不可播候选」。这个仓库补上这一块：

| 组件 | 作用 | 形态 | 是否必需 |
|------|------|------|----------|
| **strm.direct** | Amane 播放源插件，把 `.strm` 里的地址解析成可播目标，交给 Amane 反向代理输出 | 单文件 `plugin.py`，无第三方依赖 | 必需 |
| **strm-relay** | 中转服务，把上游的 `application/octet-stream` 改写成 `video/*` 并透传 `Range` | 单文件 `relay.py`，Python 标准库，零依赖 | 视上游而定（见[适用范围](#适用范围)） |

---

## 适用范围

### 能播什么

| 项目 | 说明 |
|------|------|
| 文件形态 | 媒体库里已入库的 `.strm` 文本文件（一行地址，或带请求头的几种写法） |
| 上游协议 | `http://` / `https://` 的直链、302 跳转后的签名直链 |
| 容器 | `.mp4` `.m4v` `.mov` `.webm` `.mkv`（能否解码取决于**浏览器**，见下方限制） |
| 流 | `.m3u8`（HLS），由 Amane 改写清单并代理分片 |
| 字幕 | 同目录同名 `.srt` / `.vtt` 侧挂字幕，自动转 WebVTT 输出 |
| 上游鉴权 | `.strm` 里写 `Referer` / `User-Agent` / 任意请求头（含 `Cookie`） |
| 部署形态 | NAS 上的 Docker 版 Amane、裸机/桌面版 Amane（中转可用 `python relay.py` 直接跑） |

### 不能播什么

| 情况 | 原因 | 出路 |
|------|------|------|
| `.avi` `.wmv` `.rmvb` `.ts` `.flv` | 浏览器解不了这些容器 | 插件会把它们列成「不可播」并写明原因，不会让你点下去黑屏；要播只能转码成 mp4 |
| DRM 加密流 | 浏览器不给解 | 无解 |
| 磁力 / BT / ed2k | 不是 HTTP 直链 | 先用离线下载转存成网盘文件，再生成 `.strm` |
| 需要登录态但 `.strm` 里没给 `Cookie` / token | 上游 401/403 | 把 `Cookie` 写进 `.strm` 的请求头，或改用带 token 的直链 |
| 上游要求浏览器指纹 / 客户端证书 | 插件用的是服务端 HTTP 客户端 | 无解 |
| 本地磁盘上的真实视频 | 那是内置「本机文件」播放源的职责 | 用内置插件，不要用这个 |

### 什么时候必须加 relay

判据只有一条：**上游返回的 `Content-Type` 是不是 `video/*` 或 `audio/*`。**

| 上游 | 典型 `Content-Type` | 要不要 relay |
|------|---------------------|--------------|
| 115 / 阿里云盘 / 夸克 等网盘 CDN | `application/octet-stream` | **必须** |
| 自己搭的 nginx / Alist（按扩展名给类型） | `video/mp4` | 不需要，直连即可 |
| 部分 WebDAV | 视服务端实现 | 先试直连，报「播放来源不是可播放的媒体」再加 relay |

为什么插件自己解决不了：Amane 的播放代理硬性校验上游响应头（`src/amane/playback/proxy.py:73`、`:490`），而插件能返回的三种目标里，`UpstreamPlaybackTarget.content_type` **不参与该判定**（`src/amane/plugins/api.py:187`）。插件只能给地址，不能给字节，也不能改响应头。所以 `octet-stream` 必须有中间层改写——这就是 relay 存在的唯一理由。

---

## 快速开始

### 路径 A：直连（上游已经是 `video/*`）

1. 下载 [Releases](../../releases) 里的 `strm.direct-x.y.z.zip`
2. Amane → 设置 → 插件 → 上传插件 → 启用「STRM 直链」
3. 设置里**中转服务地址留空**，直接播

### 路径 B：插件 + 容器 relay（网盘直链，推荐）

```bash
git clone https://github.com/ywbwtw/amane-strm-direct.git
cd amane-strm-direct/relay
docker compose up -d
curl http://127.0.0.1:8025/health     # 期望输出: ok
```

装插件（同上），然后在插件设置里把**中转服务地址**填 `http://<NAS-IP>:8025`。

> ⚠️ 容器**必须**用 `network_mode: host`。用 bridge + 端口映射会出现「浏览器打开 `/health` 正常，一点播放就失败，且中转日志里一条请求都没有」。原因见[排错](#排错)。

### 路径 C：桌面版 / 没有 Docker

`relay.py` 是纯标准库，直接跑进程就行，不需要容器：

```bash
# Windows / macOS / Linux 通用，Python 3.9+
python relay.py --host 0.0.0.0 --port 8025
```

需要开机自启的话，Windows 用「任务计划程序」，macOS 用 `launchd`，Linux 用 `systemd`，命令就是上面这一行。插件设置里的中转地址填 `http://127.0.0.1:8025`。

---

## 部署详解

### 1. 安装插件

- **方式一（推荐）**：Releases 下载 zip → Amane 设置 → 插件 → 上传插件
- **方式二（手动）**：把 `plugins/strm.direct/` 整个目录拷到 Amane 数据目录的 `plugins/sources/strm.direct/`，然后重载插件或重启服务

安装后插件 ID 为 `strm.direct`，播放源显示名「STRM 直链」。它与内置「本机文件」并存：内置的只管磁盘文件，这个只管 `.strm`，互不抢候选。

### 2. 部署 relay

#### Docker Compose（NAS，推荐）

```bash
cd relay
docker compose up -d
docker compose logs -f          # 看启动日志
```

`relay/docker-compose.yml` 已经写好 `network_mode: host` 与 `restart: unless-stopped`，镜像用 `python:3.12-alpine`，只挂载一个 `relay.py`，不装依赖。

#### 裸 Python（桌面版 / 不想用 Docker）

```bash
python relay.py --host 0.0.0.0 --port 8025
```

| 参数 | 默认 | 说明 |
|------|------|------|
| `--host` | `0.0.0.0` | 监听地址。只给本机用可以填 `127.0.0.1` |
| `--port` | `8025` | 监听端口，与插件里的「中转服务地址」保持一致 |
| `--token` | 空 | 设置后请求必须带 `&k=<token>`，插件里「中转服务 token」填同一个值 |

#### 反向代理 / 公网暴露

不建议直接暴露到公网。确实需要时，前面套一层带 HTTPS 与鉴权的 nginx，并把 `--token` 打开；否则任何人拿到 `/p?u=...` 就能借你的中转拉任意 http 地址。

### 3. 验证链路

按顺序做，任何一步不对就停在那一层：

```bash
# ① 中转活着
curl http://<NAS-IP>:8025/health
# -> ok

# ② 中转能取到字节（把 URL 换成你 .strm 里的地址）
U=$(python -c "import base64,sys;print(base64.urlsafe_b64encode(sys.argv[1].encode()).decode().rstrip('='))" 'http://上游地址.mp4')
curl -s -o /dev/null -D - -H "Range: bytes=0-1023" "http://<NAS-IP>:8025/p?u=$U"
# -> HTTP/1.1 206，Content-Type: video/mp4，Content-Range: bytes 0-1023/...

# ③ 中转确实收到了 Amane 的请求
curl -s http://<NAS-IP>:8025/stats | head -40
# -> total 计数上涨，最近记录里有 Amane 的请求
```

③ 的 `total` 一直是 0，说明 Amane 根本没把请求发到中转——八成是网络路径问题（见下一节）。

---

## 插件设置项

| 项 | 默认 | 说明 |
|----|------|------|
| 中转服务地址 | 空 | 填了就走中转，插件不再额外探测；留空则直连上游 |
| 中转服务 token | 空 | relay 用 `--token` 启动时填这里 |
| 播放前跟随跳转 | 开 | 网盘直链常先 302，Amane 播放代理不跟随跳转。仅直连模式生效 |
| 核对上游媒体类型 | 开 | 类型不对时插件自己报出原因，而不是让代理回笼统 502。仅直连模式生效 |
| User-Agent / Referer | 空 | 覆盖出站请求头；经中转时由中转带上 |
| 附加请求头 | 空 | 每行一个，如 `Cookie: xxx` |
| 探测超时 | 15 秒 | 直连模式下跟随跳转那一次请求的超时 |
| 解析结果缓存 | 0 | 0 = 每次播放都重新解析；签名直链不要超过其有效期 |

## `.strm` 支持的写法

| 写法 | 例子 |
|------|------|
| 纯地址 | `http://host/ABP-123.mp4` |
| VLC 风格带头 | `http://host/a.mp4\|Referer=https://site/&User-Agent=UA` |
| JSON | `{"url": "http://host/a.mp4", "headers": {"Referer": "https://site/"}}` |
| VLC 选项行 | `#EXTVLCOPT:http-referrer=https://site/` |

地址以 `.m3u8` 结尾时按 HLS 处理（`HlsPlaybackTarget` + `RelativeHlsLocator`）。

---

## 排错

### 现象：浏览器打开 `/health` 正常，一点播放就报「播放来源失败」，中转日志里没有任何请求

这是本项目最常见的一坑，**原因是 Docker 网络**，不是插件。

Amane 取流会走它的全局网络代理（源码 `StreamClient(proxy=hot.network.proxy)`），不是只让刮削走代理。而 mihomo / clash 这类代理通常跑在宿主网络命名空间里，它去连「本机 IP + docker 发布端口」时会撞上 hairpin NAT，连接直接失败并返回一个空的 `502 Bad Gateway`。

现象特征：中转日志一条请求都没有，因为连接压根没到容器。

修法：把 relay 改成 `network_mode: host`（本仓库的 compose 已经这么写了）。

| 目标 | 网络 | 经全局代理 |
|------|------|-----------|
| 中转 8025 | host | ✅ |
| 中转 8025 | bridge + 端口映射 | ❌ 空 502 |
| 宿主原生进程 | 宿主 | ✅ |

### 现象：`/p` 返回 400「缺少或无法解析 u 参数」

正常。`/p` 必须带 `?u=<base64url>`，直接访问根路径只是说明页。手动测试请按上面「验证链路」②的写法。

### 现象：`206` 有、能播，但拖动进度条卡住

上游不支持 `Range`，或中转没透传。检查 `/stats` 里的 `reply` 状态码：拖动时应当是 `206` 且带 `Content-Range`。

### 现象：播放几秒后中断

- 直连模式：上游签名过期（115 的 CDN 地址很短命）→ 改走中转，中转每次重新跟 302
- 中转模式：上游限速或连接被重置 → 看 `/stats` 里的 `error` 字段

### 现象：Amane 日志里看不到任何有用信息

Amane 会把插件抛出的异常脱敏，`/stats` 是唯一能看到真实上游响应的入口。这也是它存在的意义。

---

## 已知边界

- **不转码。** 只做协议层面的转发与响应头改写，不碰字节。
- **单进程同步 IO。** 一部片子一个线程在拷数据。家庭单路播放够用，**不适合多路 4K 并发**。
- **签名地址会变。** 115 的 CDN 地址每次请求都换，插件存的是 `.strm` 里的稳定地址，中转每次都重新跟一次 302，这点不需要你操心。
- **插件 API 版本 `1`。** 在 Amane 0.23.0 与 0.24.1 上验证过。
- **前端倍速菜单与本插件无关。** Amane 前端 media-chrome 4.19.4 的菜单项 `handleClick` 首行 `stopPropagation()` 会截断 React 委托事件，属上游 bug；装了 Global Speed 之类控速扩展时以扩展为准。

---

## 目录结构

```
plugins/strm.direct/plugin.py     # 插件本体（单文件，无第三方依赖）
plugins/strm.direct/说明.md        # 面向使用者的中文说明
relay/relay.py                    # 中转服务（标准库，零依赖）
relay/docker-compose.yml          # host 网络部署
relay/README.md                   # 中转实现细节
dist/                             # 打包产物，供 Releases 上传
build.py                          # 一键打包
```

## 打包

```bash
python build.py          # 生成 dist/strm.direct-<ver>.zip 与 dist/strm-relay-<ver>.zip
python build.py --check  # 只校验文件齐全与版本号
```

## License

MIT
