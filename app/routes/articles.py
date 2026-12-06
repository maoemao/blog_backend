import os
import re
from flask import Blueprint, current_app, request, jsonify, g
from app import db
from app.agent.fts import delete_article_fts, upsert_article_fts
from app.agent.rag import delete_article_chunks, get_api_key, index_article
from app.models.article import Article
from app.utils.auto_tagger import extract_auto_tags
from app.models.article_sync import ArticleSyncRecord
from app.models.category import Category
from app.models.tag import Tag
from app.utils.auth import jwt_required, get_current_user

articles_bp = Blueprint('articles', __name__)

_CN_NUM = {'一': 1, '二': 2, '三': 3, '四': 4, '五': 5, '六': 6, '七': 7, '八': 8, '九': 9, '十': 10}


def _module_from_source_path(source_path: str, base_dir: str = 'docs/blog'):
    if not source_path:
        return None
    norm_path = source_path.replace('\\', '/').strip('/')
    norm_base = (base_dir or 'docs/blog').replace('\\', '/').strip('/')
    if norm_base and norm_path.startswith(norm_base + '/'):
        rel = norm_path[len(norm_base) + 1:]
        parts = [p for p in rel.split('/') if p]
        return parts[0] if len(parts) >= 2 else None
    return None


def _article_sort_key(article, source_path: str):
    if source_path:
        fname = os.path.basename(source_path)
        m = re.match(r'^(\d+)', fname)
        if m:
            return (0, int(m.group(1)), fname, article.id)
    title = article.title or ''
    m_num = re.match(r'^(\d+)', title)
    if m_num:
        return (1, int(m_num.group(1)), title, article.id)
    m_cn = re.search(r'[（(]([一二三四五六七八九十])[）)]', title)
    if m_cn and m_cn.group(1) in _CN_NUM:
        return (1, _CN_NUM[m_cn.group(1)], title, article.id)
    return (2, 9999, article.created_at.isoformat() if article.created_at else '', article.id)


@articles_bp.route('/articles/modules', methods=['GET'])
def get_article_modules():
    """
    按文件夹模块分组并返回模块内按序号排列的文章列表
    ---
    tags:
      - 文章
    responses:
      200:
        description: 模块列表及各模块内的有序文章
    """
    base_dir = current_app.config.get('GITHUB_SYNC_PATH', 'docs/blog')
    records = ArticleSyncRecord.query.all()
    path_by_article_id = {r.article_id: r.source_path for r in records}

    articles = Article.query.all()
    grouped = {}

    for art in articles:
        sp = path_by_article_id.get(art.id, '')
        mod_name = _module_from_source_path(sp, base_dir) or (art.category.name if art.category else '其他文章')
        grouped.setdefault(mod_name, []).append((art, sp))

    modules = []
    for mod_name, items in grouped.items():
        items.sort(key=lambda pair: _article_sort_key(pair[0], pair[1]))
        ordered_articles = []
        latest_updated = ''
        for idx, (art, sp) in enumerate(items, 1):
            d = art.to_dict(include_content=False)
            d['source_path'] = sp
            d['seq'] = idx
            ordered_articles.append(d)
            if d['updated_at'] > latest_updated:
                latest_updated = d['updated_at']

        modules.append({
            'name': mod_name,
            'count': len(ordered_articles),
            'updated_at': latest_updated,
            'articles': ordered_articles,
        })

    # 自己实践的主模块按篇数倒序排前面，「其他文章」与「AI 知识库」（非亲手实践的待读资料）排到最后
    bottom_order = {'其他文章': 1, 'AI 知识库': 2}
    modules.sort(key=lambda m: (bottom_order.get(m['name'], 0), -m['count'], m['name']))

    return jsonify({
        'total_modules': len(modules),
        'total_articles': len(articles),
        'modules': modules,
    }), 200

@articles_bp.route('/articles', methods=['GET'])
def get_articles():
    """
    获取文章列表
    ---
    tags:
      - 文章
    parameters:
      - name: page
        in: query
        type: integer
        default: 1
        description: 页码
      - name: per_page
        in: query
        type: integer
        default: 10
        description: 每页数量
      - name: category
        in: query
        type: integer
        description: 按分类ID筛选
      - name: tag
        in: query
        type: integer
        description: 按标签ID筛选
    responses:
      200:
        description: 文章列表
        schema:
          type: object
          properties:
            articles:
              type: array
              items:
                type: object
            total:
              type: integer
            page:
              type: integer
            per_page:
              type: integer
            pages:
              type: integer
    """
    page = request.args.get('page', 1, type=int)
    per_page = request.args.get('per_page', 10, type=int)
    category_id = request.args.get('category', type=int)
    tag_id = request.args.get('tag', type=int)

    query = Article.query

    if category_id:
        query = query.filter_by(category_id=category_id)

    if tag_id:
        query = query.filter(Article.tags.any(Tag.id == tag_id))

    query = query.order_by(Article.created_at.desc())
    pagination = query.paginate(page=page, per_page=per_page, error_out=False)

    return jsonify({
        'articles': [article.to_dict(include_content=False) for article in pagination.items],
        'total': pagination.total,
        'page': page,
        'per_page': per_page,
        'pages': pagination.pages
    }), 200

@articles_bp.route('/articles/<int:article_id>', methods=['GET'])
def get_article(article_id):
    """
    获取单篇文章
    ---
    tags:
      - 文章
    parameters:
      - name: article_id
        in: path
        type: integer
        required: true
        description: 文章ID
    responses:
      200:
        description: 文章详情
      404:
        description: 文章不存在
    """
    article = db.session.get(Article, article_id)
    if not article:
        return jsonify({'error': 'Not Found', 'message': 'Article not found'}), 404

    article_dict = article.to_dict()
    article_dict['comments'] = [comment.to_dict() for comment in article.comments]

    return jsonify(article_dict), 200

