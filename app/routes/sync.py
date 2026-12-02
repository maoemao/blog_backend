import hashlib
import http.client
import json
import os
import re
import socket
import ssl
import urllib.parse
from datetime import datetime

from flask import Blueprint, current_app, jsonify

from app import db
from app.agent.fts import rebuild_fts_index
from app.models.article import Article
from app.models.article_sync import ArticleSyncRecord
from app.models.category import Category
from app.models.tag import Tag
from app.utils.auth import get_current_user, jwt_required
from app.utils.auto_tagger import extract_auto_tags
from app.utils.logger import log_event
from app.utils.middleware import get_request_id

sync_bp = Blueprint('sync', __name__)


class _IPv4HTTPSConnection(http.client.HTTPSConnection):
    """强制使用 IPv4 连接 GitHub，避免部分 VPS IPv6 路由超时"""

    def connect(self):
        last_err = None
        for res in socket.getaddrinfo(self.host, self.port, socket.AF_INET, socket.SOCK_STREAM):
            af, socktype, proto, _, sa = res
            sock = None
            try:
                sock = socket.socket(af, socktype, proto)
                sock.settimeout(self.timeout)
                sock.connect(sa)
                self.sock = self._context.wrap_socket(sock, server_hostname=self.host)
                return
            except OSError as err:
                last_err = err
                if sock is not None:
                    sock.close()
        if last_err is not None:
            raise last_err
        raise OSError(f'无法解析 {self.host} 的 IPv4 地址')


def _slugify(name: str) -> str:
    slug = re.sub(r'[^a-zA-Z0-9]+', '-', name.strip().lower()).strip('-')
    if slug:
        return slug[:48]
    return 'tag-' + hashlib.md5(name.encode('utf-8')).hexdigest()[:8]


def _infer_category_from_path(source_path: str, base_dir: str = 'docs/blog'):
    """当文档未指定固定模块或 Frontmatter category 时，取 base_dir 下的一级子文件夹名作为分类"""
    norm_path = (source_path or '').replace('\\', '/').strip('/')
    norm_base = (base_dir or '').replace('\\', '/').strip('/')
    if norm_base and norm_path.startswith(norm_base + '/'):
        rel = norm_path[len(norm_base) + 1:]
    else:
        rel = norm_path
    parts = [p for p in rel.split('/') if p]
    if len(parts) >= 2:
        return parts[0][:50]
    return None


def _parse_markdown_doc(source_path: str, raw_text: str, base_dir: str = 'docs/blog', fixed_module: str | None = None):
    """解析 Markdown 文档的可选 YAML Frontmatter、标题、分类/模块、标签与正文"""
    text = (raw_text or '').replace('\r\n', '\n').strip()
    meta = {}
    body = text

    if text.startswith('---\n'):
        end_idx = text.find('\n---\n', 4)
        if end_idx != -1:
            fm_block = text[4:end_idx]
            body = text[end_idx + 5:].lstrip('\n')
            for line in fm_block.splitlines():
                line = line.strip()
                if not line or line.startswith('#') or ':' not in line:
                    continue
                k, v = line.split(':', 1)
                k = k.strip().lower()
                v = v.strip().strip('"').strip("'")
                if k == 'tags':
                    v_clean = v.strip('[]')
                    meta['tags'] = [t.strip().strip('"').strip("'") for t in v_clean.split(',') if t.strip()]
                else:
                    meta[k] = v

    title = (meta.get('title') or '').strip()
    if not title:
        m = re.match(r'^#\s+(.+)$', body, flags=re.MULTILINE)
        if m:
            title = m.group(1).strip()
        else:
            basename = os.path.basename(source_path)
            title = re.sub(r'\.(md|markdown)$', '', basename, flags=re.IGNORECASE)

    # 剥离正文开头与 title 重复的一级标题（# Title），避免详情页出现双标题
    first_line_match = re.match(r'^#\s+(.+?)\s*(?:\n+|$)', body)
    if first_line_match and first_line_match.group(1).strip() == title:
        body = body[first_line_match.end():].lstrip('\n')

    # 如果同步源指定了固定模块名（例如 Agent 学习手册 / AI 知识库），优先归入该模块
    if fixed_module:
        category_name = fixed_module
    else:
        category_name = (meta.get('category') or '').strip() or _infer_category_from_path(source_path, base_dir=base_dir)
    tag_names = meta.get('tags') or []

    return {
        'title': title[:200],
        'content': body,
        'category_name': category_name,
        'tag_names': tag_names,
    }


