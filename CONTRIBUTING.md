# Contributing

## What this repository is

This is UpinStudio, the CPU-only edition: local video in, shots split on CPU, shot wall, preview, EDL and CSV export. It is self-contained. Nothing here needs a private repository, a hosted service or an account.

The AI half of the project (vision tagging, transcription, BGM recognition, design reverse-engineering, vector search) is not part of this repository and is not promised here. Please keep proposals inside the CPU-only boundary: no GPU, no model weights, no `cv2` / `numpy` / `av` / `torch` / `playwright` in the shipped image. The `Dockerfile.lite` asserts at build time that all of those are absent and that `nvidia-smi` is not on the PATH, so a pull request that drags one of them in will fail its own build.

## Where to send what

| You have | Go here |
|---|---|
| The install did not work, or worked strangely | Issues → **安装反馈 / Install feedback** form |
| A scenario you want UpinStudio to handle, or a workflow it breaks | Issues → **场景需求 / Use-case request** form |
| A security problem | Do not open an issue. Read [SECURITY.md](SECURITY.md) |
| A fix or a change | A pull request, see below |

Before filing an install report, run through section 9 of [docs/FIRST-RUN.zh-CN.md](docs/FIRST-RUN.zh-CN.md) (or [docs/FIRST-RUN.md](docs/FIRST-RUN.md)). It covers the port conflict, the docker subnet pool, the postgres password mismatch, the incoming-permission failure and the "job stays pending" case, which between them account for most reports.

## Scrub before you post

Logs, screenshots and command output from a real library carry things you do not want public:

- the database password from `.env.selfhost`, and any other token or key
- your home directory paths, hostname, LAN or tailnet addresses
- real clip titles, file names, channel names
- frames or thumbnails of footage you do not own

Replace them with `<redacted>` or a made-up value. The issue forms have a checkbox for this; the maintainers will send back anything that still carries secrets or third-party media.

## Sending a change

Small pull requests get merged faster than large ones. If you are fixing a bug, one fix per pull request. If you are proposing a behaviour change, open the use-case form first; it is cheaper to agree on the shape than to rework a branch.

The house rules that reviewers will hold you to:

- **The panel never invents numbers.** When data is missing, the UI shows an empty state, a reason, or an error. Never a plausible zero, a fake progress bar, or a hardcoded count that happens to look right. This rule is enforced by tests in a few places; keep it when you add UI.
- **Degrade out loud.** If a capability is absent in this build, say which one and what still works. Silent fallback is treated as a bug.
- **Relative links only.** Docs in this repository link to files in this repository. Do not link to private notes, internal runbooks, test artifacts or unreviewed screenshots. The only image the front-page docs use is `docs/assets/brand/upinstudio-logo.png`.
- **No real media.** Do not commit clips, keyframes, thumbnails, screenshots of your own footage or anything else you cannot license. Tests generate synthetic material.
- **Keep the image thin.** `docker/requirements-lite.txt` has six packages on purpose. See the boundary note above.
- **Commit messages** in English or Chinese are both fine. Say what changed and why.

When you open the pull request, the template asks what you ran. Be specific: "ran `bash scripts/quickstart.sh` on a fresh unzip, imported a 40s 1080p clip, exported the EDL" is useful; "tested locally" is not.

## Tests

Tests live in `tests/`. The ones that touch the database are written against a disposable PostgreSQL database: `tests/conftest.py` refuses to run against anything that is not named `inspiration_test_<UTC>_<pid>`, and it reads `.env` from the repository root. Pointing it at a library you care about is exactly what that gate exists to prevent.

Running the suite needs a PostgreSQL server and the Python packages from `docker/requirements-lite.txt`. If that is more setup than you want for a docs or template change, open the pull request and say which parts you exercised by hand; a maintainer will run the gates.

