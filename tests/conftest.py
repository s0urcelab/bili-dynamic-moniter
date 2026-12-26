import hashlib

import pytest

from bdm import config, db
from bdm.api import create_app

ADMIN = '/api/admin/recommendations'
RUNS = '/api/analysis/runs'


@pytest.fixture
def storage(monkeypatch, tmp_path):
    db.close()
    monkeypatch.setattr(config, 'DB_PATH', str(tmp_path / 'test.db'))
    monkeypatch.setattr(config, 'MEDIA_ROOT', str(tmp_path))
    monkeypatch.setenv('REC_COVER_CACHE_DIR', str(tmp_path / 'covers'))
    monkeypatch.setenv('JWT_SECRET_KEY', 'test' * 12)
    monkeypatch.setenv('MANAGE_PASSWORD', 'test')
    monkeypatch.setattr(config, 'JWT_SECRET_KEY', 'test' * 12)
    monkeypatch.setattr(config, 'MANAGE_PASSWORD', 'test')
    monkeypatch.setattr(config, 'ANALYSIS_TOKEN_SHA256', hashlib.sha256(b'fixture').hexdigest())
    yield tmp_path
    db.close()


@pytest.fixture
def clients(storage):
    app = create_app()
    admin, worker = app.test_client(), app.test_client()
    worker.environ_base['HTTP_AUTHORIZATION'] = 'Bearer fixture'
    assert worker.get(ADMIN + '/inventory').status_code == 401
    assert admin.post('/api/auth/login', json={'password': 'test'}).status_code == 200
    assert admin.post(RUNS, json={}).status_code == 401
    return admin, worker
