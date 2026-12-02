#!/bin/sh
# 容器入口：确保表结构存在；数据库为空且 SEED_SAMPLE=1 时导入随包样例，然后启动应用。
set -e

echo "[entrypoint] init database at ${MANHOLE_DB_PATH:-/data/manhole.db}"
if [ "${SEED_SAMPLE:-1}" = "1" ]; then
    python -m manhole.cli init-db --seed
else
    python -m manhole.cli init-db
fi

exec "$@"
