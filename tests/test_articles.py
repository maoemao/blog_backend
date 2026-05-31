import pytest
from app import db
from app.models.article import Article
from app.models.user import User
from app.models.category import Category
from app.models.tag import Tag

def test_get_articles_empty(client):
    response = client.get('/api/articles')
    assert response.status_code == 200
    data = response.get_json()
    assert data['articles'] == []
    assert data['total'] == 0

def test_get_articles_with_data(client, app, auth_headers, sample_category, sample_tag):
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

    response = client.get('/api/articles')
    assert response.status_code == 200
    data = response.get_json()
    assert len(data['articles']) == 1
    assert data['articles'][0]['title'] == 'Test Article'
    assert data['total'] == 1

def test_get_single_article(client, app, auth_headers, sample_category, sample_tag):
    with app.app_context():
        article = Article(
            title='Test Article',
            content='This is a test article',
            author_id=1,
            category_id=sample_category
        )
        db.session.add(article)
        db.session.commit()
        article_id = article.id

    response = client.get(f'/api/articles/{article_id}')
    assert response.status_code == 200
    data = response.get_json()
    assert data['title'] == 'Test Article'
    assert data['content'] == 'This is a test article'
    assert 'comments' in data

def test_get_single_article_not_found(client):
    response = client.get('/api/articles/999')
    assert response.status_code == 404
    assert 'Article not found' in response.get_json()['message']

def test_create_article_without_auth(client):
    response = client.post('/api/articles', json={
        'title': 'New Article',
        'content': 'New content'
    })
    assert response.status_code == 401
    assert 'Token is missing' in response.get_json()['message']

def test_create_article_with_auth(client, auth_headers):
    response = client.post('/api/articles',
        json={
            'title': 'New Article',
            'content': 'New content'
        },
        headers=auth_headers
    )
    assert response.status_code == 201
    data = response.get_json()
    assert data['title'] == 'New Article'
    assert data['content'] == 'New content'

def test_create_article_missing_fields(client, auth_headers):
    response = client.post('/api/articles',
        json={'title': 'Only Title'},
        headers=auth_headers
    )
    assert response.status_code == 400
    assert 'Title and content are required' in response.get_json()['message']

def test_update_article_by_owner(client, auth_headers, sample_article):
    response = client.put('/api/articles/1',
        json={'title': 'Updated Title'},
        headers=auth_headers
    )
    assert response.status_code == 200
    data = response.get_json()
    assert data['title'] == 'Updated Title'

def test_update_article_not_owner(client, app):
    with app.app_context():
        user1 = User(username='owner', email='owner@example.com')
        user1.set_password('password123')
        db.session.add(user1)
        db.session.commit()
        user1_id = user1.id

        article = Article(title='Original', content='Content', author_id=user1_id)
        db.session.add(article)
        db.session.commit()
        article_id = article.id

    response = client.post('/api/auth/login', json={
        'email': 'owner@example.com',
        'password': 'password123'
    })
    owner_token = response.get_json()['access_token']
    owner_headers = {'Authorization': f'Bearer {owner_token}'}

    with app.app_context():
        user2 = User(username='otheruser', email='other@example.com')
        user2.set_password('password123')
        db.session.add(user2)
        db.session.commit()

    response = client.post('/api/auth/login', json={
        'email': 'other@example.com',
        'password': 'password123'
    })
    token = response.get_json()['access_token']
    other_headers = {'Authorization': f'Bearer {token}'}

    response = client.put(f'/api/articles/{article_id}',
        json={'title': 'Hacked Title'},
        headers=other_headers
    )
    assert response.status_code == 403
    assert 'You can only edit your own articles' in response.get_json()['message']

def test_delete_article_by_owner(client, auth_headers, sample_article):
    response = client.delete('/api/articles/1', headers=auth_headers)
    assert response.status_code == 200
    assert 'Article deleted successfully' in response.get_json()['message']

    response = client.get('/api/articles/1')
    assert response.status_code == 404

def test_delete_article_not_owner(client, app):
    with app.app_context():
        user1 = User(username='delowner', email='delowner@example.com')
        user1.set_password('password123')
        db.session.add(user1)
        db.session.commit()
        user1_id = user1.id

        article = Article(title='ToDelete', content='Content', author_id=user1_id)
        db.session.add(article)
        db.session.commit()
        article_id = article.id

    response = client.post('/api/auth/login', json={
        'email': 'delowner@example.com',
        'password': 'password123'
    })
    owner_token = response.get_json()['access_token']

    with app.app_context():
        user2 = User(username='deluser', email='deluser@example.com')
        user2.set_password('password123')
        db.session.add(user2)
        db.session.commit()

    response = client.post('/api/auth/login', json={
        'email': 'deluser@example.com',
        'password': 'password123'
    })
    token = response.get_json()['access_token']
    other_headers = {'Authorization': f'Bearer {token}'}

    response = client.delete(f'/api/articles/{article_id}', headers=other_headers)
    assert response.status_code == 403

def test_articles_pagination(client, app, auth_headers):
    with app.app_context():
        for i in range(15):
            article = Article(
                title=f'Article {i}',
                content=f'Content {i}',
                author_id=1
            )
            db.session.add(article)
        db.session.commit()

    response = client.get('/api/articles?page=1&per_page=5')
    data = response.get_json()
    assert len(data['articles']) == 5
    assert data['total'] == 15
    assert data['page'] == 1
    assert data['per_page'] == 5
    assert data['pages'] == 3
