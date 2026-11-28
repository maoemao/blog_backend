import os
import uuid
from datetime import datetime
from flask import Blueprint, request, jsonify, current_app, send_from_directory
from app.utils.auth import jwt_required

upload_bp = Blueprint('upload', __name__)

ALLOWED_EXTENSIONS = {'png', 'jpg', 'jpeg', 'gif', 'webp'}


def allowed_file(filename):
    return '.' in filename and filename.rsplit('.', 1)[1].lower() in ALLOWED_EXTENSIONS


@upload_bp.route('/api/upload', methods=['POST'])
@jwt_required
def upload_image():
    """
    上传图片（需登录）
    ---
    tags:
      - 图片上传
    security:
      - Bearer: []
    consumes:
      - multipart/form-data
    parameters:
      - in: formData
        name: file
        type: file
        required: true
        description: 图片文件（支持 png/jpg/jpeg/gif/webp，最大 5MB）
    responses:
      201:
        description: 上传成功
      400:
        description: 文件缺失或格式不支持
      401:
        description: 未授权
    """
    if 'file' not in request.files:
        return jsonify({'error': 'Bad Request', 'message': 'No file provided'}), 400

    file = request.files['file']
    if not file or not file.filename:
        return jsonify({'error': 'Bad Request', 'message': 'Empty filename'}), 400

    if not allowed_file(file.filename):
        return jsonify({
            'error': 'Bad Request',
            'message': 'Only png, jpg, jpeg, gif, webp images are allowed'
        }), 400

    ext = file.filename.rsplit('.', 1)[1].lower()
    month_dir = datetime.utcnow().strftime('%Y%m')
    unique_name = f"{uuid.uuid4().hex[:16]}.{ext}"

    save_dir = os.path.join(current_app.config['UPLOAD_FOLDER'], month_dir)
    os.makedirs(save_dir, exist_ok=True)
    file.save(os.path.join(save_dir, unique_name))

    return jsonify({
        'url': f"/uploads/{month_dir}/{unique_name}",
        'filename': unique_name
    }), 201


@upload_bp.route('/uploads/<path:filename>', methods=['GET'])
def serve_uploaded_file(filename):
    # 本地开发兜底访问；生产环境由 Nginx 直接静态托管 /uploads/
    return send_from_directory(current_app.config['UPLOAD_FOLDER'], filename)
