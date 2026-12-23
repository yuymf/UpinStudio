# 权利边界声明（LICENSE-NOTICE）

一句话原则：**标注是我们造的，片子是别人的。**

本仓采用双轨许可（代码 [Apache-2.0](LICENSE) + 技法字典 [CC BY 4.0](LICENSE-DATA)），
但**只有代码与技法字典开源**。下面四类东西不在任何开源许可范围内，无论它们是否出现在
本仓的示例、导出或文档里。

## 明确排除项（4 类）

| # | 排除对象 | 落点 | 为什么排除 |
| --- | --- | --- | --- |
| 1 | **镜头标注数据**：`shots` / `assets` 的切分结果、`shots.tags` 的取值、评分、派生 prompt 与 embedding | 运行期数据库与数据目录（默认 `/mnt/data/upinstudio`），不随仓分发 | 标注是本项目的人工与算力产出，是产品本体；开放它等于把核心资产送出去 |
| 2 | **任何原片与关键帧**：视频文件、关键帧、缩略图、抽出的音轨、字幕 | `raw/` `keyframes/` `thumbs/` `audio_cache/` `subtitles/`（均在数据目录下） | 片子是别人的：版权与邻接权属原视频作者与平台，本仓无权转授 |
| 3 | **文档里的截图**：界面截图、工作台录屏、示例画面 | 原私仓的 `docs/assets/screens/` 与文档引用的截图（不在本发行包内） | 截图里含有第三方影片画面与真实素材信息，随文档一起开源等于二次分发他人作品 |
| 4 | **`sfx_library` 与 `sfx_external` 的第三方索引**：音效元数据、试听链接、来源站点的字段映射 | 运行期数据目录与 `sfx_external` 相关表 | 索引条目来自第三方站点（BGM 库 / 音效站 / 开放素材库），条款各不相同，本仓只做指向不做转授 |

补充口径：

- 「不随仓分发」不等于「放弃权利」——排除项的权利仍归各自权利人（本仓或第三方）。
- 想用标注数据或原片做商业用途，需要单独授权，不在本仓任何许可覆盖范围内。
- 导出文件（JSON / CSV / 报告）里若含上述字段，整份导出**按排除项对待**，不因为格式是文本就变成开源数据。
- 本发行包随附的项目标识 `docs/assets/brand/upinstudio-logo.png` 与 `panel/static/hub-avatar-256.png` 仅用于指代本项目；项目名称与标识不随代码许可授予（不构成商标许可），权属不变。

## 第三方声明

以下是本仓**实际随附**的第三方内容及其许可。它们各自的许可优先于本仓许可：

| 路径 | 内容 | 许可 | 出处 |
| --- | --- | --- | --- |
| `vendor/reelbench/` | 移植自 reelbench-skills 的算法与受控词表（`taxonomy.py` / `motion.py` / `gates.py`） | Apache-2.0（同目录 `LICENSE` 为上游逐字节副本） | <https://github.com/eternityspring/reelbench-skills> @ `0d2743a`，移植日期 2026-10-19，详见 `vendor/reelbench/NOTICE` |
| `vendor/opencv-zoo/` | `face_detection_yunet_2023mar.onnx`（人脸检测权重）（不在本 Lite 发行包内） | Apache-2.0 | <https://github.com/opencv/opencv_zoo>，详见 `THIRD-PARTY-NOTICES.md` |
| 运行时抓取的第三方元数据 | B 站 / YouTube / Openverse / 酷狗 / 网易云的标题、作者、封面链接、试听链接（Lite 无 URL 抓取；仅 Full 版运行时使用） | 各站点自身条款 | 本仓只存元数据与链接，**媒体文件不落仓、不转授** |
| `docker/requirements-lite.txt` 与容器基础镜像 | Python 依赖（fastapi / uvicorn / jinja2 / httpx / python-multipart / psycopg）及 `python:3.11-slim-bookworm`、`pgvector/pgvector:pg16-trixie`、`mwader/static-ffmpeg:7.1` | 各自许可（MIT / BSD-3-Clause / Apache-2.0 / LGPL-3.0-only / PSF-2.0 / PostgreSQL License / GPL 等） | 逐项见 `THIRD-PARTY-NOTICES.md` |

`vendor/` 下的上游许可文件保持原样，不改写、不裁剪。

## 兜底规则

某个文件既没有在 [`LICENSE`](LICENSE) / [`LICENSE-DATA`](LICENSE-DATA) 里被明确覆盖，
也不在上面的排除项里时：**按 Apache-2.0 处理**。判断不了就先问，别默认它开源。

联系方式：在本仓提 issue（<https://github.com/yuymf/UpinStudio/issues>）。
