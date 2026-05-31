# Personal Blog API Specification

## 1. Project Overview

**Project Name**: Personal Blog API
**Project Type**: RESTful API Backend
**Core Functionality**: A personal blog platform with user authentication, article management, categories, tags, and comments
**Target Users**: Blog owners who want to manage their own content

## 2. Technical Stack

- **Language**: Python 3.9+
- **Framework**: Flask
- **Database**: SQLite
- **ORM**: SQLAlchemy
- **Migrations**: Alembic
- **Authentication**: JWT (PyJWT)
- **Password Hashing**: bcrypt
- **Testing**: pytest
- **API Design**: RESTful

## 3. Data Models

### User
| Field | Type | Constraints |
|-------|------|-------------|
| id | Integer | Primary Key, Auto Increment |
| username | String(80) | Unique, Not Null |
| email | String(120) | Unique, Not Null |
| password_hash | String(255) | Not Null |
| created_at | DateTime | Not Null, Default: NOW |

### Article
| Field | Type | Constraints |
|-------|------|-------------|
| id | Integer | Primary Key, Auto Increment |
| title | String(200) | Not Null |
| content | Text | Not Null |
| author_id | Integer | Foreign Key (User.id), Not Null |
| category_id | Integer | Foreign Key (Category.id), Nullable |
| created_at | DateTime | Not Null, Default: NOW |
| updated_at | DateTime | Not Null, Default: NOW |

### Category
| Field | Type | Constraints |
|-------|------|-------------|
| id | Integer | Primary Key, Auto Increment |
| name | String(50) | Unique, Not Null |
| slug | String(50) | Unique, Not Null |

### Tag
| Field | Type | Constraints |
|-------|------|-------------|
| id | Integer | Primary Key, Auto Increment |
| name | String(50) | Unique, Not Null |
| slug | String(50) | Unique, Not Null |

### ArticleTag (Association Table)
| Field | Type | Constraints |
|-------|------|-------------|
| article_id | Integer | Foreign Key (Article.id) |
| tag_id | Integer | Foreign Key (Tag.id) |
| Primary Key | (article_id, tag_id) | |

### Comment
| Field | Type | Constraints |
|-------|------|-------------|
| id | Integer | Primary Key, Auto Increment |
| content | Text | Not Null |
| article_id | Integer | Foreign Key (Article.id), Not Null |
| author_name | String(80) | Not Null |
| created_at | DateTime | Not Null, Default: NOW |

## 4. API Endpoints

### Authentication

#### POST /api/auth/register
- **Description**: Register a new user
- **Public**: Yes
- **Request Body**:
  ```json
  {
    "username": "string",
    "email": "string",
    "password": "string"
  }
  ```
- **Response (201)**:
  ```json
  {
    "message": "User registered successfully",
    "user": {
      "id": 1,
      "username": "string",
      "email": "string"
    }
  }
  ```
- **Errors**: 400 (validation error), 409 (user exists)

#### POST /api/auth/login
- **Description**: Login user
- **Public**: Yes
- **Request Body**:
  ```json
  {
    "email": "string",
    "password": "string"
  }
  ```
- **Response (200)**:
  ```json
  {
    "access_token": "jwt_token_string",
    "user": {
      "id": 1,
      "username": "string",
      "email": "string"
    }
  }
  ```
- **Errors**: 401 (invalid credentials)

### Articles

#### GET /api/articles
- **Description**: List all articles (public)
- **Public**: Yes
- **Query Params**: `page`, `per_page`, `category`, `tag`
- **Response (200)**:
  ```json
  {
    "articles": [...],
    "total": 10,
    "page": 1,
    "per_page": 10
  }
  ```

#### GET /api/articles/{id}
- **Description**: Get single article by ID (public)
- **Public**: Yes
- **Response (200)**: Article object with comments
- **Errors**: 404 (not found)

#### POST /api/articles
- **Description**: Create new article
- **Public**: No (Requires JWT)
- **Request Body**:
  ```json
  {
    "title": "string",
    "content": "string",
    "category_id": 1,
    "tag_ids": [1, 2, 3]
  }
  ```
- **Response (201)**: Created article
- **Errors**: 401 (unauthorized), 400 (validation error)