def _https_get_text(host: str, path: str, headers: dict, timeout: int = 25) -> str:
    conn = _IPv4HTTPSConnection(host, 443, timeout=timeout, context=ssl.create_default_context())
    try:
        conn.request('GET', path, headers=headers)
        resp = conn.getresponse()
        body = resp.read().decode('utf-8', errors='replace')
        if resp.status != 200:
            raise RuntimeError(f'{host} HTTP {resp.status}: {body[:200]}')
        return body
    finally:
        conn.close()


def _github_get_tree_paths(repo: str, branch: str, token: str = '') -> list[str]:
    """通过 Git Trees API 一次性获取仓库全部文件路径（仅消耗 1 次 API 额度）"""
    headers = {
        'User-Agent': 'blog-backend-sync',
        'Accept': 'application/vnd.github+json',
    }
    if token:
        headers['Authorization'] = f'Bearer {token}'
    api_path = f'/repos/{repo}/git/trees/{urllib.parse.quote(branch)}?recursive=1'
    data = json.loads(_https_get_text('api.github.com', api_path, headers=headers))
    return [
        entry['path']
        for entry in (data.get('tree') or [])
        if entry.get('type') == 'blob' and entry.get('path')
    ]


def _github_download_raw(repo: str, branch: str, file_path: str, token: str = '') -> str:
    """直接从 raw.githubusercontent.com 下载 Markdown 原文（不受 GitHub REST API 60次/小时限流）"""
    headers = {'User-Agent': 'blog-backend-sync'}
    if token:
        headers['Authorization'] = f'Bearer {token}'
    encoded_path = '/'.join(urllib.parse.quote(seg) for seg in file_path.strip('/').split('/'))
    raw_path = f'/{repo}/{urllib.parse.quote(branch)}/{encoded_path}'
    return _https_get_text('raw.githubusercontent.com', raw_path, headers=headers)


def fetch_markdown_from_github(repo: str, dir_path: str, branch: str, token: str = '', tree_cache: dict | None = None):
    """拉取 GitHub 指定目录下的所有 .md 文件，返回 [(repo_file_path, raw_text), ...]"""
    cache_key = (repo, branch)
    if tree_cache is not None and cache_key in tree_cache:
        all_paths = tree_cache[cache_key]
    else:
        all_paths = _github_get_tree_paths(repo, branch, token=token)
        if tree_cache is not None:
            tree_cache[cache_key] = all_paths

    prefix = dir_path.strip('/')
    prefix_slash = prefix + '/' if prefix else ''
    md_paths = sorted(
        p for p in all_paths
        if (not prefix_slash or p.startswith(prefix_slash) or p == prefix)
        and p.lower().endswith(('.md', '.markdown'))
    )

    docs = []
    for p in md_paths:
        raw_text = _github_download_raw(repo, branch, p, token=token)
        if raw_text.strip():
            docs.append((p, raw_text))
    return docs


def fetch_markdown_from_local(local_dir: str, prefix_path: str = 'docs/blog'):
    """从本地目录读取 .md 文件（作为私有仓库无 Token 或 GitHub 网络异常时的回退方案）"""
    docs = []
    if not local_dir or not os.path.isdir(local_dir):
        return docs

    prefix = prefix_path.strip('/')
    for root, _, files in os.walk(local_dir):
        for fname in sorted(files):
            if not fname.lower().endswith(('.md', '.markdown')):
                continue
            full_path = os.path.join(root, fname)
            rel = os.path.relpath(full_path, local_dir).replace(os.sep, '/')
            source_path = f'{prefix}/{rel}' if prefix else rel
            with open(full_path, 'r', encoding='utf-8', errors='replace') as f:
                content = f.read()
                if content.strip():
                    docs.append((source_path, content))

    docs.sort(key=lambda x: x[0])
    return docs


def _get_or_create_category(name: str):
    if not name:
        return None
    cat = Category.query.filter_by(name=name).first()
    if cat:
        return cat
    slug = _slugify(name)
    if Category.query.filter_by(slug=slug).first():
        slug = f'{slug}-{hashlib.md5(name.encode()).hexdigest()[:4]}'
    cat = Category(name=name, slug=slug)
    db.session.add(cat)
    db.session.flush()
    return cat


