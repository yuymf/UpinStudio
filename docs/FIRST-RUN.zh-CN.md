# 首片教程：从导入到 EDL

这份文档带你拿**自己拍的、自己有权使用的一段视频**走完整条链路：启动 → 导入 → 切镜 → 按镜头找 → 预览 → 导出 EDL。每一步写的都是界面上真实存在的按钮名和路径，跟着点就行。

界面是中文的，下面所有按钮名都按原样写（用「」括起来）。

## 1. 你需要准备什么

- 一台 Linux 机器，装好 Docker Engine 或 Docker Desktop，带 Docker Compose 的 `docker compose` 子命令（Compose v2 或更新版本；老的 `docker-compose` v1 脚本不支持），另外要有一个 shell 和 `curl`。我们只在 Linux 上跑过；`scripts/quickstart.sh` 按 macOS 自带的 bash 3.2 写，但**没有在 macOS 上实测过**，Windows 不在覆盖范围内。
- 一次能访问 Docker Hub 的网络，用来在首次运行时拉基础镜像（`python:3.11-slim-bookworm`、`pgvector/pgvector:pg16-trixie`、`mwader/static-ffmpeg:7.1`）。导入 → 切镜 → 关键帧 → 预览 → 导出这条链路读的是本机的文件；这个版本不带模型下载、不上报遥测，也没有贴链接导入用的下载器。
- 一段自己的素材：mp4 / mov / mkv / webm / avi / m4v 之一，时长超过 0.5 秒，不是 95% 以上黑场，单个文件不超过 8 GiB。

这个版本是纯 CPU 的：不需要 GPU，不下载任何模型。

## 2. 解压，认识目录

从仓库页面点绿色 **Code** → **Download ZIP**，解压。比如解压到 `~/upinstudio`，进这个目录，后面所有命令都在这里跑。

解压出来的目录同时就是数据目录。跑起来之后会多出四个：

```text
./data/      入库原片的归档副本（raw/）、关键帧（keyframes/）、缩略图（thumbs/）、指纹（fingerprints/）
./pgdata/    PostgreSQL 数据目录
./var/       worker 心跳、任务日志（var/logs/import_job_<id>.log）
./incoming/  上传落点与扫描源
```

`./data` 和 `./incoming` 必须对容器里的用户可写。容器以 `INSP_UID:INSP_GID` 跑，`quickstart.sh` 首次运行会把它们设成你当前的 `id -u` / `id -g`，并检查这几个目录确实可写，不一致会直接告诉你该 chown 成什么。如果你后来改了 `INSP_UID`，数据目录的属主要跟着改，详见第 8 节。

## 3. 启动

```bash
bash scripts/quickstart.sh
```

它做这些事：检查 `docker`、`docker compose` 子命令和 `curl`；首次运行时照 `docker/selfhost.env.example` 建出 `.env.selfhost`（权限 0600），把 `INSP_UID` / `INSP_GID` 设成你当前的 `id -u` / `id -g`，生成两个随机密码写进去（`INSP_PG_PASSWORD` 32 位字母数字、`INSP_LOGIN_PASSWORD` 24 位字母数字）；建好 `./data`、`./pgdata`、`./var`、`./incoming` 并检查它们对容器 uid 可写；按 `.env.selfhost` 构建镜像并起 `db`、`panel`、`worker-preview`；轮询 `/health` 直到返回 `"status":"ok"`，然后打印访问地址。

首次构建要装依赖、拉镜像，比之后再起要久一些。就绪时输出长这样：

```text
UpinStudio 已就绪: http://127.0.0.1:3920
登录密码：请查看 <你的目录>/.env.selfhost 中的 INSP_LOGIN_PASSWORD
```

两个密码都不会打在终端上。打开 <http://127.0.0.1:3920> 会先看到登录页，口令就是 `.env.selfhost` 里 `INSP_LOGIN_PASSWORD` 那一行的值：

```bash
grep '^INSP_LOGIN_PASSWORD=' .env.selfhost
```

确认服务活着：

