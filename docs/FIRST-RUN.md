# First run: from one clip to an EDL

This walks one video you shot yourself (or otherwise have the rights to use) through the whole path: start the stack, import, split, find a shot, preview it, export an EDL. Every step names the button you actually see on screen. The interface is Chinese, so each label appears as it is in the UI with an English gloss.

## 1. What you need

- Linux with Docker Engine or Docker Desktop and the `docker compose` subcommand of Docker Compose (Compose v2 or newer; the old `docker-compose` v1 script is not supported). We have only run this on Linux. `scripts/quickstart.sh` is written to stay compatible with the bash 3.2 that macOS ships, but it has not been run on macOS, so treat that as untested. Windows is not covered. You also need `curl` and a shell.
- Network access to Docker Hub for the first run, which pulls `python:3.11-slim-bookworm`, `pgvector/pgvector:pg16-trixie` and `mwader/static-ffmpeg:7.1` to build the image. The import → split → keyframe → preview → export path reads files on your disk; this build ships no model download, no telemetry client and no URL-import downloader.
- One clip of your own: mp4, mov, mkv, webm, avi or m4v, longer than 0.5 seconds, not 95% or more black, under 8 GiB.

It is CPU only. No GPU, no model download.

## 2. Unzip and look around

On the repository page press the green **Code** button, choose **Download ZIP**, and unzip. Say you unzip to `~/upinstudio`. Every command below runs from inside that folder.

That folder is also the data folder. After the first run it grows four directories:

```text
./data/      archived copies of accepted clips (raw/), keyframes/, thumbs/, fingerprints/
./pgdata/    PostgreSQL data directory
./var/       worker heartbeat and job logs (var/logs/import_job_<id>.log)
./incoming/  upload landing zone and scan source
```

`./data` and `./incoming` must be writable by the user inside the container. The container runs as `INSP_UID:INSP_GID`; on first run `quickstart.sh` sets both to your current `id -u` / `id -g` and checks that these directories really are writable, telling you what to chown if they are not. If you change `INSP_UID` later, the directory owners have to follow; see section 8.

## 3. Start

```bash
bash scripts/quickstart.sh
```

It checks `docker`, the `docker compose` subcommand and `curl`. On first run it copies `docker/selfhost.env.example` to `.env.selfhost` (mode 0600), sets `INSP_UID` / `INSP_GID` to your current `id -u` / `id -g`, and generates two random passwords into that file: `INSP_PG_PASSWORD` (32 alphanumeric characters) and `INSP_LOGIN_PASSWORD` (24). It creates `./data`, `./pgdata`, `./var` and `./incoming`, checks they are writable by the container uid, builds the image, starts `db`, `panel` and `worker-preview`, then polls `/health` until it reports `"status":"ok"` and prints the URL.

The first build installs dependencies and pulls images, so it takes longer than later starts. When the panel answers, the output looks like this:

```text
UpinStudio 已就绪: http://127.0.0.1:3920
登录密码：请查看 <your folder>/.env.selfhost 中的 INSP_LOGIN_PASSWORD
```

Neither password is ever echoed to the terminal. Opening <http://127.0.0.1:3920> lands on the login page; the password is the value on the `INSP_LOGIN_PASSWORD` line of `.env.selfhost`:

```bash
grep '^INSP_LOGIN_PASSWORD=' .env.selfhost
```

Check that the panel is up:

```bash
curl -s http://127.0.0.1:3920/health
```

`"status":"ok"` in the JSON means fine (`/health` needs no login). If it says `degraded`, read the `env_legacy` field: it names the old environment variable names that no longer take effect.

The script waits up to 180 seconds by default; `--timeout 300` gives it more. If `/health` never turns ok it exits non-zero and prints the last state it saw plus the commands to look at. `--env-file PATH` points it at a different env file; the default is `.env.selfhost` in the repository root.

Stop, keeping containers and data:

```bash
bash scripts/quickstart.sh stop
```

Starting again is the same command as the first time. Re-running keeps the passwords you already have, leaves existing data alone and does not overwrite settings you changed. If you blank out `INSP_LOGIN_PASSWORD` and run it again, it says 「登录鉴权未启用」 and the site stops asking for a login (`/login` answers 404).

**If it errors because `pgdata` is not empty while `INSP_PG_PASSWORD` is empty:** it is protecting your database. Postgres initialises from the password only when the data directory is empty, so you cannot swap the password on an existing database through env. Put the original password back into `.env.selfhost` and run it again; if you no longer have that value, restore `.env.selfhost` from your own copy or from a backup. That file and `./pgdata` are a pair: the database only opens with the password it was created with.

