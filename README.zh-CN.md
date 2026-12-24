<p align="center">
  <img src="docs/assets/brand/upinstudio-logo.png" alt="UpinStudio" width="380">
</p>

# UpinStudio

**自己拍的片子丢进去，按镜头切开，每个镜头一张关键帧，切点导出成达芬奇能读的 EDL（剪辑决策表）。**

UpinStudio 是给在达芬奇里剪片的人用的本地素材工具。它吃你硬盘上的视频文件：用 CPU 把每个文件按镜头切开，每个镜头存一张关键帧和一张缩略图，用 ffmpeg 实测这个镜头画面动了多少，然后把镜头铺成一面能筛、能翻的墙。找到想要的，进拉片工作台，下一个 CMX3600 EDL（每个镜头一条 CUT，带源时间码）拿回达芬奇。

整套东西是三个 Docker 容器：带 pgvector 的 PostgreSQL、Web 面板、一条 CPU 处理腿。不要 GPU，不下载模型，不注册账号，不做遥测。

<p align="center"><a href="README.md">English</a> · <b>简体中文</b></p>

<p align="center">
  <a href="#界面一览">界面一览</a> ·
  <a href="#跑起来">跑起来</a> ·
  <a href="#能做什么">能做什么</a> ·
  <a href="#不做什么">不做什么</a> ·
  <a href="#你的数据在哪">数据在哪</a> ·
  <a href="#停止-升级-备份">停止、升级、备份</a> ·
  <a href="#更多文档">更多文档</a> ·
  <a href="#反馈与交流">反馈与交流</a> ·
  <a href="#许可">许可</a>
</p>

<p align="center"><sub>
  <a href="https://github.com/yuymf/UpinStudio/releases">Releases</a> ·
  <a href="https://github.com/yuymf/UpinStudio/issues/new/choose">Issues</a> ·
  <a href="https://github.com/yuymf/UpinStudio/discussions">Discussions</a>
</sub></p>

<a id="界面一览"></a>

## 界面一览

<p align="center">
  <img src="docs/assets/brand/upinstudio-logo.png" alt="UpinStudio" width="380">
</p>

