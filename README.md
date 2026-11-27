# 直播与点播订阅

汇总公开媒体地址，在 Windows 本机定时实测并更新。把对应的 Raw 地址添加到支持网络 M3U 的播放器，或通过 JSON 读取目录。

## 订阅地址

| 内容 | 直接使用 | 内容范围 |
| --- | --- | --- |
| 直播 | [live.m3u](https://raw.githubusercontent.com/taizi123789/iptv-vod/refs/heads/main/live.m3u) | 中文频道、地方公共频道、国际新闻等 |
| 点播 | [vod.m3u](https://raw.githubusercontent.com/taizi123789/iptv-vod/refs/heads/main/vod.m3u) | 开源动画、太空科普及通过检测的经典影视 |
| 程序调用 | [catalog.json](https://raw.githubusercontent.com/taizi123789/iptv-vod/refs/heads/main/catalog.json) | `live` 和 `vod` 两个数组，每条包含标题、URL、来源和频道 ID |

在 VLC 中选择「媒体 → 打开网络串流」并粘贴链接。M3U 条目按来源分组。HLS、DASH、MP4 等媒体的实际播放取决于播放器支持和所在网络。

## 来源

- 直播取自 IPTV-org 的地区清单、Free-TV 的全球清单和 TVBox Desktop 预设中的公开 IPv4 清单。本页的订阅和用法参考前两个项目。[IPTV-org](https://github.com/iptv-org/iptv) · [Free-TV](https://github.com/Free-TV/IPTV)
- 点播候选包括 Blender 开源动画、NASA 太空影像、AndroidX Media3 的演示资源，以及 PublicDomainM3U 收集的经典影视。[Blender](https://video.blender.org/c/blender_open_movies/videos) · [NASA](https://images.nasa.gov/) · [AndroidX Media3](https://github.com/androidx/media) · [PublicDomainM3U](https://github.com/OnlineM3U/publicdomainm3u)
- 每条媒体从上游地址播放。完整来源、分组选取条件和检测参数见 [sources.json](sources.json)。

## 检测与更新

- 按分类和 URL 去重，使用 FFmpeg 实际解码 12 帧视频。超时、解码失败或无法访问的地址会从本轮订阅排除。
- 上游清单临时失联时，使用七天以内的候选缓存重新检测。如果没有可用缓存，或整类媒体没有通过检测，则沿用上一版订阅。
- Windows 计划任务 `GitHub Stream Catalogue` 每天北京时间 02:15、08:15、14:15、20:15 执行。任务使用已登录的 Windows 账户，锁屏可运行。Git 仅在订阅内容有变化时创建更新提交。
- 最近一轮检测结果保存在维护电脑的 `.state/latest.json`。

## 本地运行

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -X utf8 refresh.py
```

在 `sources.json` 中添加 `m3u` 或 `iptv-txt` 清单、`direct` 媒体地址或 `media3` 测试目录。可用 `match`、`exclude` 和 `limit` 调整每个上游的候选范围。

要在另一台 Windows 电脑发布到自己的仓库，先更新上方订阅链接，配置 Git 的 `origin` 和当前 Windows 用户的 GitHub 凭据，再安装任务。

```powershell
.\.venv\Scripts\python.exe -X utf8 refresh.py --publish
PowerShell -NoProfile -ExecutionPolicy Bypass -File .\register-task.ps1 -Publish
```
