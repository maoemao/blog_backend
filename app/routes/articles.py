from flask import Blueprint, request, jsonify, g
from app import db
from app.models.article import Article
from app.models.category import Category
from app.models.tag import Tag
from app.utils.auth import jwt_required, get_current_user

articles_bp = Blueprint('articles', __name__)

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
        'articles': [article.to_dict() for article in pagination.items],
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

    db.session.add(article)
    db.session.commit()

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

    db.session.commit()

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

    db.session.delete(article)
    db.session.commit()

    return jsonify({'message': 'Article deleted successfully'}), 200
