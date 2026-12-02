"""
本地 RAG 离线评测脚本（计算 Recall@5 与 MRR，量化对比 ILIKE vs FTS5 BM25 vs Hybrid RAG）。

用法：
  ./venv/bin/python3 scripts/eval_rag.py
"""

import json
import os
import sys

ROOT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT_DIR not in sys.path:
    sys.path.insert(0, ROOT_DIR)

try:
    from dotenv import load_dotenv
    load_dotenv(os.path.join(ROOT_DIR, '.env'))
except Exception:
    pass

from app import create_app  # noqa: E402
from app.agent.fts import fts_bm25_search, rebuild_fts_index  # noqa: E402
from app.agent.tools import _exec_search_articles  # noqa: E402
from app.models.article import Article  # noqa: E402


def _hit_rank(titles: list[str], expected_keywords: list[str]) -> int:
    for idx, title in enumerate(titles, 1):
        low = (title or '').lower()
        if any(kw.lower() in low for kw in expected_keywords):
            return idx
    return 0


def main():
    cases_path = os.path.join(ROOT_DIR, 'tests', 'rag_eval_cases.json')
    with open(cases_path, 'r', encoding='utf-8') as f:
        cases = json.load(f)

    app = create_app()
    with app.app_context():
        total_arts = Article.query.count()
        if total_arts == 0:
            print('当前数据库无文章，请先同步文章后再运行评测。')
            return
        rebuild_fts_index()

        fts_hits = 0
        fts_mrr = 0.0
        hybrid_hits = 0
        hybrid_mrr = 0.0

        print(f'开始评测 {len(cases)} 道基准题（当前站内文章数：{total_arts}）...\n')
        for idx, case in enumerate(cases, 1):
            q = case['query']
            kws = case['expected_keywords']

            # 1. 纯 FTS5 BM25 路
            fts_res = fts_bm25_search(q, limit=5)
            fts_map = {a.id: a.title for a in Article.query.filter(Article.id.in_([r['article_id'] for r in fts_res])).all()} if fts_res else {}
            fts_titles = [fts_map[r['article_id']] for r in fts_res if r['article_id'] in fts_map]
            r_fts = _hit_rank(fts_titles, kws)
            if r_fts:
                fts_hits += 1
                fts_mrr += 1.0 / r_fts

            # 2. Hybrid RAG（BM25 + 向量 + RRF）
            hyb = _exec_search_articles(q, module='all', limit=5)
            hyb_titles = [a['title'] for a in hyb.get('articles') or []]
            r_hyb = _hit_rank(hyb_titles, kws)
            if r_hyb:
                hybrid_hits += 1
                hybrid_mrr += 1.0 / r_hyb

            print(f"[{idx:02d}] Q: {q}")
            print(f"     FTS5   Rank={r_fts or '-'} | Top1={fts_titles[0] if fts_titles else '无'}")
            print(f"     Hybrid Rank={r_hyb or '-'} ({hyb.get('mode')}) | Top1={hyb_titles[0] if hyb_titles else '无'}")

        n = len(cases)
        print('\n===== 评测汇总 =====')
        print(f'FTS5 BM25   : Recall@5 = {fts_hits}/{n} ({fts_hits / n:.1%}) | MRR = {fts_mrr / n:.3f}')
        print(f'Hybrid RAG  : Recall@5 = {hybrid_hits}/{n} ({hybrid_hits / n:.1%}) | MRR = {hybrid_mrr / n:.3f}')


if __name__ == '__main__':
    main()
