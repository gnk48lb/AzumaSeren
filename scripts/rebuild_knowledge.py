"""强制重建知识库与专有媒体库索引（Milvus / BM25 / Neo4j）

替代原 `main.py --rebuild`：只应在本机或明确需要重建索引的维护窗口运行；
不要在云主机日常运行或 Milvus Lite 路径修复前运行。

用法：
    uv run python scripts/rebuild_knowledge.py
退出码：0 成功；1 失败。
"""

from app import bootstrap

bootstrap.apply()

from app import logging_config

logging_config.setup_logging("script")

import sys

from app import config
from app.services import startup


def main() -> int:
    config.REFRESH_COLLECTION = True
    try:
        startup.run_global_database_init()
        print("✅ 知识库与媒体库重建完成。")
        return 0
    except Exception as e:
        print(f"❌ 重建失败: {type(e).__name__}: {str(e)[:200]}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
