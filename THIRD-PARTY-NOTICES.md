# 第三方组件声明（THIRD-PARTY-NOTICES）

本文件逐项列出 UpinStudio 发行包实际随附或使用的第三方组件、版本、许可与出处。
各组件的许可优先于本项目自身的 Apache-2.0 许可。

## 随附源码

| 组件 | 版本 | 许可 | 出处 |
| --- | --- | --- | --- |
| `vendor/reelbench/` | 上游 commit `0d2743a` | Apache-2.0 | <https://github.com/eternityspring/reelbench-skills>（见 `vendor/reelbench/LICENSE` 与 `vendor/reelbench/NOTICE`） |

## Python 依赖（`docker/requirements-lite.txt`）

| 组件 | 版本 | 许可 | 出处 |
| --- | --- | --- | --- |
| fastapi | 0.156.1 | MIT | <https://github.com/fastapi/fastapi> |
| uvicorn | 0.54.0 | BSD-3-Clause | <https://github.com/encode/uvicorn> |
| jinja2 | 3.1.6 | BSD-3-Clause | <https://github.com/pallets/jinja> |
| httpx | 0.28.1 | BSD-3-Clause | <https://github.com/encode/httpx> |
| python-multipart | 0.0.32 | Apache-2.0 | <https://github.com/Kludex/python-multipart> |
| psycopg[binary] | 3.3.6 | LGPL-3.0-only | <https://github.com/psycopg/psycopg> |

- `psycopg[binary]` 采用 LGPL-3.0-only，全文见 <https://www.gnu.org/licenses/lgpl-3.0.html>；用户可按 LGPL 的要求替换该库。

## 容器镜像

以下镜像由用户在本地执行 `docker build` / `docker compose` 时拉取，本仓不转发镜像：

| 镜像 | 许可 | 说明 |
| --- | --- | --- |
| `python:3.11-slim-bookworm` | Python Software Foundation License 2.0 + Debian 组件各自许可 | 官方 Python 镜像与 Debian 基础系统 |
| `pgvector/pgvector:pg16-trixie` | PostgreSQL License；pgvector 扩展为 PostgreSQL License | pgvector 扩展出处：<https://github.com/pgvector/pgvector> |
| `mwader/static-ffmpeg:7.1` | 构建包装 MIT；镜像内 ffmpeg/ffprobe 含 GPL 组件 | 构建包装出处：<https://github.com/mwader/static-ffmpeg>；ffmpeg/ffprobe 二进制含 GPL 组件（如 libx264/libx265），按 GPL 分发，源码与许可见 <https://ffmpeg.org/> 与 <https://www.gnu.org/licenses/gpl-3.0.html> |

## 数据与项目资产

| 内容 | 许可 | 说明 |
| --- | --- | --- |
| 技法字典 `schema/023_cinematic_techniques.sql` | CC BY 4.0 | 本项目 UpinStudio 整理；署名要求见 `LICENSE-DATA` |
| 项目标识图 `docs/assets/brand/upinstudio-logo.png`、`panel/static/hub-avatar-256.png` | 项目资产，不随 Apache-2.0 授权 | 仅用于指代本项目，不构成商标许可，权属不变 |

`vendor/` 下的上游许可文件保持原样，不改写、不裁剪。
