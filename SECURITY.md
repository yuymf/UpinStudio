# Security policy

## What this software is, security-wise

UpinStudio is a single-user tool that you run on your own machine. It has one shared password and no accounts: set `INSP_LOGIN_PASSWORD` in `.env.selfhost` and every page except `/health` needs a login; leave it empty and nothing does. There is no TLS, no user table, no role model, and no rate limiting beyond a short lockout on repeated failed logins.

That shape decides what counts as a vulnerability here.

**In scope.** Things that break a promise the code makes, for example:

- getting past the login gate without the password when `INSP_LOGIN_PASSWORD` is set, or reading a session cookie's contents that the server never meant to expose
- reading or writing files outside the data directories through `/thumbs/`, `/keyframes/`, `/static/`, `/api/import/scan` or an uploaded file name
- executing script in the panel through a field that came from an uploaded file (file name, title, metadata) or through the login redirect
- leaking a secret, a local absolute path or another user's data into a page or a log the requester should not see
- a container escaping its intended filesystem boundary through the shipped compose file or entrypoint

**Out of scope.** Running with `INSP_BIND_IP=0.0.0.0` and no login password is documented exposure, not a vulnerability. Missing TLS, missing multi-user permissions, missing audit logging, self-XSS, and anything that needs shell access to the host or to the Docker socket are out of scope. So is filling your own disk with uploads you made yourself.

## Reporting

Use GitHub's private vulnerability reporting: on this repository open the **Security** tab and choose **Report a vulnerability**. If that option is not available, open an issue whose text is only "security report, need a private channel" and nothing else, and wait to be contacted. Do not put the details, a proof of concept or a dump in a public issue.

Include:

- the commit or release you ran, and how it was started (quickstart, compose directly, which env vars you changed)
- what you did, what you expected, what happened
- the smallest reproduction you have
- impact as you see it

Do not attach a real library, real clip names, a database dump or your `.env.selfhost`. If a reproduction needs data, generate it: a synthetic clip made with ffmpeg is enough for most of this code.

Please test only against an instance you run yourself. Do not probe other people's panels.

## What happens next

Reports get read and, if they hold up, fixed in the next release. There is no bug bounty and no response-time guarantee; this is a small project. Credit in the release notes if you want it, or stay anonymous, whichever you prefer.

---

## 中文

UpinStudio 是装在自己机器上的单人工具。鉴权只有一个共享口令、没有账号：在 `.env.selfhost` 里设了 `INSP_LOGIN_PASSWORD`，除 `/health` 以外全站要登录；留空就完全不启用。它没有 TLS、没有用户表、没有权限模型，登录失败只有很短的封禁。所以什么算漏洞、什么不算，是按这个形态定的。

**算漏洞的**：设了口令还能绕过登录；通过 `/thumbs/`、`/keyframes/`、`/static/`、`/api/import/scan` 或上传文件名读写数据目录以外的文件；通过上传文件带进来的字段（文件名、标题、元数据）或登录跳转在面板里执行脚本；把密钥、本机绝对路径或别人不该看到的数据露到页面或日志里；通过随附的 compose 文件或入口脚本逃出预期的文件系统边界。

**不算漏洞的**：把 `INSP_BIND_IP` 设成 `0.0.0.0` 又不设口令（这是文档里写明的暴露）；没有 TLS；没有多用户权限；没有审计日志；self-XSS；需要宿主 shell 或 Docker socket 才能做的事；用你自己的上传把自己的磁盘写满。

**怎么报**：用 GitHub 的私下报告漏洞（仓库的 **Security** 页 → **Report a vulnerability**）。如果那个入口不存在，就开一个 issue，正文只写「安全报告，需要一个私下通道」，别的什么都不要写。不要把细节、复现步骤或 dump 贴在公开 issue 里。

**带上这些**：你跑的 commit 或版本、怎么起的（quickstart、直接 compose、改了哪些环境变量）；你做了什么、预期什么、实际发生什么；最小的复现；你判断的影响。

**别带这些**：真实素材库、真实片名、数据库 dump、你的 `.env.selfhost`。复现需要数据就用 ffmpeg 合成一段。

只测你自己跑的实例，别去探别人的面板。

这个项目很小：报告会看，站得住就修进下一个版本；没有赏金，也没有响应时间承诺。
