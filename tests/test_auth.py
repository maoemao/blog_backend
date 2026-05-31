import pytest
from app import db
from app.models.user import User

def test_register_success(client):
    response = client.post('/api/auth/register', json={
        'username': 'newuser',
        'email': 'newuser@example.com',
        'password': 'password123'
    })
    assert response.status_code == 201
    data = response.get_json()
    assert data['message'] == 'User registered successfully'
    assert data['user']['username'] == 'newuser'
    assert data['user']['email'] == 'newuser@example.com'

def test_register_missing_fields(client):
    response = client.post('/api/auth/register', json={
        'username': 'newuser'
    })
    assert response.status_code == 400
    data = response.get_json()
    assert 'Username, email and password are required' in data['message']

def test_register_duplicate_username(client):
    User.query.filter_by(email='test1@example.com').delete()
    db.session.commit()

    user1 = User(username='duplicate', email='test1@example.com')
    user1.set_password('pass123')
    db.session.add(user1)
    db.session.commit()

    response = client.post('/api/auth/register', json={
        'username': 'duplicate',
        'email': 'test2@example.com',
        'password': 'password123'
    })
    assert response.status_code == 409
    assert 'Username already exists' in response.get_json()['message']

def test_register_duplicate_email(client):
    User.query.filter_by(username='uniqueuser').delete()
    db.session.commit()

    user1 = User(username='uniqueuser', email='unique@example.com')
    user1.set_password('pass123')
    db.session.add(user1)
    db.session.commit()

    response = client.post('/api/auth/register', json={
        'username': 'newuser2',
        'email': 'unique@example.com',
        'password': 'password123'
    })
    assert response.status_code == 409
    assert 'Email already exists' in response.get_json()['message']

def test_login_success(client):
    user = User(username='loginuser', email='login@example.com')
    user.set_password('password123')
    db.session.add(user)
    db.session.commit()

    response = client.post('/api/auth/login', json={
        'email': 'login@example.com',
        'password': 'password123'
    })
    assert response.status_code == 200
    data = response.get_json()
    assert 'access_token' in data
    assert data['user']['username'] == 'loginuser'

def test_login_invalid_credentials(client):
    response = client.post('/api/auth/login', json={
        'email': 'nonexistent@example.com',
        'password': 'wrongpassword'
    })
    assert response.status_code == 401
    assert 'Invalid credentials' in response.get_json()['message']

def test_login_missing_fields(client):
    response = client.post('/api/auth/login', json={
        'email': 'test@example.com'
    })
    assert response.status_code == 400
    assert 'Email and password are required' in response.get_json()['message']
