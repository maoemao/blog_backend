# 个人博客 API

<p align="center">
  <img src="./docs/images/blog-home.png" width="92%" alt="Tony's Blog 首页与专栏矩阵" />
</p>

基于 RESTful 规范的个人博客后端 API，支持用户认证、文章管理、分类标签和评论功能。

## 技术栈

- **框架**: Flask
- **数据库**: SQLite + SQLAlchemy ORM
- **数据库迁移**: Alembic
- **认证方式**: JWT (PyJWT)
- **密码加密**: bcrypt
- **API 文档**: Swagger (flasgger), Flask-CORS
- **中间件**: 请求日志、Request ID、响应时间
- **测试框架**: pytest

## 项目结构

```
blog_backend/
├── app/
│   ├── __init__.py          # Flask 应用工厂
│   ├── models/              # 数据模型
│   │   ├── user.py          # 用户模型
│   │   ├── article.py       # 文章模型
│   │   ├── category.py      # 分类模型
│   │   ├── tag.py           # 标签模型
│   │   └── comment.py       # 评论模型
│   ├── routes/              # API 路由
│   │   ├── auth.py          # 认证接口
│   │   ├── articles.py      # 文章增删改查
│   │   ├── categories.py    # 分类管理
│   │   ├── tags.py          # 标签管理
│   │   └── comments.py      # 评论接口
│   └── utils/               # 工具函数
│       ├── auth.py          # JWT 认证工具
│       ├── database.py      # 数据库工具
│       └── middleware.py    # 请求中间件
├── migrations/              # Alembic 数据库迁移
├── tests/                   # pytest 测试
├── venv/                    # Python 虚拟环境
├── config.py               # 配置文件
├── requirements.txt        # 依赖包
├── run.py                  # 应用入口
└── SPEC.md                 # API 规格说明
```

## 环境配置

### 创建虚拟环境

```bash
python3 -m venv venv
```

### 激活虚拟环境

```bash
# macOS / Linux
source venv/bin/activate

# Windows
venv\Scripts\activate
```

### 安装依赖

```bash
pip install -r requirements.txt
```

## 数据库初始化

初始化并运行数据库迁移：

```bash
alembic init migrations
alembic revision --autogenerate -m "Initial migration"
alembic upgrade head
```

或者直接运行应用，数据库表会自动创建。

## 运行应用

```bash
source venv/bin/activate
python run.py
```

API 将在 `http://localhost:5001` 可用。

## 运行测试

```bash
source venv/bin/activate
pytest tests/ -v
```

## 中间件功能

### 请求日志
每个请求都会记录详细日志，包括：
- Request ID（8位UUID）
- HTTP 方法和路径
- 客户端 IP 地址
- User-Agent 信息
- 响应状态码
- 请求处理耗时（毫秒）

### 响应头
所有响应都会包含以下自定义头：
- `X-Request-ID`: 请求唯一标识符
- `X-Response-Time`: 请求处理耗时

示例日志输出：
```
2026-05-31 10:30:00 - blog_api - INFO - [a1b2c3d4] GET /api/articles - IP: 127.0.0.1 - User-Agent: curl/7.68.0
2026-05-31 10:30:00 - blog_api - INFO - [a1b2c3d4] GET /api/articles - Status: 200 - Duration: 15.32ms
```

## API 文档

启动应用后，访问以下地址查看交互式 API 文档：

- **Swagger UI**: http://localhost:5001/api-docs/
- **API JSON**: http://localhost:5000/apispec.json

## API 接口

### 认证接口

| 方法 | 接口 | 说明 |
|------|------|------|
| POST | `/api/auth/register` | 用户注册 |
| POST | `/api/auth/login` | 用户登录获取 JWT |

### 文章接口

| 方法 | 接口 | 说明 | 需要认证 |
|------|------|------|----------|
| GET | `/api/articles` | 获取文章列表 | 否 |
| GET | `/api/articles/{id}` | 获取单篇文章 | 否 |
| POST | `/api/articles` | 创建文章 | 是 |
| PUT | `/api/articles/{id}` | 更新文章 | 是 |
| DELETE | `/api/articles/{id}` | 删除文章 | 是 |

### 分类接口

| 方法 | 接口 | 说明 | 需要认证 |
|------|------|------|----------|
| GET | `/api/categories` | 获取分类列表 | 否 |
| POST | `/api/categories` | 创建分类 | 是 |
| DELETE | `/api/categories/{id}` | 删除分类 | 是 |

### 标签接口

| 方法 | 接口 | 说明 | 需要认证 |
|------|------|------|----------|
| GET | `/api/tags` | 获取标签列表 | 否 |
| POST | `/api/tags` | 创建标签 | 是 |
| DELETE | `/api/tags/{id}` | 删除标签 | 是 |

### 评论接口

| 方法 | 接口 | 说明 | 需要认证 |
|------|------|------|----------|
| GET | `/api/articles/{id}/comments` | 获取文章评论 | 否 |
| POST | `/api/articles/{id}/comments` | 添加评论 | 否 |
| DELETE | `/api/comments/{id}` | 删除评论 | 是 |

## API 使用示例

### 注册用户

```bash
curl -X POST http://localhost:5000/api/auth/register \
  -H "Content-Type: application/json" \
  -d '{"username": "admin", "email": "admin@example.com", "password": "password123"}'
```

### 用户登录

```bash
curl -X POST http://localhost:5000/api/auth/login \
  -H "Content-Type: application/json" \
  -d '{"email": "admin@example.com", "password": "password123"}'
```

### 创建文章（需 JWT）

```bash
curl -X POST http://localhost:5000/api/articles \
  -H "Content-Type: application/json" \
  -H "Authorization: Bearer YOUR_JWT_TOKEN" \
  -d '{"title": "我的第一篇文章", "content": "你好世界！", "category_id": 1, "tag_ids": [1, 2]}'
```

### 获取文章列表

```bash
curl http://localhost:5000/api/articles
```

### 添加评论

```bash
curl -X POST http://localhost:5000/api/articles/1/comments \
  -H "Content-Type: application/json" \
  -d '{"content": "写得很好！", "author_name": "张三"}'
```

## 环境变量配置

- `SECRET_KEY`: Flask 密钥（默认：dev-secret-key）
- `DATABASE_URL`: SQLite 数据库路径（默认：sqlite:///blog.db）
- `JWT_SECRET_KEY`: JWT 密钥（默认：jwt-secret-key）