If your change touches import, splitting or export, the quickest end-to-end check is `bash scripts/first-run-smoke.sh`: it builds a throwaway stack on its own port and subnet, makes a synthetic clip with the ffmpeg inside the image, and asserts that login, upload, shot split, keyframe extraction and a non-empty EDL all work. It never touches your own stack or data.

## License of contributions

By opening a pull request you agree that your contribution is licensed under the repository's terms: Apache-2.0 for code and templates, CC BY 4.0 for the technique dictionary in `schema/023_cinematic_techniques.sql`. See [LICENSE](LICENSE), [LICENSE-DATA](LICENSE-DATA) and [LICENSE-NOTICE.md](LICENSE-NOTICE.md).

---

## 中文说明

这个仓库是 UpinStudio（CPU 版）：本地视频进，CPU 切镜，镜头墙，预览，导出 EDL 和 CSV。它自成一体，不依赖私有仓库、托管服务或账号。

AI 那一半（视觉打标、语音转写、BGM 识曲、设计逆向、向量检索）不在这个仓库里，也不在这里承诺。提改动时请守住 CPU 版的边界：不要 GPU、不要模型权重、不要把 `cv2` / `numpy` / `av` / `torch` / `playwright` 带进 CPU 版镜像。`Dockerfile.lite` 在构建期断言这些都不存在、PATH 里没有 `nvidia-smi`，带进来构建自己就会红。

**去哪提什么**

- 安装没成、装完行为奇怪 → Issues 里的「安装反馈」表单。
- 有想跑的场景、或者某个流程在这个版本里断了 → Issues 里的「场景需求」表单。
- 安全问题 → 不要开 issue，看 [SECURITY.md](SECURITY.md)。
- 修 bug 或改东西 → 直接开 PR。

提安装反馈之前，先照 [docs/FIRST-RUN.zh-CN.md](docs/FIRST-RUN.zh-CN.md) 第 9 节过一遍：端口冲突、docker 网段耗尽、postgres 密码对不上、incoming 权限不够、任务一直排队，这几条占了绝大多数报告。

**发之前脱敏**：日志和截图里删掉 `.env.selfhost` 里的数据库密码、家目录路径、主机名、内网/tailnet 地址、真实片名和文件名，以及你没有权利发布的画面。表单里有这一项，没脱敏的会被退回。

**改动的几条规矩**

- 面板不编数字。数据缺了就显示空态、原因或报错，不摆一个看起来合理的 0，也不画假进度条。
- 能力缺了要明说缺哪个、还剩什么能用，不许静默降级。
- 文档只用相对链接，不指向私有笔记、内部运维文档、测试产物或未审截图。首页文档只用一个图：`docs/assets/brand/upinstudio-logo.png`。
- 不提交真实素材：原片、关键帧、缩略图、你自己片子的截图都不要进仓，测试用合成素材。
- 镜像保持薄：`docker/requirements-lite.txt` 只有六个包，这是故意的。
- 提交信息中英文都行，写清楚改了什么、为什么。

**测试**在 `tests/`。碰数据库的用例对着一个一次性库跑：`tests/conftest.py` 只认 `inspiration_test_<UTC>_<pid>` 这种库名，并且会读仓库根的 `.env`。别把它指到你真正在用的库上，那道闸就是为这个存在的。

改动碰到导入、切镜或导出的话，最快的端到端检查是 `bash scripts/first-run-smoke.sh`：它用自己的端口和网段另起一套临时栈，用镜像里的 ffmpeg 现生成合成素材，断言登录、上传、切镜、关键帧和一份非空 EDL 都走得通，不碰你自己的栈和数据。

**贡献许可**：开 PR 即视为同意按本仓条款授权：代码与模板 Apache-2.0，`schema/023_cinematic_techniques.sql` 里的技法字典 CC BY 4.0。详见 [LICENSE](LICENSE)、[LICENSE-DATA](LICENSE-DATA)、[LICENSE-NOTICE.md](LICENSE-NOTICE.md)。