@articles_bp.route('/articles', methods=['POST'])
@jwt_required
def create_article():
    """
    创建文章
    ---
    tags:
      - 文章
    security:
      - Bearer: []
    parameters:
      - in: body
        name: body
        required: true
        schema:
          type: object
          required:
            - title
            - content
          properties:
            title:
              type: string
              description: 文章标题
            content:
              type: string
              description: 文章内容
            category_id:
              type: integer
              description: 分类ID
            tag_ids:
              type: array
              items:
                type: integer
              description: 标签ID列表
    responses:
      201:
        description: 创建成功
      400:
        description: 参数错误
      401:
        description: 未授权
    """
    current_user = get_current_user()
    data = request.get_json()

    if not data:
        return jsonify({'error': 'Bad Request', 'message': 'No data provided'}), 400

    title = data.get('title')
    content = data.get('content')
    category_id = data.get('category_id')
    tag_ids = data.get('tag_ids', [])

    if not title or not content:
        return jsonify({'error': 'Bad Request', 'message': 'Title and content are required'}), 400

    if category_id:
        category = db.session.get(Category, category_id)
        if not category:
            return jsonify({'error': 'Bad Request', 'message': 'Category not found'}), 400

    article = Article(
        title=title,
        content=content,
        author_id=current_user.id,
        category_id=category_id
    )

    if tag_ids:
        tags = Tag.query.filter(Tag.id.in_(tag_ids)).all()
        article.tags = tags
    else:
        from app.routes.sync import _get_or_create_tags
        cat_name = category.name if category_id and category else None
        auto_tag_names = extract_auto_tags(title, content, module_name=cat_name)
        if auto_tag_names:
            article.tags = _get_or_create_tags(auto_tag_names)

    db.session.add(article)
    db.session.commit()
    upsert_article_fts(article)

    if not current_app.config.get('TESTING') and get_api_key():
        try:
            index_article(article, api_key=get_api_key())
        except Exception:
            db.session.rollback()

    return jsonify(article.to_dict()), 201

@articles_bp.route('/articles/<int:article_id>', methods=['PUT'])
@jwt_required
def update_article(article_id):
    """
    更新文章
    ---
    tags:
      - 文章
    security:
      - Bearer: []
    parameters:
      - name: article_id
        in: path
        type: integer
        required: true
        description: 文章ID
      - in: body
        name: body
        required: true
        schema:
          type: object
          properties:
            title:
              type: string
              description: 文章标题
            content:
              type: string
              description: 文章内容
            category_id:
              type: integer
              description: 分类ID
            tag_ids:
              type: array
              items:
                type: integer
              description: 标签ID列表
    responses:
      200:
        description: 更新成功
      400:
        description: 参数错误
      401:
        description: 未授权
      403:
        description: 无权限修改他人文章
      404:
        description: 文章不存在
    """
    current_user = get_current_user()
    article = db.session.get(Article, article_id)

    if not article:
        return jsonify({'error': 'Not Found', 'message': 'Article not found'}), 404

    if article.author_id != current_user.id:
        return jsonify({'error': 'Forbidden', 'message': 'You can only edit your own articles'}), 403

    data = request.get_json()

    if not data:
        return jsonify({'error': 'Bad Request', 'message': 'No data provided'}), 400

    if 'title' in data:
        article.title = data['title']
    if 'content' in data:
        article.content = data['content']
    if 'category_id' in data:
        if data['category_id']:
            category = db.session.get(Category, data['category_id'])
            if not category:
                return jsonify({'error': 'Bad Request', 'message': 'Category not found'}), 400
        article.category_id = data['category_id']
    if 'tag_ids' in data:
        tags = Tag.query.filter(Tag.id.in_(data['tag_ids'])).all()
        article.tags = tags

    if not article.tags:
        from app.routes.sync import _get_or_create_tags
        cat_name = article.category.name if article.category else None
        auto_tag_names = extract_auto_tags(article.title, article.content, module_name=cat_name)
        if auto_tag_names:
            article.tags = _get_or_create_tags(auto_tag_names)

    db.session.commit()
    upsert_article_fts(article)

    if not current_app.config.get('TESTING') and get_api_key():
        try:
            index_article(article, api_key=get_api_key())
        except Exception:
            db.session.rollback()

    return jsonify(article.to_dict()), 200

@articles_bp.route('/articles/<int:article_id>', methods=['DELETE'])
@jwt_required
def delete_article(article_id):
    """
    删除文章
    ---
    tags:
      - 文章
    security:
      - Bearer: []
    parameters:
      - name: article_id
        in: path
        type: integer
        required: true
        description: 文章ID
    responses:
      200:
        description: 删除成功
      401:
        description: 未授权
      403:
        description: 无权限删除他人文章
      404:
        description: 文章不存在
    """
    current_user = get_current_user()
    article = db.session.get(Article, article_id)

    if not article:
        return jsonify({'error': 'Not Found', 'message': 'Article not found'}), 404

    if article.author_id != current_user.id:
        return jsonify({'error': 'Forbidden', 'message': 'You can only delete your own articles'}), 403

    delete_article_chunks(article.id)
    delete_article_fts(article.id)
    db.session.delete(article)
    db.session.commit()

    return jsonify({'message': 'Article deleted successfully'}), 200