**If it errors that a directory's owner does not match `INSP_UID`:** run the `chown` command it prints, or set `INSP_UID` / `INSP_GID` to your own `id -u` / `id -g` and run it again.

## 4. Import your first clip

1. Open <http://127.0.0.1:3920>. The first visit lands on the login page; the password is the value on the `INSP_LOGIN_PASSWORD` line of `.env.selfhost` (`grep '^INSP_LOGIN_PASSWORD=' .env.selfhost`). After logging in, the landing page is 「视频画册」 (Video albums).
2. Top right, press 「导入素材」 (Import).
3. The dialog has three tabs: 「单个视频」 (single video), 「本地文件」 (local files), 「博主空间」 (creator space). Here you only use 「本地文件」.
4. Drop your file into the dashed box, or press 「点选文件」 (pick files) to choose one. Multi-select works, up to 50 files per batch.
5. Press 「开始导入」 (Start import). A progress bar and a file list appear; rejected files show a reason under 「失败明细」 (failure details).
6. At the bottom of the dialog is 「后台下载与拆镜队列」 (background queue). Your job shows up there.

Lower on the same tab is 「服务端目录扫描」 (server directory scan): copy clips into `./incoming` (inside the container that is `/mnt/data/incoming`), type the directory in the box (defaults to `/mnt/data/incoming`), keep 「含子目录」 (include subdirectories) checked, and press 「扫描导入」 (scan and import). This path skips the browser upload, which is what you want when the clips already sit on a NAS or a mounted disk. Scans only accept paths inside `./incoming`; `./incoming/.uploads` is the upload landing area and is invisible to scans.

### What happens to the file

For each file, `worker-preview` does three things:

1. **Ingest.** Copy to `./data/raw/<date-event>/local_upload/<original name>`, read duration, resolution and frame rate with ffprobe, hash the bytes. A file whose bytes are already in the library is skipped. A clip shorter than 0.5s, or at least 95% black, is rejected.
2. **Split.** ffmpeg's frame-difference scene score (`select='gt(scene,0.3)'`) finds hard cuts and cuts the clip into shots. That is the 「标准」 (standard) detector.
3. **Frames and motion.** One native-resolution keyframe and one 160px thumbnail per shot, plus a measured motion level per shot, landing in 强运镜 / 微动 / 静止 / 未验证 (strong / subtle / still / unverified).

How long it takes depends on resolution and length; long clips take noticeably longer. Progress shows in two places: the queue inside the import dialog, and the 「任务日志」 (job log) you get by opening a job. On disk the same log is `./var/logs/import_job_<id>.log`.

### If a job fails

The row shows the failure and the job log gives the reason. The usual ones: suffix not accepted, over 8 GiB, too short, all black, or `worker-preview` is not running (section 9).

## 5. Find a shot

Press 「分镜镜头」 (Shots) in the left sidebar.

- **Views** sit on the second row of the page header: 按博主 / 全部镜头 / 按种类 / 按平台 / 我的素材 / 我的收藏. For everything, pick 「全部镜头」. Your uploads sit under 「未知来源」 (unknown source) in the author view, since the tool cannot know who shot them.
- **Filters** are on the left. The two that carry data here are 「运动」 (motion band) and 「时长」 (duration). The rest (shot size, camera, mood, subject, colour) come from AI tagging or palette analysis, so they are empty and filter everything out.
- **Presets** sit under the search box. 「快切素材」 (fast cuts) sets motion to strong, duration to 1.0s or less and sorts by motion, which works here. 「Vlog 空镜」 and 「混剪冲击帧」 depend on direction or shot-size tags and return nothing.
- **Search box** (placeholder 「搜索镜头描述、主体、情绪、分类...」) matches the video title only, meaning the file name you uploaded. Next to it are two buttons, 「关键词」 (keyword) and 「语义搜索」 (semantic). Switching to semantic does not error; the result header states it ran in keyword mode (「关键词模式 · 语义检索未开启」, or 「关键词模式 · 语义回退（…）」 when there is a query), because there is no vector model in this build.

## 6. Preview

Click any frame to open the Resolve-style lightbox. What you look at is the keyframe of that shot — one image per shot, plus the shot's timecode range. There is no per-frame index, so you step shot by shot rather than scrubbing through frames:

