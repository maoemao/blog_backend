from flask import Blueprint, request, jsonify, g
from app import db
from app.models.article import Article
from app.models.comment import Comment
from app.utils.auth import jwt_required, get_current_user

comments_bp = Blueprint('comments', __name__)

@comments_bp.route('/articles/<int:article_id>/comments', methods=['GET'])
def get_comments(article_id):
    """
    获取文章评论
    ---
    tags:
      - 评论
    parameters:
      - name: article_id
        in: path
        type: integer
        required: true
        description: 文章ID
    responses:
      200:
        description: 评论列表
        schema:
          type: array
          items:
            type: object
            properties:
              id:
                type: integer
              content:
                type: string
              article_id:
                type: integer
              author_name:
                type: string
              created_at:
                type: string
      404:
        description: 文章不存在
    """
    article = db.session.get(Article, article_id)
    if not article:
        return jsonify({'error': 'Not Found', 'message': 'Article not found'}), 404

    comments = Comment.query.filter_by(article_id=article_id).order_by(Comment.created_at.desc()).all()
    return jsonify([comment.to_dict() for comment in comments]), 200

@comments_bp.route('/articles/<int:article_id>/comments', methods=['POST'])
def create_comment(article_id):
    """
    添加评论
    ---
    tags:
      - 评论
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
          required:
            - content
            - author_name
          properties:
            content:
              type: string
              description: 评论内容
            author_name:
              type: string
              description: 评论者名称
    responses:
      201:
        description: 评论已添加
      400:
        description: 参数错误
      404:
        description: 文章不存在
    """
    article = db.session.get(Article, article_id)
    if not article:
        return jsonify({'error': 'Not Found', 'message': 'Article not found'}), 404

    data = request.get_json()

    if not data:
        return jsonify({'error': 'Bad Request', 'message': 'No data provided'}), 400

    content = data.get('content')
    author_name = data.get('author_name')

    if not content or not author_name:
        return jsonify({'error': 'Bad Request', 'message': 'Content and author_name are required'}), 400

    comment = Comment(
        content=content,
        author_name=author_name,
        article_id=article_id
    )

    db.session.add(comment)
    db.session.commit()

    return jsonify(comment.to_dict()), 201

@comments_bp.route('/comments/<int:comment_id>', methods=['DELETE'])
@jwt_required
def delete_comment(comment_id):
    """
    删除评论
    ---
    tags:
      - 评论
    security:
      - Bearer: []
    parameters:
      - name: comment_id
        in: path
        type: integer
        required: true
        description: 评论ID
    responses:
      200:
        description: 删除成功
      401:
        description: 未授权
      404:
        description: 评论不存在
    """
    comment = db.session.get(Comment, comment_id)

    if not comment:
        return jsonify({'error': 'Not Found', 'message': 'Comment not found'}), 404

    db.session.delete(comment)
    db.session.commit()

    return jsonify({'message': 'Comment deleted successfully'}), 200
