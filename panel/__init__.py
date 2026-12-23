"""UpinStudio 面板包（原卡 t_a43f2349：只读 Web 面板）。

纯读本机 PostgreSQL 与本地 jpg 文件；不写库、不删文件、不访问任何外部平台。

版本号只有一个真源：`panel/config.py` 的 `VERSION`（`/health`、`/api/system/info`、
契约测试都从那里读）。这里只做转出，**不许再写死字面量** —— 本文件曾长期写着
`__version__ = "0.1.0"`，而 `config.VERSION` 已经到 `0.3.x`，两者漂移了几轮却没有任何
断言同时看这两处，于是 `import panel; panel.__version__` 一直在骗人（2026-10-29 修复，
`tests/test_repo_version_contract.py` 新增断言 + 禁止字面量的结构守卫）。
"""

from .config import VERSION

__all__ = ["VERSION", "__version__"]

__version__ = VERSION
