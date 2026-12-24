# GitHub Pages 介绍页文案（EN / 中）

这份文件只是文案内容，不是站点目录，也没有引入任何站点依赖。要把介绍页挂起来时，把下面对应语言的一节整段贴进站点的首页 Markdown 即可；链接已经写成绝对地址，图片位置留了占位说明，发布前按说明补图。产品名统一用 `UpinStudio`，对外地址统一用 `yuymf/UpinStudio`。指向仓内文档的 `blob/main/...` 链接按默认分支 `main` 写，发布时若默认分支不同，替换这一段路径即可。

---

## English

# UpinStudio

**Your own footage, split into shots, one keyframe each, with the cut points exported as a DaVinci Resolve EDL.**

UpinStudio is a local video asset tool for people who edit in DaVinci Resolve. You hand it video files from your disk. It splits each file at its shot boundaries on CPU, saves one keyframe and one thumbnail per shot, measures how much the picture moves inside each shot, and puts the shots on a wall you can filter and step through. In the workbench you download a CMX3600 EDL: one CUT per shot, with source timecodes.

Three Docker containers run on your machine: PostgreSQL with pgvector, the web panel and one CPU worker. No GPU, no model download, no account, no telemetry. The panel reads files on your machine; the first run builds an image and pulls base images from Docker Hub, so it needs a network connection at that point.

<!-- 图片占位：待补自绘/合成界面示意图（须标注「界面示意·合成画面」）；真实实例截图不进发行包。 -->

## Install

