# IPTV VOD

国内电视直播与影视点播。TivPlay 使用仓库首页地址 `https://github.com/taizi123789/iptv-vod`，自动扫描下面的订阅文件。点播在「片库」中查看，也可以搜索剧名。

**更新时间** 2026-12-05 13:28:24（北京时间）

## 订阅

| 格式 | 订阅地址 | 内容 |
| --- | --- | --- |
| 点播 M3U | [vod.m3u](https://cdn.jsdelivr.net/gh/taizi123789/iptv-vod@main/vod.m3u) | 自动收录并检测的影视剧集、电影和综艺 |
| HTTPS 目录 | [tivplay.json](https://cdn.jsdelivr.net/gh/taizi123789/iptv-vod@main/tivplay.json) | 仓库扫描使用的 HTTPS 直播和点播 |
| 直播 M3U | [live.m3u](https://raw.githubusercontent.com/taizi123789/iptv-vod/main/live.m3u) | 央视、卫视、地方和港澳台频道 |
| 直播 TXT | [live.txt](https://raw.githubusercontent.com/taizi123789/iptv-vod/main/live.txt) | 与直播 M3U 相同的频道和线路，使用 `#genre#` 分组 |
| 程序调用 JSON | [catalog.json](https://raw.githubusercontent.com/taizi123789/iptv-vod/main/catalog.json) | `live` 和 `vod` 两个数组，包含频道名称、分组、来源和地址 |

同一直播频道的备用线路使用相同名称。VLC 可通过「媒体 → 打开网络串流」导入 M3U。订阅中的地址由上游提供，实际播放受播放器、运营商和所在地区影响。

点播随采集源更新。云端复测失败时，仍在上游的线路可以沿用最近七天内的成功检测记录，复测会在每次刷新时继续进行。

## 本地维护

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -X utf8 refresh.py
```

配置 Git 的 `origin` 和当前 Windows 用户的 GitHub 凭据后，可以验证推送并注册计划任务。

```powershell
.\.venv\Scripts\python.exe -X utf8 refresh.py --publish
PowerShell -NoProfile -ExecutionPolicy Bypass -File .\register-task.ps1 -Publish
```
