# strm-relay

把上游字节原样转出、只把 `Content-Type` 改成视频类型的最小反向代理。给 Amane 的 STRM 直链播放补最后一环。

## 为什么需要

Amane 的播放代理（`src/amane/playback/proxy.py`）对上游响应有两条硬性判定：

- `follow_redirects=False`：上游 302 直接 502「播放来源重定向被拒绝」
- 只放行 `video/*` 与 `audio/*`：上游回 `application/octet-stream` 直接 502「播放来源不是可播放的媒体」

实测 115 的 CDN 直链（`cdnfhnfile.115cdn.net`）对 `.mp4` 一律返回 `application/octet-stream`，
不论 HEAD / GET、不论带不带 `Accept: video/mp4`。所以这条路必须有一层中转。

这一层**不改内容、不缓存、不转码**，只做三件事：跟跳转、把 Content-Type 写成视频类型、把
`Range` / `Content-Range` / 状态码原样透传（所以拖动进度条正常）。

## 部署（Docker，推荐）

```bash
mkdir -p /vol1/1000/docker/strm-relay && cd /vol1/1000/docker/strm-relay
# 把 relay.py 与 docker-compose.yml 放进这个目录
docker compose up -d
curl http://192.168.31.7:8025/health
```

> **必须用 `network_mode: host`**（compose 文件里已经写好），不要改成「bridge + `ports: 8025:8025`」。
> 原因见下面「为什么必须 host 网络」。

要带 token 就把 command 改成：

```yaml
    command: ["python", "/app/relay.py", "--port", "8025", "--token", "换成你的口令"]
```

然后插件里「中转服务 token」填同一个值。

## 为什么必须 host 网络

Amane 的播放取流会走它的**全局网络代理**（源码 `StreamClient(proxy=hot.network.proxy)`），
不是只让刮削走代理。mihomo 这类代理跑在宿主网络命名空间里，它去连「本机 IP + docker 发布端口」
会撞上 hairpin NAT：连接失败，代理自己回一个空的 `502 Bad Gateway`，中转根本收不到请求。

现象很迷惑：浏览器直接打开 `http://NAS:8025/health` 正常，一点播放就报「播放来源失败」，
中转日志里一条取流请求都没有。

实测对照（同一台 NAS，同一个代理）：

| 目标 | 网络类型 | 经代理访问 |
|------|----------|-----------|
| smartstrm 8024 | host | ✅ 302 |
| fnOS 5667 | 宿主进程 | ✅ |
| amane 8230 | bridge 发布端口 | ❌ 502 |
| 中转 8025 | bridge 发布端口 | ❌ 502 |
| 中转 8025 | **host** | ✅ 200 |

## 不用 Docker 的话

fnOS 上装了 Python 3 就能直接跑：

```bash
python3 relay.py --port 8025
```

## 接口

```
GET /         说明页 (浏览器直接打开能看到这页, 不是播放接口)
GET /health   自检, 返回 ok
GET /stats    诊断: 收到多少请求、返回码统计、最近 40 条的来源 IP / Range / 上游地址 / 状态码
GET /p?u=<base64url 的上游地址>&ct=<可选 Content-Type>&h=<可选 base64url 的 JSON 请求头>&k=<可选 token>
```

播放不通时先看 `/stats`：`total` 一直是 0 说明请求根本没到，问题在 Amane 侧或插件设置；
有记录则看 `reply` / `upstream` / `error` 三个字段就能定责。

插件会自己拼 `/p?...` 这个地址，你不需要手写；插件设置里只填根地址（如 `http://192.168.31.7:8025`），不要带 `/p`。

> 直接访问根路径以外没有 `u` 的路径会返回 `400 缺少或无法解析 u 参数`，这是正常的——它只服务插件，不是给人点的网页。

自检（把 U 换成任意直链的 base64url）：

```bash
U=$(python3 -c "import base64;print(base64.urlsafe_b64encode(b'http://192.168.31.7:8024/smartstrm/...mp4').decode().rstrip('='))")
curl -sI "http://192.168.31.7:8025/p?u=$U"                    # 期望 Content-Type: video/mp4
curl -s -o /dev/null -D - -H 'Range: bytes=0-0' "http://192.168.31.7:8025/p?u=$U"   # 期望 206
```

## 注意

- 服务默认监听 `0.0.0.0:8025`，只在局域网用；不要往公网映射。
- 一部片子一个线程在拷数据，家庭单路播放够用；多路 4K 并发会吃 CPU。
- 只做 http/https，不缓存、不写盘，日志只打一行请求行。