```bash
curl -s http://127.0.0.1:3920/health
```

返回的 JSON 里 `"status":"ok"` 就是正常（`/health` 不需要登录）。如果返回 `degraded`，看 `env_legacy` 字段，它点出了哪些旧环境变量名已经不生效。

脚本默认最多等 180 秒，可以用 `--timeout 300` 放宽；等不到会以非零退出码结束，并打印最后观测到的状态和排查命令。想换 env 文件位置用 `--env-file PATH`，默认就是仓库根的 `.env.selfhost`。

停止（不 down、不删数据，容器保留）：

```bash
bash scripts/quickstart.sh stop
```

再起还是同一条命令。重跑不会改你已经设好的密码、不会动已有数据，也不会覆盖你自己改过的配置。如果你把 `INSP_LOGIN_PASSWORD` 清空再跑，它会提示「登录鉴权未启用」——全站就不需要登录了，`/login` 返回 404。

**如果它报错说 `pgdata` 非空但 `INSP_PG_PASSWORD` 是空的**：它在保护你的库。postgres 只在数据目录为空时按密码初始化，已有数据的库不能靠改 env 换密码。把原来的密码写回 `.env.selfhost` 再跑一遍；如果那个值已经找不到了，就用自己的副本或备份把 `.env.selfhost` 恢复回来。这个文件和 `./pgdata` 是一对：库只能用创建它时的那个密码打开。

**如果它报某个目录属主和 `INSP_UID` 不一致**：按它给出的 `chown` 命令改属主，或者把 `INSP_UID` / `INSP_GID` 改成当前用户的 `id -u` / `id -g`，再跑一遍。

## 4. 导入第一支片

1. 打开 <http://127.0.0.1:3920>。首次访问会先到登录页，填 `.env.selfhost` 里 `INSP_LOGIN_PASSWORD` 的值（用 `grep '^INSP_LOGIN_PASSWORD=' .env.selfhost` 取）。登录后落地页是「视频画册」。
2. 右上角点「导入素材」。
3. 弹窗里有三个页签：「单个视频」「本地文件」「博主空间」。这里只用「本地文件」。
4. 把视频拖进虚线框，或者点「点选文件」挑一个。可以多选，一批最多 50 个。
5. 点「开始导入」。下面出现进度条和文件清单；失败的文件会在「失败明细」里给出原因。
6. 弹窗底部是「后台下载与拆镜队列」。刚提交的任务会出现在这里。

同一页下方还有「服务端目录扫描」：把片子直接拷进 `./incoming`（容器里是 `/mnt/data/incoming`），在输入框里填目录（默认就是 `/mnt/data/incoming`），勾「含子目录」，点「扫描导入」。这条路不经过浏览器上传，适合片子已经在 NAS 或挂载盘上的情况。扫描只认 `./incoming` 之内的路径，`./incoming/.uploads` 是系统投递区，扫描看不到它。

### 处理过程发生了什么

`worker-preview` 认领任务后对每个文件做三件事：

1. **入库**：复制到 `./data/raw/<日期-事件>/local_upload/<原文件名>`，用 ffprobe 读时长、分辨率、帧率，算内容哈希。字节完全相同的文件会被跳过（不重复入库）。时长小于 0.5 秒，或者黑场占比 ≥ 95%，会被拒收。
2. **切镜**：用 ffmpeg 的帧差场景分（`select='gt(scene,0.3)'`）找硬切点，把整支片切成若干镜头。这是「标准」档。
3. **出图与测运动**：每个镜头抽一张原分辨率关键帧、一张长边 160 的缩略图，并用 ffmpeg 实测画面运动量，落到 强运镜 / 微动 / 静止 / 未验证 四档。

处理时间看分辨率和片长，长的片子会明显更久。看进度有两个地方：导入弹窗里的队列，以及点开某条任务后展开的「任务日志」（对应磁盘上的 `./var/logs/import_job_<id>.log`）。

### 如果任务失败

