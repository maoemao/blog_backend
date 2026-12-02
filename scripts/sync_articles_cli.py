"""
命令行自动同步入口（供 GitHub Actions 发版后自动同步 & 每日定时同步调用）。

用法：
  ./venv/bin/python3 scripts/sync_articles_cli.py            # 同步多仓库文章 + 自动标签 + 重建 FTS5
  ./venv/bin/python3 scripts/sync_articles_cli.py --reindex  # 同时增量补建 RAG 向量索引（每批最多 15 篇）
"""

import argparse
import os
import sys

# 确保项目根目录在 sys.path 中
ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

try:
    from dotenv import load_dotenv
    load_dotenv(os.path.join(ROOT_DIR, '.env'))
except Exception:
    pass

from app import create_app  # noqa: E402
from app.agent.rag import get_api_key, reindex_all_articles  # noqa: E402
from app.models.user import User  # noqa: E402
from app.routes.sync import run_article_sync  # noqa: E402


def main():
    parser = argparse.ArgumentParser(description='自动同步 GitHub Markdown 博客文章、自动标签与索引')
    parser.add_argument('--reindex', action='store_true', help='同步完成后增量构建最多 15 篇未索引文章的 RAG 向量')
    args = parser.parse_args()

    app = create_app()
    with app.app_context():
        admin = User.query.order_by(User.id.asc()).first()
        if not admin:
            print('[sync-cli] 数据库中尚无管理员用户，跳过同步。')
            return

        result, status_code = run_article_sync(author_id=admin.id, username=admin.username, backfill_tags=True)
        print(
            f"[sync-cli] HTTP {status_code} | source={result.get('source')} | "
            f"created={result.get('created', 0)} updated={result.get('updated', 0)} "
            f"skipped={result.get('skipped', 0)} tagged={result.get('auto_tagged', 0)}"
        )

        if args.reindex and get_api_key():
            rag_rep = reindex_all_articles(api_key=get_api_key(), force=False, batch_limit=15, throttle_sec=0.35)
            print(
                f"[sync-cli] RAG incremental reindex | indexed={rag_rep['indexed']} "
                f"skipped={rag_rep['skipped']} failed={rag_rep['failed']} "
                f"remaining={rag_rep['remaining_unindexed']}"
            )


if __name__ == '__main__':
    main()
