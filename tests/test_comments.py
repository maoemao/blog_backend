import pytest
from app import db
from app.models.comment import Comment

def test_get_comments_empty(client, sample_article):
    response = client.get('/api/articles/1/comments')
    assert response.status_code == 200
    assert response.get_json() == []

def test_get_comments_not_found(client):
    response = client.get('/api/articles/999/comments')
    assert response.status_code == 404
    assert 'Article not found' in response.get_json()['message']

def test_create_comment_success(client, sample_article):
    response = client.post('/api/articles/1/comments', json={
        'content': 'Great article!',
        'author_name': 'John Doe'
    })
    assert response.status_code == 201
    data = response.get_json()
    assert data['content'] == 'Great article!'
    assert data['author_name'] == 'John Doe'

def test_create_comment_missing_fields(client, sample_article):
    response = client.post('/api/articles/1/comments', json={
        'content': 'Only content'
    })
    assert response.status_code == 400
    assert 'Content and author_name are required' in response.get_json()['message']

def test_create_comment_article_not_found(client):
    response = client.post('/api/articles/999/comments', json={
        'content': 'Test comment',
        'author_name': 'Tester'
    })
    assert response.status_code == 404

def test_delete_comment_with_auth(client, app, sample_article):
    from app.models.user import User

    with app.app_context():
        comment = Comment(
            content='Test comment',
            author_name='Tester',
            article_id=1
        )
        db.session.add(comment)
        db.session.commit()
        comment_id = comment.id

    response = client.delete(f'/api/comments/{comment_id}', headers={'Authorization': 'Bearer invalid'})
    assert response.status_code == 401

    response = client.delete('/api/comments/999', headers={'Authorization': 'Bearer invalid'})
    assert response.status_code == 401

def test_get_comments_with_data(client, sample_article, app):
    with app.app_context():
        comment = Comment(
            content='First comment',
            author_name='Alice',
            article_id=1
        )
        db.session.add(comment)
        db.session.commit()

    response = client.get('/api/articles/1/comments')
    assert response.status_code == 200
    data = response.get_json()
    assert len(data) == 1
    assert data[0]['content'] == 'First comment'
