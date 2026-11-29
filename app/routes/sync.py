import base64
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
from app.models.article import Article
from app.models.article_sync import ArticleSyncRecord
from app.models.category import Category
from app.models.tag import Tag
from app.utils.auth import get_current_user, jwt_required
from app.utils.logger import log_event
from app.utils.middleware import get_request_id

sync_bp = Blueprint('sync', __name__)


class _IPv4HTTPSConnection(http.client.HTTPSConnection):
    """强制使用 IPv4 连接 GitHub API，避免部分 VPS IPv6 超时"""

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
    """当文档未在 Frontmatter 中指定 category 时，自动取 base_dir 下的一级子文件夹名作为分类"""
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


def _parse_markdown_doc(source_path: str, raw_text: str, base_dir: str = 'docs/blog'):
    """解析 Markdown 文档的可选 YAML Frontmatter、标题、分类（支持子目录自动映射）、标签与正文"""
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

    category_name = (meta.get('category') or '').strip() or _infer_category_from_path(source_path, base_dir=base_dir)
    tag_names = meta.get('tags') or []

    return {
        'title': title[:200],
        'content': body,
        'category_name': category_name,
        'tag_names': tag_names,
    }


def _github_api_get(path: str, token: str = ''):
    headers = {
        'User-Agent': 'blog-backend-sync',
        'Accept': 'application/vnd.github+json',
    }
    if token:
        headers['Authorization'] = f'Bearer {token}'

    conn = _IPv4HTTPSConnection('api.github.com', 443, timeout=20, context=ssl.create_default_context())
    try:
        conn.request('GET', path, headers=headers)
        resp = conn.getresponse()
        body = resp.read().decode('utf-8', errors='replace')
        if resp.status != 200:
            raise RuntimeError(f'GitHub API HTTP {resp.status}: {body[:200]}')
        return json.loads(body)
    finally:
        conn.close()


def fetch_markdown_from_github(repo: str, dir_path: str, branch: str, token: str = ''):
    """递归拉取 GitHub 指定目录下的所有 .md 文件，返回 [(source_path, raw_text), ...]"""
    docs = []

    def _walk(rel_path: str):
        encoded_path = urllib.parse.quote(rel_path.strip('/'))
        api_path = f'/repos/{repo}/contents/{encoded_path}?ref={urllib.parse.quote(branch)}'
        entries = _github_api_get(api_path, token=token)
        if isinstance(entries, dict):
            entries = [entries]
        for entry in entries:
            etype = entry.get('type')
            epath = entry.get('path', '')
            if etype == 'dir':
                _walk(epath)
            elif etype == 'file' and epath.lower().endswith(('.md', '.markdown')):
                file_obj = _github_api_get(
                    f'/repos/{repo}/contents/{urllib.parse.quote(epath)}?ref={urllib.parse.quote(branch)}',
                    token=token,
                )
                content_b64 = (file_obj.get('content') or '').replace('\n', '')
                raw_text = base64.b64decode(content_b64).decode('utf-8', errors='replace')
                docs.append((epath, raw_text))

    _walk(dir_path)
    docs.sort(key=lambda x: x[0])
    return docs


def fetch_markdown_from_local(local_dir: str, prefix_path: str = 'docs/blog'):
    """从本地目录读取 .md 文件（自动作为私有仓库无 Token 或 GitHub 网络异常时的回退方案）"""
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
                docs.append((source_path, f.read()))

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


@sync_bp.route('/articles/sync-github', methods=['POST'])
@jwt_required
def sync_github_articles():
    """
    从 GitHub 仓库（支持自动回退本地同步目录）幂等同步 Markdown 文章到博客（需 JWT 鉴权）
    ---
    tags:
      - 文章管理
    security:
      - Bearer: []
    responses:
      200:
        description: 返回新增、更新、跳过篇数及明细
      401:
        description: 未登录或 Token 无效
    """
    user = get_current_user()
    repo = (current_app.config.get('GITHUB_SYNC_REPO') or 'maoemao/blog_backend').strip()
    branch = (current_app.config.get('GITHUB_SYNC_BRANCH') or 'main').strip()
    dir_path = (current_app.config.get('GITHUB_SYNC_PATH') or 'docs/blog').strip()
    token = (current_app.config.get('GITHUB_TOKEN') or os.environ.get('GITHUB_TOKEN') or '').strip()
    local_dir = current_app.config.get('LOCAL_DOCS_DIR') or ''

    source = 'github'
    fallback_reason = None
    try:
        docs = fetch_markdown_from_github(repo, dir_path, branch, token=token)
    except Exception as exc:
        fallback_reason = str(exc)
        docs = fetch_markdown_from_local(local_dir, prefix_path=dir_path)
        if docs:
            source = 'local'
        else:
            log_event(
                category='api',
                event='GITHUB_SYNC_ERROR',
                level='ERROR',
                request_id=get_request_id() or '-',
                message=f'GitHub 同步失败且本地目录无可用文章：{fallback_reason[:160]}',
                meta={'repo': repo, 'path': dir_path, 'error': fallback_reason[:300]},
            )
            return jsonify({
                'error': 'Sync Failed',
                'message': f'拉取 GitHub 文章失败（且本地目录暂无 .md 文件）：{fallback_reason}',
            }), 502

    created = 0
    updated = 0
    skipped = 0
    items = []

    for source_path, raw_text in docs:
        parsed = _parse_markdown_doc(source_path, raw_text, base_dir=dir_path)
        hash_payload = json.dumps(parsed, ensure_ascii=False, sort_keys=True)
        content_hash = hashlib.sha256(hash_payload.encode('utf-8')).hexdigest()

        record = ArticleSyncRecord.query.filter_by(source_path=source_path).first()
        existing_article = db.session.get(Article, record.article_id) if record else None

        if record and existing_article:
            if record.content_hash == content_hash:
                skipped += 1
                items.append({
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
            if parsed['tag_names']:
                existing_article.tags = _get_or_create_tags(parsed['tag_names'])
            record.content_hash = content_hash
            record.synced_at = datetime.utcnow()
            updated += 1
            items.append({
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
                author_id=user.id,
                category_id=cat.id if cat else None,
            )
            if parsed['tag_names']:
                article.tags = _get_or_create_tags(parsed['tag_names'])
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
            created += 1
            items.append({
                'source_path': source_path,
                'title': article.title,
                'article_id': article.id,
                'action': 'created',
            })

    db.session.commit()

    result = {
        'source': source,
        'repo': repo,
        'branch': branch,
        'path': dir_path,
        'total': len(docs),
        'created': created,
        'updated': updated,
        'skipped': skipped,
        'items': items,
    }
    if fallback_reason:
        result['fallback_note'] = f'GitHub API 未直接读取成功，已自动从服务器本地仓库目录同步（原因: {fallback_reason[:120]}）'

    log_event(
        category='api',
        event='GITHUB_SYNC',
        request_id=get_request_id() or '-',
        message=f'文章同步完成（来源: {source}）：新增 {created} 篇，更新 {updated} 篇，跳过 {skipped} 篇',
        meta={
            'user': user.username,
            'source': source,
            'repo': repo,
            'path': dir_path,
            'created': created,
            'updated': updated,
            'skipped': skipped,
        },
    )

    return jsonify(result), 200
