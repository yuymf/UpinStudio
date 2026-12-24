<p align="center">
  <img src="docs/assets/brand/upinstudio-logo.png" alt="UpinStudio" width="380">
</p>

# UpinStudio

**Your own footage goes in, comes out split into shots, one keyframe per shot, with the cut points exported to DaVinci Resolve as an EDL.**

UpinStudio is a local video asset tool for people who edit in Resolve. You hand it video files from your disk: it splits each file at its shot boundaries on CPU, saves one keyframe and one thumbnail per shot, measures how much the picture moves inside each shot, and lays the shots out on a wall you can filter and step through. When you find what you want, you open the workbench and download a CMX3600 EDL (an edit decision list: one CUT per shot, with source timecodes) to bring into Resolve.

It runs as three Docker containers on your machine: PostgreSQL with pgvector, the web panel, and one CPU worker. No GPU, no model download, no account, no telemetry.

<p align="center"><b>English</b> · <a href="README.zh-CN.md">简体中文</a></p>

<p align="center">
  <a href="#interface">Interface</a> ·
  <a href="#quick-start">Quick start</a> ·
  <a href="#what-you-get">What you get</a> ·
  <a href="#what-it-does-not-do">Limits</a> ·
  <a href="#where-your-data-lives">Data</a> ·
  <a href="#stop-upgrade-back-up">Stop, upgrade, back up</a> ·
  <a href="#documentation">Docs</a> ·
  <a href="#feedback-and-community">Feedback</a> ·
  <a href="#license">License</a>
</p>

<p align="center"><sub>
  <a href="https://github.com/yuymf/UpinStudio/releases">Releases</a> ·
  <a href="https://github.com/yuymf/UpinStudio/issues/new/choose">Issues</a> ·
  <a href="https://github.com/yuymf/UpinStudio/discussions">Discussions</a>
</sub></p>

<a id="interface"></a>

## Interface

<p align="center">
  <img src="docs/assets/brand/upinstudio-logo.png" alt="UpinStudio" width="380">
</p>

