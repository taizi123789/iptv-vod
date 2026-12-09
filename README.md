# IPTV VOD

国内电视直播与大陆影视点播。TivPlay 使用仓库首页地址 `https://github.com/taizi123789/iptv-vod`。在「按来源查看」打开 `iptv-vod` 的导入清单，央视、卫视、地方及港澳台直播分组在影视点播前面。

**更新时间** 2026-12-10 03:49:40（北京时间）

## 订阅

| 格式 | 订阅地址 | 内容 |
| --- | --- | --- |
| 仓库导入 | [tivplay.m3u](https://ghfast.top/https://raw.githubusercontent.com/taizi123789/iptv-vod/main/tivplay.m3u) · [备用](https://fastly.jsdelivr.net/gh/taizi123789/iptv-vod@main/tivplay.m3u) | 直播排在点播前，供 TivPlay 自动扫描 |
| 直播 M3U | [live.m3u](https://raw.githubusercontent.com/taizi123789/iptv-vod/main/live.m3u) | 央视、卫视、地方和港澳台频道 |
| 完整点播 M3U | [vod.m3u](https://raw.githubusercontent.com/taizi123789/iptv-vod/main/vod.m3u) | 所有已收录的大陆剧集、电影、综艺、动画等 |
| 直播 TXT | [live.txt](https://raw.githubusercontent.com/taizi123789/iptv-vod/main/live.txt) | 与直播 M3U 相同的频道和线路，使用 `#genre#` 分组 |
| 程序调用 JSON | [catalog.json](https://raw.githubusercontent.com/taizi123789/iptv-vod/main/catalog.json) | `live` 和 `vod` 两个数组，包含频道名称、分组、来源和地址 |

同一直播频道的备用线路使用相同名称。VLC 可通过「媒体 → 打开网络串流」导入 M3U。订阅中的地址由上游提供，实际播放受播放器、运营商和所在地区影响。

点播按采集源分页检测并累计收录，定期复测已有线路。TivPlay 单次最多导入 1,000 条，完整点播清单可在支持 M3U 的播放器中打开。GitHub Actions 每天北京时间 02:00、08:00、14:00、20:00 执行刷新。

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