def _get_or_create_tags(names: list):
    tags = []
    for name in names:
        clean = name.strip()
        if not clean:
            continue
        tag = Tag.query.filter_by(name=clean).first()
        if not tag:
            slug = _slugify(clean)
            if Tag.query.filter_by(slug=slug).first():
                slug = f'{slug}-{hashlib.md5(clean.encode()).hexdigest()[:4]}'
            tag = Tag(name=clean, slug=slug)
            db.session.add(tag)
            db.session.flush()
        tags.append(tag)
    return tags


def _get_sync_sources():
    configured = current_app.config.get('GITHUB_SYNC_SOURCES')
    if configured:
        # 允许测试覆盖 LOCAL_DOCS_DIR 时同步到第一个本地回退源
        sources = [dict(s) for s in configured]
        if sources and not sources[0].get('use_repo_prefix') and current_app.config.get('LOCAL_DOCS_DIR'):
            sources[0]['local_dir'] = current_app.config['LOCAL_DOCS_DIR']
        return sources
    return [{
        'repo': (current_app.config.get('GITHUB_SYNC_REPO') or 'maoemao/blog_backend').strip(),
        'branch': (current_app.config.get('GITHUB_SYNC_BRANCH') or 'main').strip(),
        'path': (current_app.config.get('GITHUB_SYNC_PATH') or 'docs/blog').strip(),
        'module': None,
        'use_repo_prefix': False,
        'local_dir': current_app.config.get('LOCAL_DOCS_DIR') or '',
    }]