队列里那条会显示失败，点开「任务日志」能看到原因。常见的：后缀不在白名单、超过 8 GiB、时长太短、整片黑场、`worker-preview` 没在跑（见第 9 节）。

## 5. 按镜头找

左侧栏点「分镜镜头」。

- **视图**在页头第二行：按博主 / 全部镜头 / 按种类 / 按平台 / 我的素材 / 我的收藏。看全部镜头直接点「全部镜头」。你的上传在「按博主」里归到「未知来源」那一栏（工具不知道谁拍的）。
- **筛选项**在左侧：真有数据的是「运动」和「时长」。其余维度（景别、机位、情绪、主体、色调）是 AI 打标或调色板分析填的，这里是空的，筛了没有结果。
- **快捷预设**在搜索框下面：「快切素材」= 强运镜 + 时长 ≤ 1.0 秒 + 按运动量降序，在这里能用。「Vlog 空镜」「混剪冲击帧」依赖方向/景别标签，筛不出东西。
- **搜索框**（占位符「搜索镜头描述、主体、情绪、分类...」）只命中视频标题，也就是你上传的文件名。旁边有「关键词 / 语义搜索」两个按钮，切到「语义搜索」不会报错，但结果头会写明是关键词模式（「关键词模式 · 语义检索未开启」，或者带词搜索时的「关键词模式 · 语义回退（…）」），因为这个版本没有向量模型。

## 6. 预览

点任意一格画面，打开达芬奇光箱。你看的是这个镜头的关键帧——一镜一张图，加上镜头的时间码区间；它没有逐帧索引，所以是逐镜翻，不是逐帧拖：

- 中间是关键帧大图，左上角是镜头时间码区间，点一下复制完整时间码。
- `←` / `→`（或 `J` / `L`）切上一镜下一镜，`Space` / `K` 显示「定格」提示（不播放视频），`F` 全屏，`S` 收藏，`Esc` 退出。
- 右上角「原图 1:1」在新标签打开原分辨率关键帧，可以 1:1 看细节。
- 卡片上「复制引用」复制的是「源文件绝对路径 + 时间码」，贴进笔记或者剪辑软件都方便。
- 光箱底部的文件名能直接跳到这支片的拉片工作台。

## 7. 导出 EDL 并拿进达芬奇

1. 在镜头卡片上点文件名，或者「视频画册」→「全部」点一张卡片，进入「拉片工作台」。
2. 往下找到卡片「达芬奇时间线导出」。
3. 点底部的「导出 EDL」（或者这一行里「EDL · CMX3600 切点」右边的「下载」）。浏览器会下载一个 `asset-<资产ID>.edl`。
4. 同一张卡片还有「CSV · 标记点」（镜头清单：序号、起止时间码、时长、景别、机位、运动强度、收藏标记）和「SRT · 字幕轨」。这个版本不做语音转写，没有字幕，点 SRT 会返回 404，这是预期的。

EDL 长这样（下面是结构示意，`<...>` 是你这支片的真实值）：

```text
TITLE: <视频标题>
FCM: NON-DROP FRAME

001  AX       V     C        00:00:00:00 00:00:03:12 00:00:00:00 00:00:03:12
* FROM CLIP NAME: <原片文件名>

002  AX       V     C        00:00:03:12 00:00:07:04 00:00:03:12 00:00:07:04
* FROM CLIP NAME: <原片文件名>
```

读法：每个镜头一条 CUT，`AX` 是卷号，`V` 是视频轨，`C` 是硬切；后面四个时间码依次是源入点、源出点、时间线入点、时间线出点（这里两者相同）。时间码是 `时:分:秒:帧`，非 drop-frame。`* FROM CLIP NAME` 写的是原片文件名，**EDL 里没有绝对路径**，所以进达芬奇之前，把原片放进媒体池或者准备好手动指向它。景别/机位在这个版本是空的，所以不会出现 `* COMMENT` 行。

**这支 EDL 的边界**：所有 CUT 指向同一支源片，源时间码是这支片内部的位置。拿进达芬奇得到的是「这一支片按镜头切开的序列」，适合核对切点、挑镜头、拿切点时间码做参考。它不是多支素材拼出来的粗剪；要拼多个镜头，靠的是 CSV 里那些时间码和你在达芬奇里的手。

