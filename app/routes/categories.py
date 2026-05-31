from flask import Blueprint, request, jsonify
from app import db
from app.models.category import Category
from app.models.article import Article
from app.utils.auth import jwt_required

categories_bp = Blueprint('categories', __name__)

@categories_bp.route('/categories', methods=['GET'])
def get_categories():
    """
    获取分类列表
    ---
    tags:
      - 分类
    responses:
      200:
        description: 分类列表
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
    categories = Category.query.all()
    return jsonify([category.to_dict() for category in categories]), 200

@categories_bp.route('/categories', methods=['POST'])
@jwt_required
def create_category():
    """
    创建分类
    ---
    tags:
      - 分类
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
              description: 分类名称
            slug:
              type: string
              description: 分类别名
    responses:
      201:
        description: 创建成功
      400:
        description: 参数错误
      401:
        description: 未授权
      409:
        description: 分类名或别名已存在
    """
    data = request.get_json()

    if not data:
        return jsonify({'error': 'Bad Request', 'message': 'No data provided'}), 400

    name = data.get('name')
    slug = data.get('slug')

    if not name or not slug:
        return jsonify({'error': 'Bad Request', 'message': 'Name and slug are required'}), 400

    if Category.query.filter_by(name=name).first():
        return jsonify({'error': 'Conflict', 'message': 'Category name already exists'}), 409

    if Category.query.filter_by(slug=slug).first():
        return jsonify({'error': 'Conflict', 'message': 'Category slug already exists'}), 409

    category = Category(name=name, slug=slug)
    db.session.add(category)
    db.session.commit()

    return jsonify(category.to_dict()), 201

@categories_bp.route('/categories/<int:category_id>', methods=['DELETE'])
@jwt_required
def delete_category(category_id):
    """
    删除分类
    ---
    tags:
      - 分类
    security:
      - Bearer: []
    parameters:
      - name: category_id
        in: path
        type: integer
        required: true
        description: 分类ID
    responses:
      200:
        description: 删除成功
      400:
        description: 分类下有文章，无法删除
      401:
        description: 未授权
      404:
        description: 分类不存在
    """
    category = db.session.get(Category, category_id)

    if not category:
        return jsonify({'error': 'Not Found', 'message': 'Category not found'}), 404

    if Article.query.filter_by(category_id=category_id).first():
        return jsonify({'error': 'Bad Request', 'message': 'Cannot delete category with articles'}), 400

    db.session.delete(category)
    db.session.commit()

    return jsonify({'message': 'Category deleted successfully'}), 200
