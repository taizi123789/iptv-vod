# IPTV VOD

按频道分类的直播订阅和点播目录。把 M3U 或 TXT 链接添加到支持相应格式的播放器。同一频道的备用线路紧挨排列，使用相同的频道名称。

**更新时间** 2026-11-27 16:42:09（北京时间）

## 订阅

| 格式 | 订阅地址 | 内容 |
| --- | --- | --- |
| TVBox Desktop 订阅 | [tvbox.json](https://raw.githubusercontent.com/taizi123789/iptv-vod/refs/heads/main/tvbox.json) | 在客户端的订阅入口导入，包含直播和公开点播 |
| 直播 M3U | [live.m3u](https://raw.githubusercontent.com/taizi123789/iptv-vod/refs/heads/main/live.m3u) | 央视、卫视、地方、港澳台和国际频道 |
| 直播 TXT | [live.txt](https://raw.githubusercontent.com/taizi123789/iptv-vod/refs/heads/main/live.txt) | 与直播 M3U 相同的频道和线路，使用 `#genre#` 分组 |
| 点播 M3U | [vod.m3u](https://raw.githubusercontent.com/taizi123789/iptv-vod/refs/heads/main/vod.m3u) | 经筛选的公开影片、动画和科普 |
| 程序调用 JSON | [catalog.json](https://raw.githubusercontent.com/taizi123789/iptv-vod/refs/heads/main/catalog.json) | `live` 和 `vod` 两个数组，包含频道名称、分组、来源和地址 |

VLC 可通过「媒体 → 打开网络串流」导入 M3U。订阅中的地址由上游提供，实际播放受播放器、运营商和所在地区影响。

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
