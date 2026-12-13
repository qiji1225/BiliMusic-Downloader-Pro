# bin 目录说明

本目录放置外部可执行文件，**不纳入 Git 仓库**（FFmpeg 单文件超过 GitHub 的 100 MB 限制）。

需要转码功能时，请把 `ffmpeg.exe`（可选 `ffprobe.exe`）放到本目录：

- 直接下载：https://www.gyan.dev/ffmpeg/builds/ （essentials 版即可）
- 或者下载 Release 里的 `BiliMusic-Downloader-Pro_WebUI_Beta-*-Windows.zip`，里面 `app/bin/` 已经自带 FFmpeg

缺少 `ffmpeg.exe` 时程序仍可下载音频，但不会转码为 mp3。
