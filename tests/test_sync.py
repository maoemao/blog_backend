from app.models.article import Article
from app.routes import sync as sync_routes


def test_sync_requires_auth(client):
    resp = client.post('/api/articles/sync-github')
    assert resp.status_code == 401


def test_sync_github_idempotent_create_skip_update(client, auth_headers, monkeypatch):
    sample_docs = [
        (
            'docs/blog/01-intro.md',
            '---\ntitle: Frontmatter 标题\ncategory: 全栈实战\ntags: [Flask, SSE]\n---\n这是正文第一版。',
        ),
        (
            'docs/blog/02-ops.md',
            '# 运维实战标题\n\n这是运维正文。',
        ),
    ]

    monkeypatch.setattr(
        sync_routes,
        'fetch_markdown_from_github',
        lambda repo, dir_path, branch, token='': list(sample_docs),
    )

    # 1. 首次同步：应新增 2 篇
    r1 = client.post('/api/articles/sync-github', headers=auth_headers)
    assert r1.status_code == 200
    d1 = r1.get_json()
    assert d1['source'] == 'github'
    assert d1['created'] == 2
    assert d1['updated'] == 0
    assert d1['skipped'] == 0
    assert Article.query.count() == 2

    art1 = Article.query.filter_by(title='Frontmatter 标题').first()
    assert art1 is not None
    assert art1.category.name == '全栈实战'
    assert sorted(t.name for t in art1.tags) == ['Flask', 'SSE']

    # 2. 第二次无改动同步：应全部跳过，不重复创建
    r2 = client.post('/api/articles/sync-github', headers=auth_headers)
    assert r2.status_code == 200
    d2 = r2.get_json()
    assert d2['created'] == 0
    assert d2['updated'] == 0
    assert d2['skipped'] == 2
    assert Article.query.count() == 2

    # 3. 修改其中 1 篇后第三次同步：应更新 1 篇、跳过 1 篇
    sample_docs[0] = (
        'docs/blog/01-intro.md',
        '---\ntitle: Frontmatter 标题（更新版）\ncategory: 全栈实战\ntags: [Flask, AG-UI]\n---\n这是正文第二版。',
    )
    r3 = client.post('/api/articles/sync-github', headers=auth_headers)
    assert r3.status_code == 200
    d3 = r3.get_json()
    assert d3['created'] == 0
    assert d3['updated'] == 1
    assert d3['skipped'] == 1
    assert Article.query.count() == 2
    assert Article.query.filter_by(title='Frontmatter 标题（更新版）').first() is not None


def test_sync_fallback_to_local_docs(client, auth_headers, app, tmp_path, monkeypatch):
    sub = tmp_path / 'AI聊天模块'
    sub.mkdir()
    (sub / 'hello.md').write_text('# 本地回退测试\n\n内容来自本地目录。', encoding='utf-8')
    app.config['LOCAL_DOCS_DIR'] = str(tmp_path)

    def fail_github(*args, **kwargs):
        raise RuntimeError('GitHub API HTTP 404: private repo')

    monkeypatch.setattr(sync_routes, 'fetch_markdown_from_github', fail_github)

    resp = client.post('/api/articles/sync-github', headers=auth_headers)
    assert resp.status_code == 200
    data = resp.get_json()
    assert data['source'] == 'local'
    assert data['created'] == 1
    assert 'fallback_note' in data

    art = Article.query.filter_by(title='本地回退测试').first()
    assert art is not None
    assert art.category is not None
    assert art.category.name == 'AI聊天模块'


def test_articles_modules_grouping_and_ordering(client, auth_headers, monkeypatch):
    # 故意乱序输入，验证 /api/articles/modules 能按文件夹分组并按 01 -> 02 -> 03 排序
    docs = [
        ('docs/blog/博客搭建/03-部署.md', '# 第三篇 部署'),
        ('docs/blog/AI聊天模块/02-技术.md', '# 第二篇 技术'),
        ('docs/blog/博客搭建/01-思路.md', '# 第一篇 思路'),
        ('docs/blog/AI聊天模块/01-运维.md', '# 第一篇 运维'),
        ('docs/blog/博客搭建/02-架构.md', '# 第二篇 架构'),
    ]
    monkeypatch.setattr(
        sync_routes,
        'fetch_markdown_from_github',
        lambda repo, dir_path, branch, token='': list(docs),
    )
    r_sync = client.post('/api/articles/sync-github', headers=auth_headers)
    assert r_sync.status_code == 200

    resp = client.get('/api/articles/modules')
    assert resp.status_code == 200
    data = resp.get_json()
    assert data['total_modules'] == 2
    assert data['total_articles'] == 5

    mods = {m['name']: m for m in data['modules']}
    assert [a['title'] for a in mods['博客搭建']['articles']] == [
        '第一篇 思路',
        '第二篇 架构',
        '第三篇 部署',
    ]
    assert [a['seq'] for a in mods['博客搭建']['articles']] == [1, 2, 3]
    assert [a['title'] for a in mods['AI聊天模块']['articles']] == [
        '第一篇 运维',
        '第二篇 技术',
    ]
