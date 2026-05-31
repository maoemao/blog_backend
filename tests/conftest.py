import pytest
from app import create_app, db
from config import TestConfig
from app.models.user import User
from app.models.article import Article
from app.models.category import Category
from app.models.tag import Tag
from app.models.comment import Comment

@pytest.fixture
def app():
    app = create_app(TestConfig)
    with app.app_context():
        db.create_all()
        yield app
        db.session.remove()
        db.drop_all()

@pytest.fixture
def client(app):
    return app.test_client()

@pytest.fixture
def runner(app):
    return app.test_cli_runner()

@pytest.fixture
def auth_headers(app, client):
    user = User(username='testuser', email='test@example.com')
    user.set_password('testpass123')
    db.session.add(user)
    db.session.commit()

    response = client.post('/api/auth/login', json={
        'email': 'test@example.com',
        'password': 'testpass123'
    })
    token = response.get_json()['access_token']

    return {'Authorization': f'Bearer {token}'}

@pytest.fixture
def sample_category(app):
    with app.app_context():
        category = Category(name='Tech', slug='tech')
        db.session.add(category)
        db.session.commit()
        return category.id

@pytest.fixture
def sample_tag(app):
    with app.app_context():
        tag = Tag(name='Python', slug='python')
        db.session.add(tag)
        db.session.commit()
        return tag.id

@pytest.fixture
def sample_article(app, auth_headers, sample_category, sample_tag):
    with app.app_context():
        article = Article(
            title='Test Article',
            content='This is a test article',
            author_id=1,
            category_id=sample_category
        )
        article.tags.append(db.session.get(Tag, sample_tag))
        db.session.add(article)
        db.session.commit()
        return article.id
