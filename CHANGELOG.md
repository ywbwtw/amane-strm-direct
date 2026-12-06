# 更新记录

版本号两套：插件 `strm.direct` 与中转 `strm-relay` 独立演进，发布时各自打 zip。

## strm.direct 0.2.1 — 2026-11-03

- 直连模式：`Range: bytes=0-0` 探一次上游，跟随 302 后核对媒体类型，失败回落到原地址而不是整片读入
- 新增「核对上游媒体类型」开关：类型不对时在插件里报出可读原因，不再让代理回笼统 502
- 新增「解析结果缓存」：0 表示每次播放重新解析，签名直链不会用到过期地址
- 支持四种 `.strm` 写法：纯地址、`url|Referer=..&User-Agent=..`、JSON、`#EXTVLCOPT:`
- `.m3u8` 走 `HlsPlaybackTarget` + `RelativeHlsLocator`
- 同目录 `.srt` / `.vtt` 侧挂字幕自动转 WebVTT
- AVI / WMV / RMVB 等浏览器解不了的容器列为不可播并给出原因

## strm.direct 0.2.0 — 2026-11-03

- 首个可用版本：把 `.strm` 解析成 `UpstreamPlaybackTarget` 交给 Amane 反向代理

## strm-relay 1.2 — 2026-11-03

- **必须 host 网络**：`docker-compose.yml` 改为 `network_mode: host`，修复经全局代理访问 bridge 发布端口时的空 502
- 根路径改为说明页，不再返回「缺少 u 参数」的 400
- 新增 `/stats`：最近 40 条请求的 client / range / 上游状态 / 错误，用于定位「请求根本没到中转」

## strm-relay 1.1 — 2026-11-03

- 新增 `/health`、`--token`、`/stats`
- 自己跟 302（最多 5 跳），把 `Content-Type` 改写为 `video/mp4`，透传 `Range` / `Content-Range` / 状态码

## strm-relay 1.0 — 2026-11-03

- 首个版本：`/p?u=<base64url>&ct=..&h=..&k=..` 取流，不缓存不转码