The screenshot slot here is deliberately empty. Real screenshots of a running instance are not part of the release package; if this slot is ever filled, it has to be a self-drawn composite illustration labelled 「界面示意·合成画面」 (interface illustration · composite), with no real footage in it. Until then the logo holds the place. For what the shot wall looks like, read [What you get](#what-you-get).

<a id="quick-start"></a>

## Quick start

Once the folder is in place (step 1 below), the whole thing is three commands, run from inside it:

```bash
bash scripts/quickstart.sh            # start: build the image, write .env.selfhost
curl -s http://127.0.0.1:3920/health # check the panel answers
bash scripts/quickstart.sh stop       # stop, keeping containers and data
```

You need Docker Engine or Docker Desktop with the `docker compose` subcommand (`docker compose version` prints a version number; the one we tested is v5.5.1), `curl`, and a shell. The first run builds an image, so it pulls base images from Docker Hub.

1. On this repository's GitHub page, open the green **Code** button, choose **Download ZIP**, and unzip it somewhere you can keep data. That unzipped folder is where your data goes.
2. In a terminal, from inside that folder:

```bash
bash scripts/quickstart.sh
```

3. When the panel answers, it prints the URL. The default is <http://127.0.0.1:3920>.
4. Open that URL and log in. On first run the script generated a login password and a database password, wrote both into `.env.selfhost` (mode 0600), and printed only where to find the login one: the `INSP_LOGIN_PASSWORD` line in that file. Neither password is ever echoed to the terminal.
5. To stop everything:

```bash
bash scripts/quickstart.sh stop
```

Running the script again keeps the passwords you already have, leaves existing data alone and does not overwrite settings you changed. It waits up to 180 seconds for `/health` to report ok and exits non-zero if it never does. The panel listens on 127.0.0.1 only.

Next: [docs/FIRST-RUN.md](docs/FIRST-RUN.md) takes one clip from import to EDL, then covers settings, data locations, backup, upgrade, stop and the failures people actually hit.

<a id="what-you-get"></a>

## What you get

**Import local files.** Top right 「导入素材」 (Import) → tab 「本地文件」 (Local files) → drag files in or click to pick → 「开始导入」 (Start import). Accepted suffixes: mp4, mov, mkv, webm, avi, m4v. One batch takes up to 50 files of up to 8 GiB each. The same tab has 「服务端目录扫描」 (server directory scan): it reads a directory under `./incoming`, default `/mnt/data/incoming` inside the container, without going through the browser.

**One keyframe and one thumbnail per shot.** The worker copies the file into `./data/raw/...`, reads metadata with ffprobe, and rejects a clip shorter than 0.5s or at least 95% black. A file whose bytes are already in the library is skipped. Then it splits the clip into shots, writes a full-resolution keyframe and a 160px thumbnail for each shot, and measures motion per shot with ffmpeg into one of four bands: 强运镜 / 微动 / 静止 / 未验证 (strong / subtle / still / unverified). There is no per-frame index: what you browse and preview is the keyframe of each shot, with that shot's timecode range.

**A shot wall you can filter.** Left sidebar 「分镜镜头」 (Shots). Views: 按博主 / 全部镜头 / 按种类 / 按平台 / 我的素材 / 我的收藏. The filters that actually have data are 「运动」 (motion band) and 「时长」 (duration range). The preset 快切素材 sets motion to strong, duration to 1.0s or less, and sorts by motion. 我的收藏 is the star you set in the lightbox. Uploaded clips land under 「未知来源」 in the author views, because there is no way to know who shot them.

**Preview.** Click a frame to open the lightbox. It shows the keyframe and the shot's timecode range; `←` / `→` step shots, `F` toggles fullscreen, `S` stars the shot, `Esc` closes. 「原图 1:1」 opens the keyframe at native resolution in a new tab. 「复制引用」 copies the source path plus timecode.

**Export.** Click a filename on a shot card, or open 「视频画册」 → 「全部」 and click a card, to reach the workbench (「拉片工作台」). The card 「达芬奇时间线导出」 has three downloads: EDL (CMX3600 cut points), CSV (shot list with timecodes, duration, motion, favorite flag) and SRT. This build never transcribes audio, so there is no transcript and the SRT download answers with an error instead of a file. The footer repeats CSV and has a primary 「导出 EDL」 button. Every CUT in the EDL references the same source clip: you get that one clip cut at its shot boundaries, not a multi-clip rough cut.

<a id="what-it-does-not-do"></a>

## What it does not do

Read this before you install.

- **No AI.** No vision tagging, no speech-to-text, no BGM recognition, no design reverse-engineering and no vector search. The fields this build cannot fill (shot size, camera angle, mood, subject, palette, hue bucket) stay empty, so those filters return nothing. Keyword search on the shot wall only matches the video title, which is the file name you uploaded.
- **The EDL describes one clip.** Every CUT points at the same source clip, with source timecodes taken from positions inside that clip. Import it into Resolve and you get that one clip cut at its shot boundaries.
- **Hard cuts only.** It uses ffmpeg's frame-difference scene score (threshold 0.3). Dissolves, fades and wipes usually get missed. The detector card in the workbench lists the other detectors as unavailable, because their weights and runtimes are not in the image.
- **The interface is Chinese.** Buttons, labels, error messages, all of it. This file and [docs/FIRST-RUN.md](docs/FIRST-RUN.md) give the Chinese labels with English glosses.
- **Linux is what we tested.** `scripts/quickstart.sh` is a bash script that drives the `docker compose` subcommand, written to stay compatible with the bash 3.2 that macOS ships. We have not run it on macOS, and Windows is not covered.
- **No Bilibili / YouTube import.** The two tabs that take a URL need host-side downloaders. Only the local-file tab works.

<a id="where-your-data-lives"></a>

## Where your data lives

Relative to the unzipped folder:

```text
./data/      accepted clips under raw/, plus keyframes/, thumbs/, fingerprints/   back this up
./pgdata/    PostgreSQL data directory                                            back this up
./var/       worker heartbeat and job logs (var/logs/import_job_<id>.log)         disposable
./incoming/  upload landing zone; files you drop here for 「扫描导入」 stay untouched
```

Deleting a container does not delete data. `./data` and `./incoming` must be writable by the container user; `quickstart.sh` sets `INSP_UID` / `INSP_GID` to your own ids on first run and checks this for you. Env vars and details: [docs/FIRST-RUN.md](docs/FIRST-RUN.md#settings).

<a id="stop-upgrade-back-up"></a>

## Stop, upgrade, back up

Stop with `bash scripts/quickstart.sh stop`. Start again the same way you did the first time; nothing gets re-imported.

To upgrade: stop, back up `./data` and `./pgdata`, unzip the new release into a fresh folder, move your `./data`, `./pgdata`, `./var`, `./incoming` and `.env.selfhost` across, then run `bash scripts/quickstart.sh`. Schema migrations run when the panel starts, get recorded in a ledger, and re-running them does nothing. Migrations only move forward, so rolling back means restoring the old `./pgdata` together with the old code.

To back up: with the stack stopped, copy `./data` and `./pgdata`. For a logical dump:

```bash
docker compose --env-file .env.selfhost -f docker-compose.lite.yml exec -T db pg_dump -U upin upin > backup.sql
```

User and database are both `upin` unless you changed them in `.env.selfhost`.

<a id="documentation"></a>

## Documentation

By what you want to do: run one clip from import to EDL → [docs/FIRST-RUN.md](docs/FIRST-RUN.md), or its [Chinese version](docs/FIRST-RUN.zh-CN.md). Report a problem, ask for a scenario, send a change → [CONTRIBUTING.md](CONTRIBUTING.md). Report a vulnerability → [SECURITY.md](SECURITY.md). Check third-party attributions → [LICENSE-NOTICE.md](LICENSE-NOTICE.md). Write a short GitHub Pages intro page → [docs/PAGES.md](docs/PAGES.md).

| Document | What is in it |
|---|---|
| [docs/FIRST-RUN.md](docs/FIRST-RUN.md) | One clip from import to EDL, settings, backup, upgrade, troubleshooting |
| [docs/FIRST-RUN.zh-CN.md](docs/FIRST-RUN.zh-CN.md) | 同一份首片教程的中文版 |
| [CONTRIBUTING.md](CONTRIBUTING.md) | How to report a problem, ask for a scenario, send a change |
| [SECURITY.md](SECURITY.md) | Reporting a vulnerability, and what not to paste into an issue |
| [LICENSE-NOTICE.md](LICENSE-NOTICE.md) | Third-party notices, and what the licenses do not cover |
| [docs/PAGES.md](docs/PAGES.md) | Copy for a short GitHub Pages intro page, in English and Chinese |

<a id="feedback-and-community"></a>

## Feedback and community

| You have | Where it goes |
|---|---|
| The install failed, or the panel behaves oddly | [Issues](https://github.com/yuymf/UpinStudio/issues/new/choose) → **安装反馈 / Install feedback** |
| A workflow you want this build to handle | [Issues](https://github.com/yuymf/UpinStudio/issues/new/choose) → **场景需求 / Use-case request** |
| A question or a longer discussion | [Discussions](https://github.com/yuymf/UpinStudio/discussions), if that tab is open; if it is not open, an issue saying it is not an install report |
| A security problem | No public issue. Read [SECURITY.md](SECURITY.md) |
| A code change | A pull request, see [CONTRIBUTING.md](CONTRIBUTING.md) |

Before you post, scrub logs, screenshots and command output: the database password in `.env.selfhost` and any other key, your home directory paths and hostname, LAN or tailnet addresses, real clip titles and file names, and frames of footage you do not own. Replace them with `<redacted>`. The issue forms have a checkbox for this, [CONTRIBUTING.md](CONTRIBUTING.md) spells out the rest. Reports still carrying secrets or third-party media get sent back.

A few boundaries: this build has no vision tagging, transcription, BGM recognition, design reverse-engineering or vector search, so requests to add them do not belong here. Keep the discussion on the code and the workflow in this repository. Security reports go through [SECURITY.md](SECURITY.md); everything else stays in the open. This is a small project, with no response-time guarantee.

<a id="license"></a>

## License

Apache-2.0 for the code, CC BY 4.0 for the technique dictionary, and a notice file for everything else: [LICENSE](LICENSE) · [LICENSE-DATA](LICENSE-DATA) · [LICENSE-NOTICE.md](LICENSE-NOTICE.md).

<p align="center"><sub><a href="README.zh-CN.md">简体中文</a> · <b>English</b></sub></p>
