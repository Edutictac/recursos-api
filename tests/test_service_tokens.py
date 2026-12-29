"""Un testimoni de servei amb caràcters no ASCII es rebutja com qualsevol altre incorrecte."""
import pytest

from test_packages import client_for, load_main

APP, IMPORT, PLAY = 'app-token', 'import-token', 'play-token'


@pytest.fixture
def main(tmp_path, monkeypatch):
    module = load_main(tmp_path, monkeypatch)
    monkeypatch.setattr(module.config, 'EDUTICTAC_ID_APP_TOKEN', APP)
    monkeypatch.setattr(module.config, 'PLAY_INGEST_TOKEN', PLAY)
    monkeypatch.setattr(module.config, 'DOCUMENTS_DIR', str(tmp_path / 'documents'))
    monkeypatch.setattr(module, 'RESOURCES_IMPORT_TOKEN', IMPORT)
    return module


def routes(main):
    uploaded = client_for(main, 'oidc:teacher-1').post(
        '/api/teacher/documents', content=b'text', headers={'X-Upload-Filename': 'full.txt'})
    assert uploaded.status_code == 201
    document = uploaded.json()['external_id'].split(':', 1)[1]
    return {
        'import': ('POST', '/api/internal/import-catalog', IMPORT),
        'export': ('POST', '/api/internal/export-catalog', IMPORT),
        'play': ('GET', '/api/integrations/recursos/activities/Ab12Cd34', PLAY),
        'play-unpublish': ('POST', '/api/integrations/recursos/activities/Ab12Cd34/unpublish', PLAY),
        'download': ('GET', f'/api/documents/{document}/download', APP),
    }


@pytest.mark.parametrize('name', ['import', 'export', 'play', 'play-unpublish', 'download'])
@pytest.mark.parametrize('token', ['contrasenyà', 'ñ', '€'])
def test_non_ascii_token_is_rejected_like_a_wrong_one(main, name, token):
    method, path, _ = routes(main)[name]
    client = client_for(main)
    wrong = client.request(method, path, headers={'Authorization': 'Bearer wrong'})
    odd = client.request(method, path, headers={'Authorization': f'Bearer {token}'.encode()})
    assert wrong.status_code == 401
    assert (odd.status_code, odd.json()) == (wrong.status_code, wrong.json())


def test_each_route_still_accepts_only_its_own_token(main):
    client = client_for(main)
    expected = {'import': 400, 'export': 503, 'play': 404, 'play-unpublish': 404, 'download': 200}
    for name, (method, path, own) in routes(main).items():
        for token in (APP, IMPORT, PLAY):
            response = client.request(method, path, headers={'Authorization': f'Bearer {token}'}, json={} if method == 'POST' else None)
            assert response.status_code == (expected[name] if token == own else 401), (name, token)
