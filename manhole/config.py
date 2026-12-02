"""运行路径与环境配置。

数据库路径、样例目录均可通过环境变量覆盖，便于测试与容器部署。
"""

from __future__ import annotations

import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent

# SQLite 数据库文件路径。容器内默认 /data/manhole.db（见 docker-compose.yml）。
DB_PATH = Path(os.environ.get("MANHOLE_DB_PATH", str(BASE_DIR / "data" / "manhole.db")))

# 随仓库提供的样例 CSV（种子数据与页面下载用）。
SAMPLE_DIR = Path(os.environ.get("MANHOLE_SAMPLE_DIR", str(BASE_DIR / "samples")))

# 首次初始化且库为空时是否自动导入样例。
SEED_SAMPLE = os.environ.get("SEED_SAMPLE", "1").strip() not in ("0", "false", "False", "")

MAX_UPLOAD_BYTES = 8 * 1024 * 1024
