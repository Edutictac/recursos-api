from test_packages import client_for, load_main


def test_teacher_link_is_public_and_owner_is_private(tmp_path, monkeypatch):
    main = load_main(tmp_path, monkeypatch)
    teacher = client_for(main, 'oidc:teacher-1')
    anonymous = client_for(main)
    payload = {'title': 'Una activitat', 'url': 'https://example.org/play', 'area': 'General'}
    assert anonymous.post('/api/teacher/links', json=payload).status_code == 401
    assert client_for(main, 'student:class:1').post('/api/teacher/links', json=payload).status_code == 401
    assert teacher.post('/api/teacher/links', json=payload).status_code == 201
    public = anonymous.get('/api/resources', params={'provider': 'teacher-link'}).json()
    assert public['total'] == 1
    assert public['items'][0]['play_url'] == payload['url']
    assert public['items'][0]['owned'] is False
    assert 'owner_uid' not in public['items'][0]['metadata_json']
    own = teacher.get('/api/resources', params={'provider': 'teacher-link'}).json()
    assert own['items'][0]['owned'] is True


def test_link_url_validation(tmp_path, monkeypatch):
    main = load_main(tmp_path, monkeypatch)
    teacher = client_for(main, 'oidc:teacher-1')
    for url in ['javascript:alert(1)', 'https://user:pass@example.org/', 'https://', 'https://example.org:invalid/']:
        assert teacher.post('/api/teacher/links', json={'title': 'Test', 'url': url}).status_code == 422


def _publish(teacher, **extra):
    payload = {'title': 'Una activitat', 'url': 'https://example.org/play', 'area': 'General', **extra}
    assert teacher.post('/api/teacher/links', json=payload).status_code == 201
    item = teacher.get('/api/resources', params={'provider': 'teacher-link'}).json()['items'][0]
    return item['external_id'].split(':', 1)[1]


def test_owner_edits_and_deletes_own_link(tmp_path, monkeypatch):
    main = load_main(tmp_path, monkeypatch)
    teacher = client_for(main, 'oidc:teacher-1')
    key = _publish(teacher)
    edit = {'title': 'Nou títol', 'notes': 'Per a 5é', 'url': 'https://example.org/nou', 'area': 'Matematicas', 'language': 'va'}
    assert teacher.patch(f'/api/teacher/resources/teacher-link/{key}', json=edit).status_code == 200
    item = client_for(main).get('/api/resources', params={'provider': 'teacher-link'}).json()['items'][0]
    assert (item['title'], item['description'], item['play_url'], item['subject'], item['language']) == (
        'Nou títol', 'Per a 5é', 'https://example.org/nou', 'Matematicas', ['va'])
    bad = {**edit, 'url': 'javascript:alert(1)'}
    assert teacher.patch(f'/api/teacher/resources/teacher-link/{key}', json=bad).status_code == 422
    assert teacher.delete(f'/api/teacher/resources/teacher-link/{key}').status_code == 204
    assert client_for(main).get('/api/resources', params={'provider': 'teacher-link'}).json()['total'] == 0
    assert teacher.delete(f'/api/teacher/resources/teacher-link/{key}').status_code == 404


def test_others_cannot_touch_a_link_but_admin_can(tmp_path, monkeypatch):
    main = load_main(tmp_path, monkeypatch)
    key = _publish(client_for(main, 'oidc:teacher-1'))
    other = client_for(main, 'oidc:teacher-2')
    edit = {'title': 'Canviat', 'url': 'https://example.org/x'}
    assert other.patch(f'/api/teacher/resources/teacher-link/{key}', json=edit).status_code == 403
    assert other.delete(f'/api/teacher/resources/teacher-link/{key}').status_code == 403
    assert client_for(main).delete(f'/api/teacher/resources/teacher-link/{key}').status_code == 401
    assert other.delete(f'/api/teacher/resources/eduhoot/{key}').status_code == 404
    admin = client_for(main)
    admin.cookies.set(main.SESSION_COOKIE, main.make_session('admin', True))
    assert admin.patch(f'/api/teacher/resources/teacher-link/{key}', json=edit).status_code == 200
    assert admin.delete(f'/api/teacher/resources/teacher-link/{key}').status_code == 204


def test_captured_thumbnail_is_applied_to_live_resources(tmp_path, monkeypatch):
    import json
    main = load_main(tmp_path, monkeypatch)
    teacher = client_for(main, 'oidc:teacher-1')
    key = _publish(teacher)
    anonymous = client_for(main)
    item = anonymous.get('/api/resources', params={'provider': 'teacher-link'}).json()['items'][0]
    assert item['thumbnail_url'] == ''
    thumb = '/api/game-thumb/' + 'a' * 32 + '.png'
    overrides = tmp_path / 'image-overrides.json'
    overrides.write_text(json.dumps({f'teacher-link:teacher-link:{key}': thumb, 'x:y': 'javascript:bad'}))
    item = anonymous.get('/api/resources', params={'provider': 'teacher-link'}).json()['items'][0]
    assert item['thumbnail_url'] == thumb


class _FakeResponse:
    def __init__(self, data, status=200):
        self.status_code, self._data = status, data

    def json(self):
        return self._data


def test_gemini_chat_is_rejected_and_app_gets_thumbnail(tmp_path, monkeypatch):
    main = load_main(tmp_path, monkeypatch)
    calls = []
    answers = {'https://share.gemini.google/chat1': {'ok': False, 'reason': 'not_resource'},
               'https://share.gemini.google/app1': {'ok': True, 'thumbnail': '/api/game-thumb/' + 'b' * 32 + '.png'}}

    def fake_post(url, json, timeout):
        calls.append(json)
        return _FakeResponse(answers[json['url']])
    monkeypatch.setattr(main.httpx, 'post', fake_post)
    teacher = client_for(main, 'oidc:teacher-1')
    rejected = teacher.post('/api/teacher/links', json={'title': 'Xat', 'url': 'https://share.gemini.google/chat1'})
    assert rejected.status_code == 422 and rejected.json()['detail'] == 'gemini_chat_not_resource'
    assert client_for(main).get('/api/resources', params={'provider': 'teacher-link'}).json()['total'] == 0
    assert teacher.post('/api/teacher/links', json={'title': 'App', 'url': 'https://share.gemini.google/app1'}).status_code == 201
    item = client_for(main).get('/api/resources', params={'provider': 'teacher-link'}).json()['items'][0]
    assert item['thumbnail_url'] == '/api/game-thumb/' + 'b' * 32 + '.png'
    key = item['external_id'].split(':', 1)[1]
    changed = teacher.patch(f'/api/teacher/resources/teacher-link/{key}',
                            json={'title': 'App', 'url': 'https://share.gemini.google/chat1'})
    assert changed.status_code == 422
    assert teacher.post('/api/teacher/links', json={'title': 'Web', 'url': 'https://example.org/joc'}).status_code == 201
    assert [c['url'] for c in calls] == ['https://share.gemini.google/chat1', 'https://share.gemini.google/app1',
                                          'https://share.gemini.google/chat1']


def test_link_is_published_when_checker_is_down(tmp_path, monkeypatch):
    main = load_main(tmp_path, monkeypatch)

    def down(*args, **kwargs):
        raise main.httpx.ConnectError('down')
    monkeypatch.setattr(main.httpx, 'post', down)
    teacher = client_for(main, 'oidc:teacher-1')
    assert teacher.post('/api/teacher/links', json={'title': 'App', 'url': 'https://share.gemini.google/x'}).status_code == 201
