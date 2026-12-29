"""Documents privats: qui els pot baixar i com sap Commons de qui són."""
import secrets

import pytest

from test_packages import client_for, load_main

TOKEN = 'app-token'
SERVICE = {'Authorization': f'Bearer {TOKEN}'}


@pytest.fixture
def main(tmp_path, monkeypatch):
    module = load_main(tmp_path, monkeypatch)
    monkeypatch.setattr(module.config, 'EDUTICTAC_ID_APP_TOKEN', TOKEN)
    monkeypatch.setattr(module.config, 'DOCUMENTS_DIR', str(tmp_path / 'documents'))
    return module


def upload(main, monkeypatch, document_id):
    monkeypatch.setattr(secrets, 'token_urlsafe', lambda size: document_id)
    response = client_for(main, 'oidc:teacher-1').post(
        '/api/teacher/documents', content=b'text', headers={'X-Upload-Filename': 'full.txt'})
    assert response.json()['external_id'] == f'teacher-upload:{document_id}'


def test_commons_can_ask_who_owns_a_document(main, monkeypatch):
    upload(main, monkeypatch, 'Ab_Cd-Ef')
    service = client_for(main)
    response = service.get('/api/internal/documents/Ab_Cd-Ef', headers=SERVICE)
    assert response.status_code == 200
    assert response.json() == {'id': 'Ab_Cd-Ef', 'owner_uid': 'oidc:teacher-1'}
    assert service.get('/api/internal/documents/ab_cd-ef', headers=SERVICE).status_code == 404
    with main.get_conn() as conn:
        conn.execute('UPDATE resources SET active = 0')
    assert service.get('/api/internal/documents/Ab_Cd-Ef', headers=SERVICE).status_code == 404


def test_the_owner_is_only_revealed_to_the_service(main, monkeypatch):
    upload(main, monkeypatch, 'Ab_Cd-Ef')
    path = '/api/internal/documents/Ab_Cd-Ef'
    for uid in (None, 'oidc:teacher-1', 'oidc:teacher-2', 'student:ABC:1'):
        assert client_for(main, uid).get(path).status_code == 401
    assert client_for(main).get(path, headers={'Authorization': 'Bearer wrong'}).status_code == 401
    assert client_for(main).get('/api/internal/documents/missing').status_code == 401


def test_download_is_for_the_owner_or_the_service(main, monkeypatch):
    upload(main, monkeypatch, 'Ab_Cd-Ef')
    path = '/api/documents/Ab_Cd-Ef/download'
    assert client_for(main, 'oidc:teacher-1').get(path).content == b'text'
    assert client_for(main).get(path, headers=SERVICE).content == b'text'
    for uid in (None, 'oidc:teacher-2', 'student:ABC:1'):
        assert client_for(main, uid).get(path).status_code == 401