<a id="设置"></a>

## 8. 设置

所有可调项都在解压目录的 `.env.selfhost` 里（`quickstart.sh` 首次运行会创建它；也可以照 `docker/selfhost.env.example` 的注释改）。改完重跑 `bash scripts/quickstart.sh` 生效。请把这个文件留一份副本：里面的数据库口令是打开已有 `./pgdata` 的唯一钥匙。

常用的几个：

| 变量 | 默认 | 作用 |
|---|---|---|
| `INSP_BIND_IP` | `127.0.0.1` | 监听地址。保持只绑回环：面板没有 TLS、只有一个共享口令、没有账号体系，改成网络地址就等于把一个未加密的服务暴露到那个网络上。要从别的机器访问，请在前面套一层带 TLS 的反向代理，而不是直接把端口放开。 |
| `INSP_PANEL_PORT` | `3920` | 宿主机端口。被占了就换一个 |
| `INSP_LOGIN_PASSWORD` | 首次运行随机生成（24 位） | 全站登录口令。留空 = 不启用鉴权（`/login` 返回 404）；`/health` 始终可访问 |
| `INSP_DATA_DIR` | `./data` | 原片归档、关键帧、缩略图放哪 |
| `INSP_INCOMING_DIR` | `./incoming` | 上传落点与扫描源 |
| `INSP_PGDATA` | `./pgdata` | 数据库数据目录 |
| `INSP_UID` / `INSP_GID` | 首次运行设成当前用户 | 容器以谁的 uid/gid 跑。改完要让数据目录属主跟它一致 |
| `INSP_SUBNET` | `10.89.183.0/24` | 这个栈用的 docker 网段。和本机已有网络冲突时换一段（见第 9 节） |
| `INSP_STACK_NAME` | `upinstudio-lite` | compose 项目名（保留旧名以兼容已有栈）。改了之后手工跑 compose 命令要带 `-p <新名字>` |
| `INSP_TZ` | `Asia/Shanghai` | 容器时区 |
| `INSP_SUPERVISOR` | `queue` | 队列由外部 worker 消费。要停处理腿必须和 worker 成对改（见第 9 节） |

`.env.selfhost` 里还有一批 Full 用的键（`TAGGER_*`、`INSP_MEDIAGO_*`、`INSP_LYRIC_*` 等）。这个版本的 compose 文件不把这些变量传进容器，填了也不生效。

## 9. 排障

**面板打不开，`docker compose ... ps` 里 panel 一直在重启。** 看日志：`docker compose --env-file .env.selfhost -f docker-compose.lite.yml logs --tail 80 panel`。如果日志说数据库认证失败，看下面那条「密码认证失败」。如果日志点名缺某个迁移，看「面板说缺迁移」。

**端口 3920 被占了。** 改 `.env.selfhost` 里的 `INSP_PANEL_PORT`，重跑 `bash scripts/quickstart.sh`，用新端口访问。

**`docker compose` 报地址池耗尽 / `Pool overlaps`。** 这台机器上 docker 的 bridge 网段被占满了。挑一段空闲的 /24：

```bash
USED=$(docker network inspect $(docker network ls -q) 2>/dev/null \
       | grep -oE '"Subnet": *"10\.[0-9]+\.[0-9]+\.0/24' | grep -oE '10\.[0-9]+\.[0-9]+\.0/24' | sort -u)
for i in $(seq 1 254); do C="10.89.$i.0/24"; echo "$USED" | grep -q "^$C$" || { echo "空闲可用：INSP_SUBNET=$C"; break; }; done
```

把结果写进 `.env.selfhost` 的 `INSP_SUBNET`，然后停掉旧的栈并删掉旧网络再起：

```bash
bash scripts/quickstart.sh stop
docker compose --env-file .env.selfhost -f docker-compose.lite.yml down
bash scripts/quickstart.sh
```