#### PUT /api/articles/{id}
- **Description**: Update article
- **Public**: No (Requires JWT, must be author)
- **Request Body**: Same as POST
- **Response (200)**: Updated article
- **Errors**: 401 (unauthorized), 403 (forbidden), 404 (not found)

#### DELETE /api/articles/{id}
- **Description**: Delete article
- **Public**: No (Requires JWT, must be author)
- **Response (200)**:
  ```json
  {
    "message": "Article deleted successfully"
  }
  ```
- **Errors**: 401 (unauthorized), 403 (forbidden), 404 (not found)

### Categories

#### GET /api/categories
- **Description**: List all categories
- **Public**: Yes
- **Response (200)**: Array of categories

#### POST /api/categories
- **Description**: Create category
- **Public**: No (Requires JWT)
- **Request Body**:
  ```json
  {
    "name": "string",
    "slug": "string"
  }
  ```
- **Response (201)**: Created category

#### DELETE /api/categories/{id}
- **Description**: Delete category
- **Public**: No (Requires JWT)
- **Response (200)**: Success message
- **Errors**: 404 (not found), 400 (category has articles)

### Tags

#### GET /api/tags
- **Description**: List all tags
- **Public**: Yes
- **Response (200)**: Array of tags

#### POST /api/tags
- **Description**: Create tag
- **Public**: No (Requires JWT)
- **Request Body**:
  ```json
  {
    "name": "string",
    "slug": "string"
  }
  ```
- **Response (201)**: Created tag

#### DELETE /api/tags/{id}
- **Description**: Delete tag
- **Public**: No (Requires JWT)
- **Response (200)**: Success message

### Comments

#### GET /api/articles/{id}/comments
- **Description**: Get comments for an article
- **Public**: Yes
- **Response (200)**: Array of comments

#### POST /api/articles/{id}/comments
- **Description**: Add comment to article
- **Public**: Yes
- **Request Body**:
  ```json
  {
    "content": "string",
    "author_name": "string"
  }
  ```
- **Response (201)**: Created comment

#### DELETE /api/comments/{id}
- **Description**: Delete comment
- **Public**: No (Requires JWT)
- **Response (200)**: Success message
- **Errors**: 401 (unauthorized), 403 (forbidden)

## 5. Authentication & Authorization

- JWT tokens are used for authentication
- Token expiration: 24 hours
- Token must be sent in Authorization header: `Bearer <token>`
- Users can only modify their own articles
- Anyone can view articles, categories, tags, and comments
- Anyone can post comments

## 6. Project Structure

```
blog_backend/
├── app/
│   ├── __init__.py
│   ├── models/
│   │   ├── __init__.py
│   │   ├── user.py
│   │   ├── article.py
│   │   ├── category.py
│   │   ├── tag.py
│   │   └── comment.py
│   ├── routes/
│   │   ├── __init__.py
│   │   ├── auth.py
│   │   ├── articles.py
│   │   ├── categories.py
│   │   ├── tags.py
│   │   └── comments.py
│   ├── schemas/
│   │   ├── __init__.py
│   │   └── validators.py
│   └── utils/
│       ├── __init__.py
│       ├── auth.py
│       └── database.py
├── migrations/
├── tests/
│   ├── __init__.py
│   ├── conftest.py
│   ├── test_auth.py
│   ├── test_articles.py
│   └── test_comments.py
├── config.py
├── requirements.txt
├── run.py
└── SPEC.md
```

## 7. Error Response Format

All errors follow this format:
```json
{
  "error": "Error type",
  "message": "Detailed error message"
}
```

## 8. Acceptance Criteria

1. ✅ Users can register and login
2. ✅ JWT tokens are issued on successful login
3. ✅ Public users can view articles, categories, tags, and comments
4. ✅ Authenticated users can create, update, and delete their own articles
5. ✅ Authenticated users can manage categories and tags
6. ✅ Anyone can post comments on articles
7. ✅ Comments can be deleted by authenticated users
8. ✅ All endpoints follow RESTful conventions
9. ✅ Database migrations are handled by Alembic
10. ✅ Unit tests are written for core functionality