Press the green **Code** button on the [repository page](https://github.com/yuymf/UpinStudio) and choose **Download ZIP**, or take a packaged zip from the [Releases](https://github.com/yuymf/UpinStudio/releases) page if that version ships one. Unzip into a folder you plan to keep: `./data` and `./pgdata` grow there. From inside that folder:

```bash
bash scripts/quickstart.sh            # start
curl -s http://127.0.0.1:3920/health # check the panel answers
bash scripts/quickstart.sh stop       # stop, keeping containers and data
```

You need Docker Engine or Docker Desktop with the `docker compose` subcommand of Docker Compose (`docker compose version` prints a version number; the one we tested is v5.5.1), `curl`, and a shell. When the panel answers, the default address is <http://127.0.0.1:3920>. On first run the script writes two random passwords into `.env.selfhost` (mode 0600) and prints where to find the login one. It waits up to 180 seconds for `/health` to report ok and listens on 127.0.0.1 only.

## What it does, and where it stops

Import local files (mp4, mov, mkv, webm, avi, m4v; up to 50 files of 8 GiB each per batch), get one keyframe and one 160px thumbnail per shot, filter the shot wall by 「运动」 and 「时长」, preview in the lightbox, and export EDL or CSV. The worker rejects clips shorter than 0.5s or at least 95% black.

There is no AI in this edition: no vision tagging, transcription, BGM recognition, design reverse-engineering or vector search. The detector uses ffmpeg's frame-difference scene score (threshold 0.3), so dissolves and fades usually get missed. Every CUT in the EDL points at the same source clip. The panel writes the EDL file; importing it into Resolve is your step. The interface is Chinese. The launcher is tested on Linux, not tested on macOS, and does not cover Windows. The SRT download returns an error because there is no transcript, and the URL-import tabs need host-side downloaders.

## Docs, feedback, license

[First run: from one clip to an EDL](https://github.com/yuymf/UpinStudio/blob/main/docs/FIRST-RUN.md) · [中文首片教程](https://github.com/yuymf/UpinStudio/blob/main/docs/FIRST-RUN.zh-CN.md) · [Contributing](https://github.com/yuymf/UpinStudio/blob/main/CONTRIBUTING.md) · [Security policy](https://github.com/yuymf/UpinStudio/blob/main/SECURITY.md)

Install problems go to the **安装反馈 / Install feedback** [issue form](https://github.com/yuymf/UpinStudio/issues/new/choose), workflows to **场景需求 / Use-case request**. [Discussions](https://github.com/yuymf/UpinStudio/discussions) is there for longer questions if that tab is open; security reports go through the policy above, never a public issue. Scrub passwords, personal paths, internal addresses, real clip names and footage you do not own before posting. This is a small project with no response-time guarantee.

Code is [Apache-2.0](https://github.com/yuymf/UpinStudio/blob/main/LICENSE), the technique dictionary is [CC BY 4.0](https://github.com/yuymf/UpinStudio/blob/main/LICENSE-DATA), and [LICENSE-NOTICE.md](https://github.com/yuymf/UpinStudio/blob/main/LICENSE-NOTICE.md) carries the third-party notices.

---

## 简体中文

# UpinStudio

**自己拍的片子丢进去，按镜头切开，一镜一张关键帧，切点导出成达芬奇能读的 EDL（剪辑决策表）。**

UpinStudio 是给在达芬奇里剪片的人用的本地素材工具。它吃你硬盘上的视频文件：用 CPU 把每个文件按镜头切开，每个镜头存一张关键帧和一张缩略图，用 ffmpeg 实测这个镜头画面动了多少，然后把镜头铺成一面能筛、能一镜一镜翻的墙。找到想要的，进拉片工作台，下一个 CMX3600 EDL，每个镜头一条 CUT，带源时间码。

整套东西是三个 Docker 容器：带 pgvector 的 PostgreSQL、Web 面板、一条 CPU 处理腿。不要 GPU，不下载模型，不注册账号，不做遥测。面板读的是本机文件；首次运行要构建镜像，会从 Docker Hub 拉基础镜像，这一步需要联网。

<!-- 图片占位：待补自绘/合成界面示意图（须标注「界面示意·合成画面」）；真实实例截图不进发行包。 -->

## 安装

在[仓库页面](https://github.com/yuymf/UpinStudio)点绿色 **Code** 按钮选 **Download ZIP**，或者从 [Releases](https://github.com/yuymf/UpinStudio/releases) 页面下某个版本附带的打包 zip（若该版本提供）。解压到一个你打算长期放数据的地方，`./data` 和 `./pgdata` 会长在这里。在解压出来的目录里跑：

```bash
bash scripts/quickstart.sh            # 起
curl -s http://127.0.0.1:3920/health # 看面板有没有应答
bash scripts/quickstart.sh stop       # 停，容器和数据都留着
```

需要 Docker Engine 或 Docker Desktop，并且带 `docker compose` 子命令（`docker compose version` 能打出版本号；我们实测的是 v5.5.1），还要有 `curl` 和一个 shell。面板应答后默认地址是 <http://127.0.0.1:3920>。首次运行脚本会把两个随机口令写进 `.env.selfhost`（权限 0600），终端只告诉你登录口令在哪。它最多等 `/health` 返回 ok 等 180 秒，面板只监听 127.0.0.1。

## 能做什么，边界在哪

能导入本地文件（mp4、mov、mkv、webm、avi、m4v；一批最多 50 个、单个最大 8 GiB），一镜一张关键帧加一张长边 160 的缩略图，按「运动」和「时长」筛镜头墙，在光箱里看画面，导出 EDL 或 CSV。短于 0.5 秒、或者 95% 以上是黑场的片子会被 worker 拒掉。

这个版本没有 AI：不带视觉打标、语音转写、BGM 识曲、设计逆向，也没有向量检索。拆镜用 ffmpeg 的帧差场景分（阈值 0.3），叠化和淡入淡出一般会漏。EDL 里每条 CUT 指向同一支源片。面板只写 EDL 文件，把它导进达芬奇是你自己那一步。界面是中文的。启动脚本在 Linux 实测，macOS 未实测，Windows 未覆盖。没有字幕，所以点 SRT 下载会报错；贴链接导入的两个页签要宿主机上的下载器。

## 文档、反馈、许可

[首片教程：从导入到 EDL](https://github.com/yuymf/UpinStudio/blob/main/docs/FIRST-RUN.md) · [中文首片教程](https://github.com/yuymf/UpinStudio/blob/main/docs/FIRST-RUN.zh-CN.md) · [贡献说明](https://github.com/yuymf/UpinStudio/blob/main/CONTRIBUTING.md) · [安全政策](https://github.com/yuymf/UpinStudio/blob/main/SECURITY.md)

装不上或行为奇怪走「安装反馈 / Install feedback」[issue 表单](https://github.com/yuymf/UpinStudio/issues/new/choose)，剪片流程走「场景需求 / Use-case request」；[Discussions](https://github.com/yuymf/UpinStudio/discussions) 若已开，用来聊长一点的问题。安全问题按上面的政策私下报告，别开公开 issue。发之前把口令、个人路径、内网地址、真实片名和没有权利发布的画面都删掉。项目很小，没有响应时间承诺。

代码 [Apache-2.0](https://github.com/yuymf/UpinStudio/blob/main/LICENSE)，技法字典 [CC BY 4.0](https://github.com/yuymf/UpinStudio/blob/main/LICENSE-DATA)，第三方声明见 [LICENSE-NOTICE.md](https://github.com/yuymf/UpinStudio/blob/main/LICENSE-NOTICE.md)。