def run_article_sync(author_id: int, username: str = 'system', backfill_tags: bool = True):
    """
    可复用的多源文章幂等同步执行函数（供 HTTP 接口、发版自动同步与每日定时任务共用）：
    - 自动按模块/文件夹归类；
    - 自动根据标题/正文提取并补齐技术标签（含存量无标签文章）；
    - 同步完成后自动刷新 SQLite FTS5 全文索引。
    """
    token = (current_app.config.get('GITHUB_TOKEN') or os.environ.get('GITHUB_TOKEN') or '').strip()
    sources_cfg = _get_sync_sources()

    tree_cache = {}
    total_created = 0
    total_updated = 0
    total_skipped = 0
    total_docs = 0
    auto_tagged = 0
    all_items = []
    source_reports = []
    used_sources = set()

    for cfg in sources_cfg:
        repo = (cfg.get('repo') or '').strip()
        branch = (cfg.get('branch') or 'main').strip()
        dir_path = (cfg.get('path') or '').strip()
        fixed_module = cfg.get('module')
        use_repo_prefix = bool(cfg.get('use_repo_prefix', False))
        local_dir = cfg.get('local_dir') or ''

        src_type = 'github'
        fallback_reason = None
        try:
            docs = fetch_markdown_from_github(repo, dir_path, branch, token=token, tree_cache=tree_cache)
        except Exception as exc:
            fallback_reason = str(exc)
            docs = fetch_markdown_from_local(local_dir, prefix_path=dir_path) if local_dir else []
            if docs:
                src_type = 'local'
            else:
                source_reports.append({
                    'repo': repo,
                    'path': dir_path,
                    'module': fixed_module,
                    'status': 'error',
                    'error': fallback_reason[:240],
                })
                continue

        used_sources.add(src_type)
        s_created = 0
        s_updated = 0
        s_skipped = 0

        for raw_path, raw_text in docs:
            source_path = f'{repo}/{raw_path}' if use_repo_prefix else raw_path
            parsed = _parse_markdown_doc(
                raw_path,
                raw_text,
                base_dir=dir_path,
                fixed_module=fixed_module,
            )
            hash_payload = json.dumps(parsed, ensure_ascii=False, sort_keys=True)
            content_hash = hashlib.sha256(hash_payload.encode('utf-8')).hexdigest()

            record = ArticleSyncRecord.query.filter_by(source_path=source_path).first()
            existing_article = db.session.get(Article, record.article_id) if record else None

            if record and existing_article:
                if record.content_hash == content_hash:
                    if backfill_tags and not existing_article.tags:
                        inferred = extract_auto_tags(
                            existing_article.title,
                            existing_article.content,
                            module_name=parsed['category_name'],
                            existing_tags=parsed['tag_names'],
                        )
                        if inferred:
                            existing_article.tags = _get_or_create_tags(inferred)
                            auto_tagged += 1
                    s_skipped += 1
                    all_items.append({
                        'source_path': source_path,
                        'title': existing_article.title,
                        'article_id': existing_article.id,
                        'action': 'skipped',
                    })
                    continue

                existing_article.title = parsed['title']
                existing_article.content = parsed['content']
                if parsed['category_name']:
                    cat = _get_or_create_category(parsed['category_name'])
                    existing_article.category_id = cat.id if cat else None
                final_tags = extract_auto_tags(
                    parsed['title'],
                    parsed['content'],
                    module_name=parsed['category_name'],
                    existing_tags=parsed['tag_names'],
                )
                if final_tags:
                    existing_article.tags = _get_or_create_tags(final_tags)
                    auto_tagged += 1
                record.content_hash = content_hash
                record.synced_at = datetime.utcnow()
                s_updated += 1
                all_items.append({
                    'source_path': source_path,
                    'title': existing_article.title,
                    'article_id': existing_article.id,
                    'action': 'updated',
                })
            else:
                cat = _get_or_create_category(parsed['category_name']) if parsed['category_name'] else None
                article = Article(
                    title=parsed['title'],
                    content=parsed['content'],
                    author_id=author_id,
                    category_id=cat.id if cat else None,
                )
                final_tags = extract_auto_tags(
                    parsed['title'],
                    parsed['content'],
                    module_name=parsed['category_name'],
                    existing_tags=parsed['tag_names'],
                )
                if final_tags:
                    article.tags = _get_or_create_tags(final_tags)
                    auto_tagged += 1
                db.session.add(article)
                db.session.flush()

                if record:
                    record.article_id = article.id
                    record.content_hash = content_hash
                    record.synced_at = datetime.utcnow()
                else:
                    db.session.add(ArticleSyncRecord(
                        source_path=source_path,
                        article_id=article.id,
                        content_hash=content_hash,
                    ))
                s_created += 1
                all_items.append({
                    'source_path': source_path,
                    'title': article.title,
                    'article_id': article.id,
                    'action': 'created',
                })

        total_created += s_created
        total_updated += s_updated
        total_skipped += s_skipped
        total_docs += len(docs)
        report = {
            'repo': repo,
            'path': dir_path,
            'module': fixed_module,
            'source': src_type,
            'status': 'ok',
            'total': len(docs),
            'created': s_created,
            'updated': s_updated,
            'skipped': s_skipped,
        }
        if fallback_reason:
            report['fallback_note'] = fallback_reason[:160]
        source_reports.append(report)

    if not used_sources and source_reports:
        err_msg = '; '.join(f"{r['repo']}/{r['path']}: {r.get('error', '')}" for r in source_reports)
        log_event(
            category='api',
            event='GITHUB_SYNC_ERROR',
            level='ERROR',
            request_id=get_request_id() or '-',
            message=f'所有同步源均拉取失败：{err_msg[:200]}',
            meta={'sources': source_reports},
        )
        return {
            'error': 'Sync Failed',
            'message': f'拉取 GitHub 文章失败：{err_msg[:240]}',
            'sources': source_reports,
        }, 502

    db.session.commit()
    rebuild_fts_index()

    primary_source = 'github' if 'github' in used_sources else 'local'
    result = {
        'source': primary_source,
        'total': total_docs,
        'created': total_created,
        'updated': total_updated,
        'skipped': total_skipped,
        'auto_tagged': auto_tagged,
        'sources': source_reports,
        'items': all_items,
    }
    if primary_source == 'local':
        result['fallback_note'] = 'GitHub API 未直接读取成功，已自动从服务器本地仓库目录同步'

    log_event(
        category='api',
        event='GITHUB_SYNC',
        request_id=get_request_id() or '-',
        message=f'多源文章同步完成（来源: {primary_source}）：新增 {total_created} 篇，更新 {total_updated} 篇，跳过 {total_skipped} 篇，自动打标 {auto_tagged} 篇',
        meta={
            'user': username,
            'source': primary_source,
            'created': total_created,
            'updated': total_updated,
            'skipped': total_skipped,
            'auto_tagged': auto_tagged,
            'sources': source_reports,
        },
    )
    return result, 200


@sync_bp.route('/articles/sync-github', methods=['POST'])
@jwt_required
def sync_github_articles():
    """
    从配置的所有 GitHub 仓库/目录幂等同步 Markdown 文章到博客（需 JWT 鉴权）
    ---
    tags:
      - 文章管理
    security:
      - Bearer: []
    responses:
      200:
        description: 返回新增、更新、跳过篇数及各同步源明细
      401:
        description: 未登录或 Token 无效
    """
    user = get_current_user()
    result, status_code = run_article_sync(author_id=user.id, username=user.username, backfill_tags=True)
    return jsonify(result), status_code
