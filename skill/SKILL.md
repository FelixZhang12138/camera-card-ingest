---
name: camera-card-ingest
description: Use when Felix wants to import a camera SD card into his archive drive, check it against what was already migrated, cull photos, triage videos, and clear the card for reuse.
---

# 相机卡导入 → 选片 → 清卡

工具在 GitHub `FelixZhang12138/camera-card-ingest`，部署在归档盘 `E:\相机原片\_工具\`（= 仓库的 `tool/`）。
目标：用户花的时间最少，原片绝不丢。卡只在校验全部一致后，由用户**在相机里**格式化。

## 0. 环境（每次先确认）

- 需要用户的电脑已连接，且接入了**卡所在的盘**和**归档盘**两个文件夹。
- `device_bash`（Linux 虚拟机）通常能挂载移动硬盘（E:），但**挂载不了 SD 卡（F:）**：`mnt/f failed to mount`。所以：
  - 读卡只能用 `device_list_dir`（递归最多 2000 条，超了就逐个 `DCIM\<文件夹>` 列）和 `device_stage_files`。
  - 复制必须在 Windows 上跑，也就是让用户双击 `1-导入相机卡.bat`（PowerShell 5.1）。
- `device_bash` 每次调用最长 180 秒，**调用结束后后台进程会被关掉**（`nohup`/`setsid` 都没用）。所以长任务都要能分段跑：`cull.py scan --time-limit 120`，反复调用直到 `pending` 为 0。
- `device_bash` 偶尔会断开（`Device disconnected`）。Windows 上的导入不受影响，重连后看 `_导入记录` 就行。
- `device_commit_files` 覆盖同一个目标文件时，有时会写进旧版本。更新文件时换一个新的暂存路径（比如 `outputs/v2/`），提交后用 grep 确认。
- 云端容器不能直接新建 GitHub 仓库（`POST /user/repos` 被拒），只能在用户的 Chrome 里打开 github.com/new 建。推送还需要用户在 Claude GitHub App 的设置里勾选这个仓库。

## 1. 只读扫描卡（几分钟）

- 列出 `DCIM` 下的文件夹。Sony 文件夹名是 `序号(3) + 年份末位 + 月 + 日`，比如 `16551030` = 2025-10-30。
- 统计每个文件夹的 JPG、RAW 数量和大小；列出 `PRIVATE\M4ROOT\CLIP` 下的 MP4。只剩 XML、没有 MP4 的，说明视频之前已经删掉或迁走。`SUB` 里是代理文件，`THMBNL` 里是视频封面。
- 卡上可能有和照片无关的东西（这次就有一个空的 `SteamLibrary`），先列给用户看，由用户决定要不要。
- 给用户一份简短报告：总量、日期范围、拍得最多的几天、视频大小分布。

## 2. 和归档对比，避免重复

- 归档位置：`E:\相机原片\`（新结构），以及旧的 `E:\635\备份图`（Sony 文件夹，迁到 2024-01-19 的 DSC03556 为止）、`E:\635\备份`、`E:\635\视频`。
- 在 `device_bash` 里用 `find … -printf '%s\t%TY-%Tm-%Td\t%p'` 给 E 盘建一个索引。
- **不要只按文件名判断重复。** 相机编号到 9999 后会从头再数，同名文件可能是不同年份的不同照片。要按「文件名 + 大小 + 日期」判断。最好的线索是编号是否连续：上一次迁移的最后一张，和这张卡的第一张。
- 导入脚本自带去重：目标位置已有同名且大小相同的文件会跳过复制，但仍会校验 MD5；同名但大小不同的会加 `_1` 后缀。

## 3. 导入（用户双击一次，其余不用管）

- 确认 `E:\相机原片\_工具\` 里的工具是最新版本；没有就从仓库的 `tool/` 部署过去（`device_commit_files`）。
- 让用户双击 `1-导入相机卡.bat`。问盘符时回车（默认 F），核对计划里的数字，输入 Y。
- 进度不用问用户：在 `device_bash` 里看 `du -sm E:/相机原片/照片 视频`，以及 `_导入记录\<名字>\计划清单.csv`（用 Python 统计各类型的数量，和第 1 步的报告对一下）。
- 速度参考（2026-10-30，卡 1，94 GB）：复制 26.4 分钟（每秒约 45–65 MB，瓶颈在读卡器或 USB 口），校验 14.3 分钟。4,288 个文件全部一致。
- 读 `导入摘要.txt`，必须是「全部一致」才告诉用户可以格式化。

## 4. 扫描（Claude 在 device_bash 里跑，不占用户时间）

照片复制完（视频还在复制时）就可以开始扫描：读卡是瓶颈，硬盘还有余力。

```
cd ~/mnt/e/相机原片/_工具/cull
timeout 170 python3 cull.py scan ~/mnt/e/相机原片/照片 --workers 4 --time-limit 120   # 重复，直到显示「完成」
timeout 170 python3 cull.py vscan ~/mnt/e/相机原片/视频                                 # 用虚拟机里的 ffmpeg，98 段约 1 分钟
```

- Sony 的 JPG 是 MPO 格式，文件末尾带一张 1616×1080 的预览图（约 400 KB）。`scan` 只读这张预览，不读整张 12 MB 的原图。
- 速度：和复制或校验同时跑时每秒 2–4 张，单独跑时每秒约 9 张。3,521 个镜头分成 1,854 组。
- 想抽查分组效果，可以用缓存里的缩略图拼一张对比图，用 `device_stage_files` 拿回来看。

两个命令都是增量的，下一张卡导入后再跑一次就行。

## 5. 用户选片

- 双击 `2-选片.bat`，浏览器打开 `http://127.0.0.1:8765`。
  - 照片：Enter 采用建议，1/2/3/4 选分类，G 切换整天网格，Z 撤销。
  - 视频：点「保留 / 已标删除」切换。
- 选完后双击 `3-复制精选到待修图.bat`（选中的照片复制到 `_待修图\<分类>\`，有 RAW 时复制 RAW），再用像素蛋糕修图。
- 视频选完后双击 `4-移走标记删除的视频.bat`，标记删除的移到 `视频\_待删除\`。真删由用户自己来。

## 6. 收尾

- 在项目文档里记一笔：这张卡的日期范围、数量、导入记录在哪个文件夹。
- 工具有改动就提交到仓库。如果仓库还没推送过（截至 2026-10-30 还没有），代码和完整提交记录在 `E:\相机原片\_工具\camera-card-ingest.bundle`：用 `device_stage_files` 把它拿到云端，`git clone` 这个 bundle，提交后再推送；同时更新 E 盘上的 bundle。
