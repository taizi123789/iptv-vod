# IPTV VOD

按频道分类的直播订阅和点播目录。把 M3U 或 TXT 链接添加到支持相应格式的播放器。同一频道的备用线路紧挨排列，使用相同的频道名称。

## 订阅

| 格式 | 订阅地址 | 内容 |
| --- | --- | --- |
| 直播 M3U | [live.m3u](https://raw.githubusercontent.com/taizi123789/iptv-vod/refs/heads/main/live.m3u) | 央视、卫视、地方、港澳台和国际频道 |
| 直播 TXT | [live.txt](https://raw.githubusercontent.com/taizi123789/iptv-vod/refs/heads/main/live.txt) | 与直播 M3U 相同的频道和线路，使用 `#genre#` 分组 |
| 点播 M3U | [vod.m3u](https://raw.githubusercontent.com/taizi123789/iptv-vod/refs/heads/main/vod.m3u) | 经筛选的公开影片、动画和科普 |
| JSON | [catalog.json](https://raw.githubusercontent.com/taizi123789/iptv-vod/refs/heads/main/catalog.json) | `live` 和 `vod` 两个数组，包含频道名称、分组、来源和地址 |

VLC 可通过「媒体 → 打开网络串流」导入 M3U。订阅中的地址由上游提供，实际播放受播放器、运营商和所在地区影响。

## 跟踪的上游

- 每轮读取 Guovin 发布的 IPv4 和 IPv6 M3U。[Guovin/iptv-api](https://github.com/Guovin/iptv-api)
- 每轮读取 imDazui 的目录并从匹配的国内电视台清单中选择日期最新的一份。[imDazui/Tvlist-awesome-m3u-m3u8](https://github.com/imDazui/Tvlist-awesome-m3u-m3u8)
- 每轮读取 ngo5 的目录并核对其中的 YueChan 和 iptv_alive 订阅入口。[ngo5/IPTV](https://github.com/ngo5/IPTV)
- IPTV-org、Free-TV 和公开 IPv4 清单补充直播线路。点播选自逐项配置的公开片库。完整入口见 [sources.json](sources.json)。

## 过滤与更新

- 直播先匹配 [频道白名单](channels.json)。点播按单片配置或按片名白名单筛选。成人标记会从标题、分组、频道元数据和地址中拦截。
- 同名频道归并，多来源的相同地址去重。超时和解码失败会剔除。通过 FFmpeg 解码约两秒的候选地址，每频道最多发布五条。
- 上游清单暂不可读时，可用七天内的候选缓存重新探测。其他上游继续刷新。检测结果保存在维护电脑的 `.state/latest.json`。
- Windows 计划任务 `GitHub Stream Catalogue` 每天北京时间 02:15、08:15、14:15、20:15 检查并推送。任务使用已登录的 Windows 账户，锁屏可运行。任务直接调用本机 Python 和 FFmpeg。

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
