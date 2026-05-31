from flask import Blueprint, request, jsonify
from app import db
from app.models.tag import Tag
from app.utils.auth import jwt_required

tags_bp = Blueprint('tags', __name__)

@tags_bp.route('/tags', methods=['GET'])
def get_tags():
    """
    获取标签列表
    ---
    tags:
      - 标签
    responses:
      200:
        description: 标签列表
        schema:
          type: array
          items:
            type: object
            properties:
              id:
                type: integer
              name:
                type: string
              slug:
                type: string
    """
    tags = Tag.query.all()
    return jsonify([tag.to_dict() for tag in tags]), 200

@tags_bp.route('/tags', methods=['POST'])
@jwt_required
def create_tag():
    """
    创建标签
    ---
    tags:
      - 标签
    security:
      - Bearer: []
    parameters:
      - in: body
        name: body
        required: true
        schema:
          type: object
          required:
            - name
            - slug
          properties:
            name:
              type: string
              description: 标签名称
            slug:
              type: string
              description: 标签别名
    responses:
      201:
        description: 创建成功
      400:
        description: 参数错误
      401:
        description: 未授权
      409:
        description: 标签名或别名已存在
    """
    data = request.get_json()

    if not data:
        return jsonify({'error': 'Bad Request', 'message': 'No data provided'}), 400

    name = data.get('name')
    slug = data.get('slug')

    if not name or not slug:
        return jsonify({'error': 'Bad Request', 'message': 'Name and slug are required'}), 400

    if Tag.query.filter_by(name=name).first():
        return jsonify({'error': 'Conflict', 'message': 'Tag name already exists'}), 409

    if Tag.query.filter_by(slug=slug).first():
        return jsonify({'error': 'Conflict', 'message': 'Tag slug already exists'}), 409

    tag = Tag(name=name, slug=slug)
    db.session.add(tag)
    db.session.commit()

    return jsonify(tag.to_dict()), 201

@tags_bp.route('/tags/<int:tag_id>', methods=['DELETE'])
@jwt_required
def delete_tag(tag_id):
    """
    删除标签
    ---
    tags:
      - 标签
    security:
      - Bearer: []
    parameters:
      - name: tag_id
        in: path
        type: integer
        required: true
        description: 标签ID
    responses:
      200:
        description: 删除成功
      401:
        description: 未授权
      404:
        description: 标签不存在
    """
    tag = db.session.get(Tag, tag_id)

    if not tag:
        return jsonify({'error': 'Not Found', 'message': 'Tag not found'}), 404

    db.session.delete(tag)
    db.session.commit()

    return jsonify({'message': 'Tag deleted successfully'}), 200