这块界面图的位置先空着。真实运行实例的截图不进发行包；以后要补，只能是纯自绘合成的界面示意图，并且标注「界面示意·合成画面」，画面里不能带真实素材。现在先用 logo 占位。镜头墙长什么样，看下面[能做什么](#能做什么)那一节的文字。

<a id="跑起来"></a>

## 跑起来

按下面第 1 步解压好目录后，就三条命令，都在那个目录里跑：

```bash
bash scripts/quickstart.sh            # 起：构建镜像，写出 .env.selfhost
curl -s http://127.0.0.1:3920/health # 看面板有没有应答
bash scripts/quickstart.sh stop       # 停，容器和数据都留着
```

需要 Docker Engine 或 Docker Desktop，并且带 `docker compose` 子命令（`docker compose version` 能打出版本号；我们实测的是 v5.5.1），还要有 `curl` 和一个 shell。首次运行要构建镜像，会从 Docker Hub 拉基础镜像。

1. 在这个仓库的 GitHub 页面上点绿色 **Code** 按钮，选 **Download ZIP**，解压到一个你打算长期放数据的地方。解压出来的这个目录就用来放数据。
2. 打开终端，进到那个目录：

```bash
bash scripts/quickstart.sh
```

3. 面板应答后它会打印访问地址，默认 <http://127.0.0.1:3920>。
4. 打开这个地址，登录。首次运行时脚本生成了两个随机密码（登录口令和数据库口令），都写进 `.env.selfhost`（权限 0600）；终端只告诉你登录口令在哪：这个文件里的 `INSP_LOGIN_PASSWORD` 那一行。两个口令都不会回显。
5. 要停：

```bash
bash scripts/quickstart.sh stop
```

再跑一遍沿用已有的密码和已有数据，也不覆盖你改过的配置。它会等 `/health` 返回 ok，最多 180 秒，等不到就以非零退出码结束。面板只监听 127.0.0.1。

下一步看 [docs/FIRST-RUN.zh-CN.md](docs/FIRST-RUN.zh-CN.md)：拿一支片从导入走到 EDL，后面接着写设置、数据位置、备份、升级、停止和常见故障。

<a id="能做什么"></a>

## 能做什么

**进素材。** 右上角「导入素材」→「本地文件」→ 把文件拖进去或点选 →「开始导入」。收的后缀：mp4、mov、mkv、webm、avi、m4v。一批最多 50 个文件，单个最大 8 GiB。同一页下面还有「服务端目录扫描」：扫 `./incoming` 下面的目录（容器里默认 `/mnt/data/incoming`），不走浏览器上传。

**每个镜头一张关键帧、一张缩略图。** worker 先把文件复制进 `./data/raw/...`，用 ffprobe 读元数据；短于 0.5 秒、或者 95% 以上是黑场的片子会被拒；字节和库里已有素材完全相同的会跳过。然后切镜，每个镜头抽一张原分辨率关键帧和一张长边 160 的缩略图，再用 ffmpeg 实测每个镜头的运动量，分四档：强运镜 / 微动 / 静止 / 未验证。它没有逐帧索引：你浏览和预览的是每个镜头那张关键帧，加上这个镜头的时间码区间。

**一面能筛的镜头墙。** 左侧栏「分镜镜头」。视图有 按博主 / 全部镜头 / 按种类 / 按平台 / 我的素材 / 我的收藏。真有数据的筛选项是「运动」和「时长」；快捷预设「快切素材」等于运动强度=强运镜、时长 ≤ 1.0 秒、按运动量降序。你的上传在按博主视图里归到「未知来源」那一栏，工具没法知道是谁拍的。

**看画面。** 点任意一格画面开光箱：显示关键帧和这个镜头的时间码区间，点时间码那一条会复制完整区间；`←` / `→`（或 `J` / `L`）切上一镜下一镜，`F` 全屏，`S` 收藏，`Esc` 退出。「原图 1:1」在新标签里打开原分辨率关键帧；「复制引用」复制源文件路径加时间码。

**导出。** 点镜头卡片上的文件名，或者进「视频画册」→「全部」点一张卡片，都能到拉片工作台。「达芬奇时间线导出」卡片上有三个下载：EDL（CMX3600 切点）、CSV（镜头清单，含时间码、时长、运动强度、收藏标记）、SRT。这个版本不做转写，所以没有字幕，点 SRT 下载会报错而不是给你一个空文件。卡片底部还有一个 CSV 和一个主按钮「导出 EDL」。EDL 里每条 CUT 都指向同一支源片：拿进达芬奇得到的是这一支片按镜头切开的序列，不是多支素材拼出来的粗剪。

<a id="不做什么"></a>

## 不做什么

装之前先看这一段。

- **没有 AI。** 不带视觉打标、不带语音转写、不带 BGM 识曲、不带设计逆向，也没有向量检索。填不了的字段（景别、机位、情绪、主体、调色板、色相桶）一律是空的，所以这些筛选项筛不出东西。镜头墙上的搜索框只匹配视频标题，也就是你上传时的文件名。
- **EDL 只描述一支片。** 导出的 EDL 里每条 CUT 指向同一个源文件，源时间码是这支片内部的位置。拿进达芬奇，得到的是这一支片按镜头切开的序列。
- **只切硬切。** 用的是 ffmpeg 的帧差场景分（阈值 0.3）。叠化、淡入淡出、划像一般会漏。工作台里的检测器卡片会把其它档位标成不可用，因为这个镜像里没有它们的权重和运行时。
- **界面是中文的。** 按钮、标签、报错都是中文。英文读者看 [docs/FIRST-RUN.md](docs/FIRST-RUN.md)，里面给了中文按钮名的英文对照。
- **只在 Linux 上实测过。** `scripts/quickstart.sh` 是个 bash 脚本，按 macOS 自带的 bash 3.2 写，但**没有在 macOS 上跑过**；Windows 没覆盖。
- **不能贴链接拉 B 站 / YouTube。** 导入弹窗里那两个贴链接的页签要宿主机上的下载器，只有「本地文件」这一页能用。

<a id="你的数据在哪"></a>

## 你的数据在哪

都相对于解压出来的目录：

```text
./data/      入库的原片在 raw/，加上 keyframes/、thumbs/、fingerprints/   要备份
./pgdata/    PostgreSQL 数据目录                                        要备份
./var/       worker 心跳、任务日志 var/logs/import_job_<id>.log          可丢
./incoming/  上传落点；你自己丢进来给「扫描导入」的文件不会被删
```

删容器不删数据。`./data` 和 `./incoming` 要对容器用户可写；`quickstart.sh` 首次运行会把 `INSP_UID` / `INSP_GID` 设成你自己的 id，并替你检查一遍。环境变量和细节见 [docs/FIRST-RUN.zh-CN.md](docs/FIRST-RUN.zh-CN.md#设置)。

<a id="停止-升级-备份"></a>

## 停止、升级、备份

停：`bash scripts/quickstart.sh stop`。再起还是那条命令，不会重复入库。

升级：先停，备份 `./data` 和 `./pgdata`，把新版本 ZIP 解压到一个新目录，把旧的 `./data`、`./pgdata`、`./var`、`./incoming` 和 `.env.selfhost` 搬过去，再跑 `bash scripts/quickstart.sh`。数据库迁移在面板启动时跑，记在账本里，重复跑不会重复执行。迁移只往前走，要回退就把旧的 `./pgdata` 连旧代码一起恢复。

备份：停掉服务后直接拷 `./data` 和 `./pgdata` 最稳。想要逻辑备份：

```bash
docker compose --env-file .env.selfhost -f docker-compose.lite.yml exec -T db pg_dump -U upin upin > backup.sql
```

用户名和库名默认都是 `upin`，改过就换成你改的值。

<a id="更多文档"></a>

## 更多文档

按你想做的事找：拿一支片从导入走到 EDL → [docs/FIRST-RUN.zh-CN.md](docs/FIRST-RUN.zh-CN.md)，或看[英文版](docs/FIRST-RUN.md)。报问题、提场景需求、送改动 → [CONTRIBUTING.md](CONTRIBUTING.md)。报安全漏洞 → [SECURITY.md](SECURITY.md)。查第三方归属 → [LICENSE-NOTICE.md](LICENSE-NOTICE.md)。写 GitHub Pages 介绍页 → [docs/PAGES.md](docs/PAGES.md)。

| 文档 | 讲什么 |
|---|---|
| [docs/FIRST-RUN.zh-CN.md](docs/FIRST-RUN.zh-CN.md) | 首片教程：导入到 EDL，加上设置、备份、升级、排障 |
| [docs/FIRST-RUN.md](docs/FIRST-RUN.md) | 同一份教程的英文版 |
| [CONTRIBUTING.md](CONTRIBUTING.md) | 怎么报问题、提场景需求、送改动 |
| [SECURITY.md](SECURITY.md) | 怎么报安全问题，以及别往 issue 里贴什么 |
| [LICENSE-NOTICE.md](LICENSE-NOTICE.md) | 第三方声明，以及许可不覆盖什么 |
| [docs/PAGES.md](docs/PAGES.md) | 一页 GitHub Pages 介绍页的中英文文案 |

<a id="反馈与交流"></a>

## 反馈与交流

| 你手上是什么 | 去哪 |
|---|---|
| 装不上，或者装完行为奇怪 | [Issues](https://github.com/yuymf/UpinStudio/issues/new/choose) →「安装反馈 / Install feedback」表单 |
| 想让这个版本接住某个剪片流程 | [Issues](https://github.com/yuymf/UpinStudio/issues/new/choose) →「场景需求 / Use-case request」表单 |
| 有问题想聊，或者想展开讨论 | [Discussions](https://github.com/yuymf/UpinStudio/discussions)（若该 tab 未开放，就提 issue，写明不是安装反馈） |
| 安全问题 | 不要开公开 issue，看 [SECURITY.md](SECURITY.md) |
| 代码改动 | 直接开 PR，看 [CONTRIBUTING.md](CONTRIBUTING.md) |

发之前先脱敏：日志、截图、命令输出里的 `.env.selfhost` 数据库口令和其它密钥、你自己的家目录路径和主机名、内网或 tailnet 地址、真实片名和文件名，以及你没有权利发布的画面，一律删掉或换成 `<redacted>`。表单里有这一项，[CONTRIBUTING.md](CONTRIBUTING.md) 写得更细。还带着密钥或别人素材的会被退回。

几条边界也先说清：这个版本不带视觉打标、语音转写、BGM 识曲、设计逆向、向量检索，要加这些的请求不在这里提。讨论请围着本仓的代码和用法走。安全问题走 [SECURITY.md](SECURITY.md) 的私下报告入口，其余都放在公开的地方。项目很小，没有响应时间承诺。

<a id="许可"></a>

## 许可

代码 Apache-2.0，技法字典 CC BY 4.0，其余看声明文件：[LICENSE](LICENSE) · [LICENSE-DATA](LICENSE-DATA) · [LICENSE-NOTICE.md](LICENSE-NOTICE.md)。

<p align="center"><sub><b>简体中文</b> · <a href="README.md">English</a></sub></p>