网段只在网络创建时生效，所以不删旧网络改了也没用。

**数据库密码认证失败（`password authentication failed`）。** postgres 官方镜像只在数据目录为空时按 `POSTGRES_PASSWORD` 初始化，所以 `.env.selfhost` 里的口令和 `./pgdata` 里那一份必须是同一对。按这个顺序恢复：

1. 把建库时的口令写回去。如果你改过 `INSP_PG_PASSWORD` 那一行，撤销这次改动（编辑器的撤销历史、你留的副本，或首次运行时记下的值），再起一次栈。
2. 如果你有 `./pgdata` 连同当时 `.env.selfhost` 的备份（见第 10 节），停栈、把两个一起恢复回来，再起。
3. 两样都没有时，没有别的办法能让这个库重新打开：口令是数据目录的一部分，也不存在原地重置。把目录留在原处（它是你唯一的副本），把 `INSP_PGDATA` 指到一个新的空目录，用当前口令建一个全新的库。`./data` 里的原片和关键帧还在，但旧库里记录的镜头、标签和收藏不会出现在新库里。

不要为了「重来一遍」去删 `./pgdata`：那会丢掉素材库唯一的副本，而把它挪到一边留着并不花什么成本。

**上传报 500，或者弹窗提示落点不可写。** 容器用户对 `./incoming` 没有写权限。看 `id -u`、`id -g`，把 `.env.selfhost` 的 `INSP_UID` / `INSP_GID` 改成你的，重跑 `bash scripts/quickstart.sh`；或者 `chown -R "$(id -u):$(id -g)" ./incoming ./data`。

**上传完了一直没有镜头，队列里那条一直排队。** 处理腿没在跑。检查 `docker compose --env-file .env.selfhost -f docker-compose.lite.yml ps` 里 `worker-preview` 是不是 healthy，以及 `./var/preview_heartbeat.json` 是不是新鲜。如果你之前把 `INSP_SUPERVISOR` 改成了 `none` 停掉了 worker，面板仍然以为有人在消费队列——这两处必须成对改：要纯浏览就把 `INSP_SUPERVISOR=none` 和 `docker compose --env-file .env.selfhost -f docker-compose.lite.yml up -d --no-start worker-preview` 一起做；要恢复处理就把 `INSP_SUPERVISOR=queue` 改回来，再正常起栈。

**某条素材被拒。** 日志里的原因就是判据：`duration_too_short`（短于 0.5 秒）、`all_black`（黑场 ≥ 95%）、后缀不在白名单、超过 8 GiB、一批超过 50 个。被拒的素材不归档，也不生成镜头。

**面板说缺迁移、拒绝启动。** 面板启动时会按 `schema_migrations` 账本补跑 `schema/*.sql`。遇到一个没有账本的旧库，默认 `INSP_SCHEMA_ADOPT=1` 会在指纹齐套时只记账、不重放；指纹不齐就拒绝启动并点名缺哪些文件。确认要在这个库上按序重放幂等迁移，就在 `.env.selfhost` 里设 `INSP_SCHEMA_RESUME=1` 再起。

**构建失败，拉不到镜像。** 首次构建要访问 Docker Hub。本机需要代理的话，给 Docker daemon 配代理（不是给 shell 配）之后再跑 `bash scripts/quickstart.sh`。

**语义搜索点了没结果。** 正常。这个版本没有向量模型，页头会写「关键词模式 · 语义检索未开启」，结果按字面命中标题。

**忘了登录口令。** 它在 `.env.selfhost` 里：`grep '^INSP_LOGIN_PASSWORD=' .env.selfhost`。想换一个就直接改那一行再重跑 `bash scripts/quickstart.sh`；换掉之后旧的登录会话全部失效。

**不想先拿自己的片子试。** 仓库里有一个隔离自检脚本 `bash scripts/first-run-smoke.sh`：它会另起一套带独立端口、独立网段的临时栈，用镜像里的 ffmpeg 现生成一段合成素材，跑「登录 → 上传 → 切镜 → 关键帧 → 下载 EDL」并校验 EDL 里有有效事件，跑完自己收拾。它不碰你正在用的栈和数据。手上已经有一份 EDL 时，`bash scripts/first-run-smoke.sh --check-edl 文件路径` 可以离线校验它的格式。