- The keyframe fills the middle, the shot's timecode range is top left, and clicking it copies the full range.
- `←` / `→` (or `J` / `L`) step shots, `Space` / `K` shows a freeze indicator (there is no video playback), `F` toggles fullscreen, `S` stars the shot, `Esc` closes.
- 「原图 1:1」 top right opens the keyframe at native resolution in a new tab, so you can judge detail at 1:1.
- 「复制引用」 on the card copies source path plus timecode, handy for notes or for pasting into your NLE.
- The file name at the bottom of the lightbox jumps to that clip's workbench.

## 7. Export the EDL and bring it into Resolve

1. Click the file name on a shot card, or open 「视频画册」 → 「全部」 and click a card, to reach the workbench (「拉片工作台」).
2. Scroll to the card 「达芬奇时间线导出」 (DaVinci timeline export).
3. Press 「导出 EDL」 at the bottom (or 「下载」 next to 「EDL · CMX3600 切点」). The browser downloads `asset-<id>.edl`.
4. The same card also has 「CSV · 标记点」 (shot list: index, in/out timecode, duration, shot size, camera, motion, favorite) and 「SRT · 字幕轨」. This build never transcribes audio, so there is no subtitle and the SRT link answers 404. That is expected.

The EDL looks like this (structure only; `<...>` stands for your clip's real values):

```text
TITLE: <video title>
FCM: NON-DROP FRAME

001  AX       V     C        00:00:00:00 00:00:03:12 00:00:00:00 00:00:03:12
* FROM CLIP NAME: <original file name>

002  AX       V     C        00:00:03:12 00:00:07:04 00:00:03:12 00:00:07:04
* FROM CLIP NAME: <original file name>
```

How to read it: one CUT per shot, `AX` is the reel, `V` the video track, `C` a hard cut. The four timecodes after that are source in, source out, record in, record out (identical here). Timecode is `HH:MM:SS:FF`, non-drop-frame. `* FROM CLIP NAME` carries the original file name, and **the EDL contains no absolute path**, so put the clip in Resolve's media pool or be ready to point at it yourself. Shot size and camera are empty in this build, so no `* COMMENT` lines appear.

**What this EDL is not.** Every CUT references the same source clip, with source timecodes that are positions inside that clip. In Resolve you get that one clip cut at its shot boundaries, which is useful for checking cuts, picking shots and copying cut timecodes. It is not a multi-clip rough cut. Building one is your job, with the CSV timecodes and Resolve.

<a id="settings"></a>

## 8. Settings

Everything tunable lives in `.env.selfhost` in the unzipped folder. `quickstart.sh` creates it on first run; `docker/selfhost.env.example` documents the full set. Re-run `bash scripts/quickstart.sh` after an edit. Keep a copy of the file: the database password in it is the only key to an existing `./pgdata`.

The ones people change:

| Variable | Default | What it does |
|---|---|---|
| `INSP_BIND_IP` | `127.0.0.1` | Listen address. Keep it on loopback: the panel has no TLS, one shared password and no user accounts, so putting it on a network address exposes an unencrypted service to that network. If you need to reach it from another machine, terminate TLS in a reverse proxy in front of it instead of opening the port. |
| `INSP_PANEL_PORT` | `3920` | Host port. Change it if 3920 is taken |
| `INSP_LOGIN_PASSWORD` | random, 24 chars, generated on first run | The site login password. Empty means no login at all (`/login` answers 404). `/health` stays reachable either way |
| `INSP_DATA_DIR` | `./data` | Where archived clips, keyframes and thumbnails go |
| `INSP_INCOMING_DIR` | `./incoming` | Upload landing zone and scan source |
| `INSP_PGDATA` | `./pgdata` | Database directory |
| `INSP_UID` / `INSP_GID` | your own ids, set on first run | uid/gid the containers run as. If you change them, the data directories must belong to the same ids |
| `INSP_SUBNET` | `10.89.183.0/24` | Docker subnet for this stack. Change it when it collides with something on your machine (section 9) |
| `INSP_STACK_NAME` | `upinstudio-lite` | Compose project name. If you change it, hand-written compose commands need `-p <new name>` |
| `INSP_TZ` | `Asia/Shanghai` | Container timezone |
| `INSP_SUPERVISOR` | `queue` | An external worker consumes the queue. Stopping the worker means changing this too (section 9) |

`.env.selfhost` also carries keys used by the AI half of the project (`TAGGER_*`, `INSP_MEDIAGO_*`, `INSP_LYRIC_*` and friends). The compose file here does not pass them into the containers, so setting them does nothing.

## 9. Troubleshooting

**The panel will not load, and `docker compose ... ps` shows panel restarting.** Read the log: `docker compose --env-file .env.selfhost -f docker-compose.lite.yml logs --tail 80 panel`. If it says database authentication failed, see the password entry below. If it names missing migrations, see the migration entry.

**Port 3920 is taken.** Change `INSP_PANEL_PORT` in `.env.selfhost`, re-run `bash scripts/quickstart.sh`, and use the new port.

**`docker compose` fails with an address pool error or `Pool overlaps`.** Docker's bridge subnets are exhausted on this machine. Find a free /24:

```bash
USED=$(docker network inspect $(docker network ls -q) 2>/dev/null \
       | grep -oE '"Subnet": *"10\.[0-9]+\.[0-9]+\.0/24' | grep -oE '10\.[0-9]+\.[0-9]+\.0/24' | sort -u)
for i in $(seq 1 254); do C="10.89.$i.0/24"; echo "$USED" | grep -q "^$C$" || { echo "free: INSP_SUBNET=$C"; break; }; done
```

Write the result into `INSP_SUBNET`, stop the stack, remove the old network, then start again:

```bash
bash scripts/quickstart.sh stop
docker compose --env-file .env.selfhost -f docker-compose.lite.yml down
bash scripts/quickstart.sh
```

A subnet only takes effect when the network is created, so changing it without removing the old network does nothing.

**`password authentication failed`.** The official postgres image initialises from `POSTGRES_PASSWORD` only when its data directory is empty, so the password in `.env.selfhost` and the one baked into `./pgdata` have to stay the same pair. Recover in this order:

1. Put back the password the database was created with. If you edited the `INSP_PG_PASSWORD` line, undo that edit (your editor's undo history, a copy of the file, or the value you kept when you first ran the script) and start the stack again.
2. If you have a backup of `./pgdata` taken together with its `.env.selfhost` (section 10), stop the stack, restore both from that backup, and start again.
3. If neither exists, nothing can make that database open again: the password is part of the data directory, and there is no in-place reset. Leave the directory where it is (it is your only copy) and point `INSP_PGDATA` at a new, empty directory so a fresh database is created from the current password. Clips and keyframes under `./data` stay where they are, but the shots, tags and favourites recorded in the old database will not show up in the new one.

Do not delete `./pgdata` to start clean: that throws away the only copy of your library, and moving it aside costs nothing.

**Upload returns 500, or the dialog says the landing zone is not writable.** The container user cannot write to `./incoming`. Check `id -u` and `id -g`, set `INSP_UID` / `INSP_GID` to those values and re-run `bash scripts/quickstart.sh`, or `chown -R "$(id -u):$(id -g)" ./incoming ./data`.

**A clip imported but no shots ever appear, and the queue row stays pending.** Nothing is consuming the queue. Check that `worker-preview` is healthy in `docker compose --env-file .env.selfhost -f docker-compose.lite.yml ps` and that `./var/preview_heartbeat.json` is fresh. If you previously set `INSP_SUPERVISOR=none` to stop the worker, the panel still believes someone consumes the queue, so those two have to change together: for browsing only, set `INSP_SUPERVISOR=none` and run `docker compose --env-file .env.selfhost -f docker-compose.lite.yml up -d --no-start worker-preview`; to get processing back, set `INSP_SUPERVISOR=queue` again and start the stack normally.

**A clip was rejected.** The log gives the rule: `duration_too_short` (under 0.5s), `all_black` (95% or more black), suffix not accepted, over 8 GiB, or more than 50 files in one batch. Rejected clips are neither archived nor split.

**The panel refuses to start and names missing migrations.** On start the panel applies `schema/*.sql` according to the `schema_migrations` ledger. For an old database with no ledger, `INSP_SCHEMA_ADOPT=1` (the default) records the migrations without replaying them when the fingerprints all match; when they do not match it refuses to start and names the missing files. If you are sure this database should replay the idempotent migrations in order, set `INSP_SCHEMA_RESUME=1` in `.env.selfhost` and start again.

**The image build fails pulling base images.** The first build needs Docker Hub. If your machine needs a proxy, configure it on the Docker daemon (not just in your shell) and re-run `bash scripts/quickstart.sh`.

**Semantic search returns nothing.** Expected. There is no vector model in this build, and the header says 「关键词模式 · 语义检索未开启」; results come from literal title matches.

**You forgot the login password.** It is in `.env.selfhost`: `grep '^INSP_LOGIN_PASSWORD=' .env.selfhost`. To change it, edit that line and re-run `bash scripts/quickstart.sh`; existing sessions stop working.

**You would rather not test with your own footage first.** `bash scripts/first-run-smoke.sh` brings up a throwaway stack on its own port and subnet, generates a synthetic clip with the ffmpeg inside the image, runs login → upload → split → keyframe → EDL download, checks the EDL contains real events, and cleans up after itself. It does not touch your running stack or its data. If you already have an EDL, `bash scripts/first-run-smoke.sh --check-edl <file>` validates its format offline.

## 10. Data, backup, restore, upgrade

- **Where it is.** See section 2. Archived clips in `./data/raw/`, keyframes in `./data/keyframes/`, thumbnails in `./data/thumbs/`, the database in `./pgdata/`, job logs in `./var/logs/`.
- **How much space.** Every clip has an archived copy in `./data/raw/`; keyframes are stored at native resolution; and if you brought the clip in through 「扫描导入」 from `./incoming`, the original is still in `./incoming`, so the same clip occupies space twice. The library only reads the copy under `./data/raw/`, so once you are sure of your own copies you can clear files from `./incoming` yourself — that directory belongs to you, not to the tool, and nothing in it is restored for you.
- **Backup.** With the stack stopped, copying `./data`, `./pgdata` and `.env.selfhost` is the reliable way, and restoring is copying them back and starting again. The password in `.env.selfhost` belongs to that `./pgdata`; keep the pair together. For a logical dump:

```bash
docker compose --env-file .env.selfhost -f docker-compose.lite.yml exec -T db pg_dump -U upin upin > backup.sql
```

(User and database are both `upin` unless you changed them.) Restore a SQL dump into an empty database; do not mix it with an existing `pgdata`.
- **Upgrade.** Stop, back up `./data` and `./pgdata`, unzip the new release into a fresh folder, move `./data`, `./pgdata`, `./var`, `./incoming` and `.env.selfhost` across, and run `bash scripts/quickstart.sh`. The panel applies any new migrations on start. Migrations only move forward; rolling back means restoring the old backup with the old code.
- **Delete material.** The trash icon on a shot card deletes that shot; the delete button on an album card deletes the asset. Both ask for confirmation. The confirmation dialog has an optional checkbox, 「同时物理删除磁盘上的本地源视频文件（高危）」 (also delete the local source file from disk, dangerous). Leave it unchecked and only the database record and derived images go; ticking it removes your original clip, which nothing in the tool can restore.

## 11. Known limits in this build

- No AI: no tagging, no transcription, no BGM recognition, no design reverse-engineering, no vector search. The filters that depend on them stay empty.
- Hard cuts only (frame difference, threshold 0.3); dissolves and fades are usually missed.
- One keyframe and one thumbnail per shot. There is no per-frame index, so preview steps shot by shot rather than scrubbing frame by frame.
- The EDL describes cut points inside one source clip, not a multi-clip rough cut.
- 「我的素材」 (my material) is empty: the web import form does not mark uploads as owned footage.
- The workbench stages 「字幕与转写」, 「BGM 听歌识曲」 and 「语义打标 (VLM)」 have no process behind them here and stay pending forever. The top bar's 「流水线提醒」 says as much: 「此版本不含 AI 打标：导入的素材不会自动生成语义标注，其余功能照常」.
- The sidebar pages 「声音与BGM」, 「视觉与设计」 and 「广告裁决」 depend on results only the AI half produces, so they are mostly empty here.
- The interface is Chinese only.
- The launcher is written for Linux and macOS; only Linux has been tested, and Windows is not covered.
- This is the first public release. The AI half is not in this repository and is not promised here.

## 12. Scrub before you post

Before you file an issue, remove this from logs, screenshots and command output: the database password and any other secret, your home directory paths and hostname, real clip titles and file names (unless the name is the problem), and any internal or tailnet address. The issue forms have a field for exactly this; confirm you have scrubbed before submitting.

Where to send feedback: the two issue forms on the repository's Issues page (install feedback, use-case request). Security reports go through [SECURITY.md](../SECURITY.md), change proposals through [CONTRIBUTING.md](../CONTRIBUTING.md).