## 10. 数据、备份、恢复、升级

- **数据在哪**：见第 2 节。原片归档在 `./data/raw/`，关键帧在 `./data/keyframes/`，缩略图在 `./data/thumbs/`，数据库在 `./pgdata/`，任务日志在 `./var/logs/`。
- **占多少**：每支片在 `./data/raw/` 有一份归档副本；关键帧按原分辨率存；如果你是用「扫描导入」从 `./incoming` 进来的，原件还留在 `./incoming`，等于同一支片占两份。库只指向 `./data/raw/` 那一份，所以确认自己另有副本之后，`./incoming` 里要不要清理由你决定——那个目录是你自己的，工具不会替你恢复里面的东西。
- **备份**：停掉服务后整目录拷 `./data`、`./pgdata` 和 `.env.selfhost` 最稳，恢复就是拷回去再起。`.env.selfhost` 里的口令和那个 `./pgdata` 是一对，要一起备份。要 SQL 级备份：

```bash
docker compose --env-file .env.selfhost -f docker-compose.lite.yml exec -T db pg_dump -U upin upin > backup.sql
```

（用户名和库名默认都是 `upin`，改过就换成你改的值。）恢复 SQL 备份要灌进一个空库，`pgdata` 不要混着用。
- **升级**：先停，备份 `./data` 与 `./pgdata`，把新版本 ZIP 解压到新目录，把旧的 `./data`、`./pgdata`、`./var`、`./incoming` 和 `.env.selfhost` 搬过去，跑 `bash scripts/quickstart.sh`。面板启动时会补跑新增的迁移。迁移只往前走，回退等于恢复旧备份加旧代码。
- **删素材**：镜头卡片右下角的垃圾桶是删镜头，视频画册卡片上的删除按钮是删资产，都会弹二次确认。默认只删库里的记录和派生图，不动你的原片；弹窗里如果还有物理删除源文件的可选项，不要勾，勾了工具没法替你找回原片。

## 11. 已知限制（这个版本的边界）

- 没有 AI：不自动打标、不转写、不识曲、不做设计逆向、没有向量检索。界面上相关的筛选项是空的。
- 只切硬切（帧差，阈值 0.3），叠化/淡入淡出容易漏。
- 每个镜头一张关键帧、一张缩略图；没有逐帧索引，预览是逐镜翻，不是逐帧拖。
- EDL 描述的是单支源片内部的切点，不是多素材粗剪。
- 「我的素材」这一栏（本人原片专柜）是空的：网页导入表单不会给素材打上「本人原片」标记。
- 工作台里「字幕与转写」「BGM 听歌识曲」「语义打标 (VLM)」三个阶段没有对应进程，会一直显示待处理；顶栏「流水线提醒」里会写明「此版本不含 AI 打标：导入的素材不会自动生成语义标注，其余功能照常」。
- 侧栏的「声音与BGM」「视觉与设计」「广告裁决」三页依赖 Full 的处理结果，这里没有数据来源，多半是空的。
- 界面只有中文。
- 启动脚本面向 Linux / macOS 编写，只在 Linux 上实测过；Windows 未覆盖。
- 这是首个公开版本。AI 那一半不在这个仓库里，也不在这次承诺范围内。

## 12. 反馈之前先脱敏

提 issue 前请把日志、截图、命令输出里的这些东西删掉：数据库密码和其它密钥、你自己的家目录路径和主机名、真实片名/文件名（除非它就是问题本身）、内网或 tailnet 地址。表单里有一栏专门提醒这件事，确认脱敏再提交。

反馈入口：仓库的 Issues 页面有两个表单（安装反馈、场景需求），安全问题看 [SECURITY.md](../SECURITY.md)，改动流程看 [CONTRIBUTING.md](../CONTRIBUTING.md)。
