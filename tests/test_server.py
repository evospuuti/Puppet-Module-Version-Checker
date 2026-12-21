import json
import os
import re
import time
import threading
import pytest
from unittest.mock import patch, MagicMock
import server


@pytest.fixture(autouse=True)
def reset_versions_cache():
    """Reset the in-memory versions cache before each test."""
    server._versions_cache = None
    yield
    server._versions_cache = None


@pytest.fixture(autouse=True)
def reset_data_cache():
    """Reset the in-memory data cache before each test."""
    server.cache.clear()


@pytest.fixture(autouse=True)
def disable_rate_limiter():
    """In-Memory Rate-Limiter zählt über die Test-Suite hinweg und
    würde nach 30/60 Requests 429 liefern - für Tests deaktivieren."""
    server.limiter.enabled = False
    yield
    server.limiter.enabled = True


@pytest.fixture
def client():
    """Flask test client."""
    server.app.config['TESTING'] = True
    with server.app.test_client() as client:
        yield client


@pytest.fixture
def mock_versions():
    """Standard test versions."""
    return {
        "puppet_modules": {
            "puppetlabs-stdlib": "9.7.0"
        }
    }


def _forge_release(version=None, deprecated_at=None):
    """Antwort von /v3/releases?module=...&limit=1 (neueste Release)."""
    release = {'module': {'deprecated_at': deprecated_at}}
    if version is not None:
        release['version'] = version
    return {'results': [release]}


@pytest.fixture
def multi_module_versions():
    """Versions mit mehreren Modulen."""
    return {
        "puppet_modules": {
            "puppetlabs-stdlib": "9.7.0",
            "puppetlabs-apt": "11.1.0",
            "puppet-archive": "8.1.0",
        }
    }


# ============================================================================
# UNIT TESTS - load_versions
# ============================================================================

def test_load_versions_returns_dict():
    """versions.json wird korrekt geladen."""
    result = server.load_versions()
    assert isinstance(result, dict)
    assert 'puppet_modules' in result
    assert 'github_releases' in result


def test_load_versions_caches_result():
    """Zweiter Aufruf verwendet den In-Memory-Cache."""
    result1 = server.load_versions()
    result2 = server.load_versions()
    assert result1 is result2


def test_load_versions_file_not_found():
    """Gibt leere Defaults zurück wenn versions.json fehlt."""
    with patch('builtins.open', side_effect=FileNotFoundError):
        result = server.load_versions()
    assert result == {"puppet_modules": {}, "github_releases": {}}


def test_load_versions_invalid_json():
    """Gibt leere Defaults zurück bei ungültigem JSON."""
    with patch('builtins.open', side_effect=json.JSONDecodeError("err", "", 0)):
        result = server.load_versions()
    assert result == {"puppet_modules": {}, "github_releases": {}}


def test_load_versions_contains_puppet_modules():
    """versions.json enthält Puppet Module."""
    result = server.load_versions()
    modules = result.get('puppet_modules', {})
    assert len(modules) > 0





def test_load_versions_puppet_modules_have_versions():
    """Alle Puppet Module haben eine Versionsangabe (direkt oder als installed)."""
    result = server.load_versions()
    for name, entry in result.get('puppet_modules', {}).items():
        version, _ = server._split_module_entry(entry)
        assert isinstance(version, str), f"{name} hat keine String-Version"
        assert len(version) > 0, f"{name} hat leere Version"


def test_load_versions_constraints_are_valid():
    """Jede Deckelung in versions.json ist auswertbar und die installierte
    Version liegt im erlaubten Bereich."""
    for name, entry in server.load_versions()['puppet_modules'].items():
        version, cap = server._split_module_entry(entry)
        if cap is None:
            continue
        clauses = server._parse_constraint(cap['constraint'])
        assert clauses, f"{name}: constraint nicht auswertbar"
        assert server._satisfies(version, clauses), f"{name}: {version} außerhalb"
        assert cap['constrainedBy'], f"{name}: constrained_by fehlt"


def test_load_versions_meta_exists():
    """versions.json enthält _meta mit last_updated."""
    result = server.load_versions()
    assert '_meta' in result
    assert 'last_updated' in result['_meta']


def test_load_versions_contains_github_releases():
    """versions.json enthält GitHub-Releases."""
    result = server.load_versions()
    assert len(result.get('github_releases', {})) > 0


# ============================================================================
# UNIT TESTS - _fetch_single_module
# ============================================================================

def test_fetch_single_module_current():
    """Modul wird als 'current' erkannt wenn Versionen übereinstimmen."""
    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.json.return_value = _forge_release('9.7.0')

    with patch.object(server.requests.Session, 'get', return_value=mock_response):
        result = server._fetch_single_module('puppetlabs-stdlib', '9.7.0')

    assert result['status'] == 'current'
    assert result['forgeVersion'] == '9.7.0'
    assert result['deprecated'] is False


def test_fetch_single_module_outdated():
    """Modul wird als 'outdated' erkannt bei Versionsunterschied."""
    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.json.return_value = _forge_release('10.0.0')

    with patch.object(server.requests.Session, 'get', return_value=mock_response):
        result = server._fetch_single_module('puppetlabs-stdlib', '9.7.0')

    assert result['status'] == 'outdated'
    assert result['forgeVersion'] == '10.0.0'


def test_fetch_single_module_deprecated():
    """Deprecated-Status wird korrekt erkannt."""
    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.json.return_value = _forge_release('9.7.0', deprecated_at='2024-01-01')

    with patch.object(server.requests.Session, 'get', return_value=mock_response):
        result = server._fetch_single_module('old-module', '9.7.0')

    assert result['deprecated'] is True


def test_fetch_single_module_deprecated_and_outdated():
    """Deprecated + outdated: deprecated wird korrekt gesetzt."""
    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.json.return_value = _forge_release('10.0.0', deprecated_at='2024-01-01')

    with patch.object(server.requests.Session, 'get', return_value=mock_response):
        result = server._fetch_single_module('old-module', '9.0.0')

    assert result['deprecated'] is True
    assert result['status'] == 'outdated'


def test_fetch_single_module_timeout():
    """Timeout wird als Error-Status zurückgegeben."""
    with patch.object(server.requests.Session, 'get', side_effect=server.requests.Timeout):
        result = server._fetch_single_module('puppetlabs-stdlib', '9.7.0')

    assert result['status'] == 'error'
    assert result['error'] == 'Timeout'


def test_fetch_single_module_http_error():
    """HTTP-Fehler wird als Error-Status zurückgegeben."""
    mock_response = MagicMock()
    mock_response.status_code = 404

    with patch.object(server.requests.Session, 'get', return_value=mock_response):
        result = server._fetch_single_module('nonexistent-module', '1.0.0')

    assert result['status'] == 'error'
    assert 'HTTP 404' in result['error']


def test_fetch_single_module_http_500():
    """HTTP 500 wird als Error-Status zurückgegeben."""
    mock_response = MagicMock()
    mock_response.status_code = 500

    with patch.object(server.requests.Session, 'get', return_value=mock_response):
        result = server._fetch_single_module('test-module', '1.0.0')

    assert result['status'] == 'error'
    assert 'HTTP 500' in result['error']


def test_fetch_single_module_http_429():
    """HTTP 429 Too Many Requests wird als Error behandelt."""
    mock_response = MagicMock()
    mock_response.status_code = 429

    with patch.object(server.requests.Session, 'get', return_value=mock_response):
        result = server._fetch_single_module('test-module', '1.0.0')

    assert result['status'] == 'error'
    assert 'HTTP 429' in result['error']


def test_fetch_single_module_connection_error():
    """Verbindungsfehler wird korrekt behandelt."""
    with patch.object(server.requests.Session, 'get',
                      side_effect=server.requests.ConnectionError):
        result = server._fetch_single_module('puppetlabs-stdlib', '9.7.0')

    assert result['status'] == 'error'
    assert result['error'] == 'Verbindungsfehler'


def test_fetch_single_module_url_format():
    """Modul-URL wird korrekt formatiert (- zu /)."""
    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.json.return_value = _forge_release('1.0.0')

    with patch.object(server.requests.Session, 'get', return_value=mock_response):
        result = server._fetch_single_module('puppetlabs-stdlib', '1.0.0')

    assert result['url'] == 'https://forge.puppet.com/modules/puppetlabs/stdlib'


def test_fetch_single_module_preserves_name():
    """Modul-Name wird im Ergebnis beibehalten."""
    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.json.return_value = _forge_release('1.0.0')

    with patch.object(server.requests.Session, 'get', return_value=mock_response):
        result = server._fetch_single_module('puppet-archive', '8.1.0')

    assert result['name'] == 'puppet-archive'
    assert result['serverVersion'] == '8.1.0'


def test_fetch_single_module_not_found():
    """Unbekanntes Modul: Forge liefert 200 mit leerer Liste -> error."""
    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.json.return_value = {'results': []}

    with patch.object(server.requests.Session, 'get', return_value=mock_response):
        result = server._fetch_single_module('test-module', '1.0.0')

    assert result['status'] == 'error'
    assert result['error'] == 'Modul nicht gefunden'
    assert result['forgeVersion'] == 'N/A'


def test_fetch_single_module_uses_slim_releases_endpoint():
    """Forge-Abfrage nutzt /v3/releases mit limit=1 statt /v3/modules
    (der Modul-Endpoint liefert README/Changelog, ~330 KB pro Modul)."""
    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.json.return_value = _forge_release('9.7.0')

    with patch.object(server.requests.Session, 'get', return_value=mock_response) as get:
        server._fetch_single_module('puppetlabs-stdlib', '9.7.0')

    url = get.call_args.args[0]
    params = get.call_args.kwargs['params']
    assert url == 'https://forgeapi.puppet.com/v3/releases'
    assert params['module'] == 'puppetlabs-stdlib'
    assert params['limit'] == 1
    assert params['sort_by'] == 'version'
    for field in ('readme', 'changelog', 'reference'):
        assert field in params['exclude_fields'].split()


def test_fetch_single_module_missing_version_in_release():
    """Fehlende version in der Release führt zu unknown Status."""
    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.json.return_value = _forge_release()

    with patch.object(server.requests.Session, 'get', return_value=mock_response):
        result = server._fetch_single_module('test-module', '1.0.0')

    assert result['status'] == 'unknown'


def test_fetch_single_module_unexpected_exception():
    """Unerwartete Exception wird als Error behandelt."""
    with patch.object(server.requests.Session, 'get', side_effect=ValueError('unexpected')):
        result = server._fetch_single_module('test-module', '1.0.0')

    assert result['status'] == 'error'
    assert result['error'] == 'Unerwarteter Fehler'


def test_fetch_single_module_default_values():
    """Default-Werte sind korrekt gesetzt vor dem API-Aufruf."""
    with patch.object(server.requests.Session, 'get', side_effect=server.requests.Timeout):
        result = server._fetch_single_module('test-mod', '2.0.0')

    assert result['name'] == 'test-mod'
    assert result['serverVersion'] == '2.0.0'
    assert result['deprecated'] is False


# ============================================================================
# UNIT TESTS - _fetch_single_github_release
# ============================================================================

def _github_response(tag='v7.0.1', status=200):
    response = MagicMock()
    response.status_code = status
    response.json.return_value = {'tag_name': tag}
    return response


def test_github_release_uses_bearer_token(monkeypatch):
    """GITHUB_TOKEN wird als Bearer-Token mit fester API-Version gesendet."""
    monkeypatch.setenv('GITHUB_TOKEN', 'test-token')
    with patch.object(server.requests.Session, 'get',
                      return_value=_github_response()) as get:
        result = server._fetch_single_github_release('voxpupuli/puppetboard', '7.0.1')

    headers = get.call_args.kwargs['headers']
    assert headers['Authorization'] == 'Bearer test-token'
    assert headers['X-GitHub-Api-Version'] == '2022-11-28'
    assert result['status'] == 'current'


def test_github_release_without_token_sends_no_auth(monkeypatch):
    """Ohne GITHUB_TOKEN kein Authorization-Header."""
    monkeypatch.delenv('GITHUB_TOKEN', raising=False)
    with patch.object(server.requests.Session, 'get',
                      return_value=_github_response('v8.0.0')) as get:
        result = server._fetch_single_github_release('voxpupuli/puppetboard', '7.0.1')

    assert 'Authorization' not in get.call_args.kwargs['headers']
    assert result['status'] == 'outdated'
    assert result['forgeVersion'] == '8.0.0'


def test_github_release_rate_limited_is_error(monkeypatch):
    """HTTP 403 (Rate-Limit) wird als Fehler gemeldet."""
    monkeypatch.delenv('GITHUB_TOKEN', raising=False)
    with patch.object(server.requests.Session, 'get',
                      return_value=_github_response(status=403)):
        result = server._fetch_single_github_release('voxpupuli/puppetboard', '7.0.1')

    assert result['status'] == 'error'
    assert result['error'] == 'HTTP 403'


# ============================================================================
# UNIT TESTS - Connection Pooling (autoresearch-Pattern)
# ============================================================================

def test_get_http_session_returns_session():
    """_get_http_session gibt eine requests.Session zurück."""
    session = server._get_http_session()
    assert isinstance(session, server.requests.Session)
    assert session.headers.get('User-Agent') == 'Version-Checker/2.0'


def test_get_http_session_reuses_session():
    """Gleicher Thread bekommt die gleiche Session (Connection Pooling)."""
    session1 = server._get_http_session()
    session2 = server._get_http_session()
    assert session1 is session2


def test_get_http_session_has_retry_adapter():
    """Session hat HTTPAdapter mit Retry-Strategie."""
    session = server._get_http_session()
    adapter = session.get_adapter('https://example.com')
    assert isinstance(adapter, server.HTTPAdapter)
    assert adapter.max_retries.total == 1
    assert 503 in adapter.max_retries.status_forcelist


def test_get_http_session_ignores_retry_after():
    """Retry-After wird nicht befolgt: urllib3 würde sonst bis zu 6h
    schlafen und den Worker blockieren. 429 wird nicht wiederholt."""
    session = server._get_http_session()
    retry = session.get_adapter('https://example.com').max_retries
    assert retry.respect_retry_after_header is False
    assert 429 not in retry.status_forcelist


def test_get_http_session_retry_includes_500():
    """Retry umfasst HTTP 500."""
    session = server._get_http_session()
    adapter = session.get_adapter('https://example.com')
    assert 500 in adapter.max_retries.status_forcelist


def test_get_http_session_retry_includes_502():
    """Retry umfasst HTTP 502."""
    session = server._get_http_session()
    adapter = session.get_adapter('https://example.com')
    assert 502 in adapter.max_retries.status_forcelist


def test_get_http_session_retry_includes_504():
    """Retry umfasst HTTP 504."""
    session = server._get_http_session()
    adapter = session.get_adapter('https://example.com')
    assert 504 in adapter.max_retries.status_forcelist


def test_get_http_session_retry_only_get():
    """Retry nur für GET-Requests."""
    session = server._get_http_session()
    adapter = session.get_adapter('https://example.com')
    assert set(adapter.max_retries.allowed_methods) == {"GET"}


def test_get_http_session_has_http_adapter():
    """Session hat auch Adapter für http:// URLs."""
    session = server._get_http_session()
    adapter = session.get_adapter('http://example.com')
    assert isinstance(adapter, server.HTTPAdapter)


def test_get_http_session_pool_connections():
    """Session hat 20 Pool-Connections konfiguriert."""
    session = server._get_http_session()
    adapter = session.get_adapter('https://example.com')
    assert adapter._pool_connections == 20


def test_get_http_session_pool_maxsize():
    """Session hat Pool maxsize von 20."""
    session = server._get_http_session()
    adapter = session.get_adapter('https://example.com')
    assert adapter._pool_maxsize == 20


# ============================================================================
# UNIT TESTS - fetch_all_data (autoresearch-Pattern: paralleler Fetch)
# ============================================================================

def test_fetch_all_data_returns_modules(mock_versions):
    """fetch_all_data gibt die Module und den Abrufzeitpunkt zurück."""
    mock_module = MagicMock()
    mock_module.status_code = 200
    mock_module.json.return_value = _forge_release('9.7.0')

    with patch.object(server, 'load_versions', return_value=mock_versions), \
         patch.object(server.requests.Session, 'get', return_value=mock_module):
        result = server.fetch_all_data()

    assert set(result) == {'modules', 'fetched_at'}
    assert len(result['modules']) == 1
    assert result['modules'][0]['status'] == 'current'


def test_fetch_all_data_includes_github_releases():
    """GitHub-Releases landen zusammen mit den Forge-Modulen in 'modules'."""
    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.json.return_value = {**_forge_release('9.7.0'), 'tag_name': 'v7.0.1'}
    versions = {'puppet_modules': {'puppetlabs-stdlib': '9.7.0'},
                'github_releases': {'voxpupuli/puppetboard': '7.0.1'}}

    with patch.object(server, 'load_versions', return_value=versions), \
         patch.object(server.requests.Session, 'get', return_value=mock_response):
        result = server.fetch_all_data()

    by_name = {m['name']: m for m in result['modules']}
    assert by_name['puppetlabs-stdlib']['status'] == 'current'
    assert by_name['voxpupuli/puppetboard']['status'] == 'current'
    assert by_name['voxpupuli/puppetboard']['url'] == 'https://github.com/voxpupuli/puppetboard'


def test_fetch_all_data_empty_versions():
    """fetch_all_data mit leeren Quellen gibt eine leere Liste zurück."""
    with patch.object(server, 'load_versions', return_value={"puppet_modules": {}}):
        result = server.fetch_all_data()

    assert result['modules'] == []


def test_fetch_all_data_multiple_items(multi_module_versions):
    """fetch_all_data mit mehreren Modulen."""
    mock_response = MagicMock()
    mock_response.status_code = 200
    mock_response.json.return_value = _forge_release('1.0.0')

    with patch.object(server, 'load_versions', return_value=multi_module_versions), \
         patch.object(server.requests.Session, 'get', return_value=mock_response):
        result = server.fetch_all_data()

    assert len(result['modules']) == 3


def test_fetch_all_data_handles_mixed_errors():
    """fetch_all_data: Ein Fehler beeinflusst nicht die anderen."""
    mock_module = MagicMock()
    mock_module.status_code = 200
    mock_module.json.return_value = _forge_release('9.7.0')

    def side_effect(url, **kwargs):
        if 'forgeapi' in url:
            return mock_module
        raise server.requests.Timeout()

    versions = {'puppet_modules': {'puppetlabs-stdlib': '9.7.0'},
                'github_releases': {'voxpupuli/puppetboard': '7.0.1'}}
    with patch.object(server, 'load_versions', return_value=versions), \
         patch.object(server.requests.Session, 'get', side_effect=side_effect):
        result = server.fetch_all_data()

    by_name = {m['name']: m for m in result['modules']}
    assert by_name['puppetlabs-stdlib']['status'] == 'current'
    assert by_name['voxpupuli/puppetboard']['status'] == 'error'
    assert by_name['voxpupuli/puppetboard']['error'] == 'Timeout'


def test_fetch_all_data_sorted_by_name(multi_module_versions):
    """Module kommen nach Name sortiert, unabhängig von der Reihenfolge, in
    der die parallelen Checks fertig werden (stabiler ETag)."""
    delays = {'puppetlabs-stdlib': 0.0, 'puppetlabs-apt': 0.05, 'puppet-archive': 0.1}

    def fetch(name, version, cap=None):
        time.sleep(delays[name])
        return server._forge_result(name, version)

    with patch.object(server, 'load_versions', return_value=multi_module_versions), \
         patch.object(server, '_fetch_single_module', side_effect=fetch):
        result = server.fetch_all_data()

    names = [m['name'] for m in result['modules']]
    assert names == sorted(names)


# ============================================================================
# UNIT TESTS - Worker Pool Configuration
# ============================================================================

def test_max_workers_covers_all_http_checks():
    """Alle HTTP-Checks laufen in einer Welle (Worker >= Anzahl Checks)."""
    versions = server.load_versions()
    http_checks = (len(versions.get('puppet_modules', {}))
                   + len(versions.get('github_releases', {})))
    assert server._MAX_WORKERS >= http_checks


def test_fetch_all_data_deadline_marks_pending_as_timeout():
    """Checks, die das Gesamtbudget reißen, werden als Timeout gemeldet
    statt die Antwort zu blockieren."""
    release = threading.Event()

    def slow_module(name, version, cap=None):
        release.wait(5)
        return server._forge_result(name, version)

    fast = MagicMock()
    fast.status_code = 200
    fast.json.return_value = {'tag_name': 'v7.0.1'}
    versions = {'puppet_modules': {'slow-mod': '1.0.0'},
                'github_releases': {'voxpupuli/puppetboard': '7.0.1'}}

    try:
        with patch.object(server, 'load_versions', return_value=versions), \
             patch.object(server, '_fetch_single_module', side_effect=slow_module), \
             patch.object(server, '_FETCH_DEADLINE', 0.2), \
             patch.object(server.requests.Session, 'get', return_value=fast):
            start = time.monotonic()
            result = server.fetch_all_data()
            elapsed = time.monotonic() - start
    finally:
        release.set()

    assert elapsed < 2
    by_name = {m['name']: m for m in result['modules']}
    assert by_name['slow-mod']['status'] == 'error'
    assert by_name['slow-mod']['error'] == 'Timeout'
    assert by_name['slow-mod']['url'] == 'https://forge.puppet.com/modules/slow/mod'
    # Schnelle Checks sind trotzdem vollständig
    assert by_name['voxpupuli/puppetboard']['status'] == 'current'


def test_fetch_all_data_single_flight():
    """Parallele Requests bei leerem Cache lösen nur einen Fan-out aus."""
    calls = []
    gate = threading.Event()

    def slow_uncached():
        calls.append(1)
        gate.wait(2)
        return {'modules': [], 'fetched_at': 'x'}

    with patch.object(server, '_fetch_all_data_uncached', side_effect=slow_uncached):
        results = []
        threads = [threading.Thread(target=lambda: results.append(server.fetch_all_data()))
                   for _ in range(5)]
        for t in threads:
            t.start()
        time.sleep(0.1)
        gate.set()
        for t in threads:
            t.join(3)

    assert len(calls) == 1
    assert len(results) == 5


def test_cache_expires_after_ttl():
    """Nach Ablauf der TTL wird neu geladen."""
    c = server._SingleFlightCache(ttl=0)
    values = iter([1, 2])
    assert c.get_or_compute(lambda: next(values)) == 1
    assert c.get_or_compute(lambda: next(values)) == 2


def test_cache_does_not_store_exceptions():
    """Exception beim Laden wird nicht gecacht, der nächste Aufruf lädt neu."""
    c = server._SingleFlightCache(ttl=300)

    def boom():
        raise RuntimeError('upstream kaputt')

    with pytest.raises(RuntimeError):
        c.get_or_compute(boom)
    assert c.get_or_compute(lambda: 'ok') == 'ok'


# ============================================================================
# INTEGRATION TESTS - API ROUTES
# ============================================================================

def test_api_modules_returns_json(client):
    """GET /api/modules gibt JSON zurück."""
    with patch.object(server, 'fetch_all_data', return_value={'modules': []}):
        res = client.get('/api/modules')
    assert res.status_code == 200
    assert res.content_type == 'application/json'


def test_api_modules_returns_list(client):
    """GET /api/modules gibt eine Liste zurück."""
    with patch.object(server, 'fetch_all_data', return_value={'modules': []}):
        res = client.get('/api/modules')
    assert isinstance(res.get_json(), list)


def test_api_modules_with_data(client):
    """GET /api/modules gibt Modul-Daten zurück."""
    mock_data = [{'name': 'test', 'status': 'current', 'forgeVersion': '1.0.0',
                  'serverVersion': '1.0.0', 'deprecated': False,
                  'url': 'https://forge.puppet.com/modules/test'}]
    with patch.object(server, 'fetch_all_data', return_value={'modules': mock_data}):
        res = client.get('/api/modules')
    data = res.get_json()
    assert len(data) == 1
    assert data[0]['name'] == 'test'


def test_api_system_status_returns_all_fields(client):
    """GET /api/system_status enthält puppet und timestamp."""
    with patch.object(server, 'fetch_all_data',
                      return_value={'modules': [{'name': 'a', 'status': 'current'}]}):
        res = client.get('/api/system_status')

    data = res.get_json()
    assert set(data) == {'puppet', 'timestamp'}
    assert data['puppet']['status'] == 'OK'


def test_api_system_status_timestamp_format(client):
    """Timestamp hat Format YYYY-MM-DD HH:MM:SS."""
    with patch.object(server, 'fetch_all_data',
                      return_value={'modules': []}):
        res = client.get('/api/system_status')
    data = res.get_json()
    # Prüfe Format: "2026-03-14 12:00:00"
    assert len(data['timestamp']) == 19
    assert data['timestamp'][4] == '-'
    assert data['timestamp'][10] == ' '


def test_api_system_status_puppet_has_status_and_details(client):
    """Puppet-Status enthält status und details."""
    with patch.object(server, 'fetch_all_data',
                      return_value={'modules': []}):
        res = client.get('/api/system_status')
    data = res.get_json()
    assert 'status' in data['puppet']
    assert 'details' in data['puppet']


def test_api_system_status_detects_outdated(client):
    """System-Status erkennt outdated Module korrekt."""
    mock_data = {
        'modules': [
            {'status': 'current', 'deprecated': False},
            {'status': 'outdated', 'deprecated': False},
        ]
    }
    with patch.object(server, 'fetch_all_data', return_value=mock_data):
        res = client.get('/api/system_status')

    data = res.get_json()
    assert data['puppet']['status'] == 'Info'
    assert data['puppet']['details'] == '1 Update verfügbar'


def test_api_system_status_detects_multiple_outdated(client):
    """System-Status zeigt korrekte Anzahl outdated Module."""
    mock_data = {
        'modules': [
            {'status': 'outdated', 'deprecated': False},
            {'status': 'outdated', 'deprecated': False},
            {'status': 'outdated', 'deprecated': False},
        ]
    }
    with patch.object(server, 'fetch_all_data', return_value=mock_data):
        res = client.get('/api/system_status')

    data = res.get_json()
    assert '3 Updates' in data['puppet']['details']


def test_api_system_status_detects_deprecated(client):
    """System-Status priorisiert deprecated über outdated."""
    mock_data = {
        'modules': [
            {'status': 'outdated', 'deprecated': True},
            {'status': 'outdated', 'deprecated': False},
        ]
    }
    with patch.object(server, 'fetch_all_data', return_value=mock_data):
        res = client.get('/api/system_status')

    data = res.get_json()
    assert data['puppet']['status'] == 'Warnung'


def test_api_system_status_all_ok(client):
    """System-Status ist OK wenn alles aktuell."""
    mock_data = {
        'modules': [{'status': 'current', 'deprecated': False}]
    }
    with patch.object(server, 'fetch_all_data', return_value=mock_data):
        res = client.get('/api/system_status')

    data = res.get_json()
    assert data['puppet']['status'] == 'OK'


def test_api_system_status_error_handling(client):
    """System-Status gibt Error-Status bei Ausnahme zurück."""
    with patch.object(server, 'fetch_all_data', side_effect=Exception('test')):
        res = client.get('/api/system_status')

    # 500 statt 200: Edge und Browser sollen den Fehler nicht cachen
    assert res.status_code == 500
    assert 's-maxage' not in res.headers.get('Cache-Control', '')
    data = res.get_json()
    assert data['puppet']['status'] == 'Error'


def test_api_system_status_failed_checks_not_ok(client):
    """Fehlgeschlagene Checks werden nicht als 'Alle Module aktuell' gemeldet."""
    mock_data = {
        'modules': [
            {'status': 'current', 'deprecated': False},
            {'status': 'error', 'deprecated': False, 'error': 'HTTP 403'},
        ]
    }
    with patch.object(server, 'fetch_all_data', return_value=mock_data):
        res = client.get('/api/system_status')

    data = res.get_json()
    assert data['puppet']['status'] == 'Warnung'
    assert data['puppet']['details'] == '1 Check fehlgeschlagen'


def test_api_system_status_combines_details(client):
    """Deprecated, Fehler und Updates erscheinen gemeinsam in den Details."""
    mock_data = {
        'modules': [
            {'status': 'current', 'deprecated': True},
            {'status': 'error', 'deprecated': False},
            {'status': 'outdated', 'deprecated': False},
            {'status': 'outdated', 'deprecated': False},
        ]
    }
    with patch.object(server, 'fetch_all_data', return_value=mock_data):
        res = client.get('/api/system_status')

    data = res.get_json()
    assert data['puppet']['status'] == 'Warnung'
    assert data['puppet']['details'] == (
        '1 Modul deprecated, 1 Check fehlgeschlagen, 2 Updates verfügbar')


def test_api_versions_returns_json(client):
    """GET /api/versions gibt die versions.json-Daten zurück."""
    res = client.get('/api/versions')
    assert res.status_code == 200
    data = res.get_json()
    assert 'puppet_modules' in data
    assert 'github_releases' in data


def test_api_versions_contains_modules(client):
    """GET /api/versions enthält Puppet-Module."""
    res = client.get('/api/versions')
    data = res.get_json()
    assert len(data['puppet_modules']) > 0


def test_api_versions_contains_github_releases(client):
    """GET /api/versions enthält GitHub-Releases."""
    res = client.get('/api/versions')
    data = res.get_json()
    assert len(data['github_releases']) > 0


def test_api_modules_error_returns_500(client):
    """API gibt 500 zurück bei internem Fehler."""
    with patch.object(server, 'fetch_all_data', side_effect=Exception('test')):
        res = client.get('/api/modules')
    assert res.status_code == 500
    assert 'error' in res.get_json()


def test_api_modules_error_message(client):
    """Fehler-Response enthält deutsche Fehlermeldung."""
    with patch.object(server, 'fetch_all_data', side_effect=Exception('test')):
        res = client.get('/api/modules')
    data = res.get_json()
    assert 'Serverfehler' in data['error']


def test_api_modules_only_get_allowed(client):
    """POST auf /api/modules gibt 405 zurück."""
    with patch.object(server, 'fetch_all_data', return_value={'modules': []}):
        res = client.post('/api/modules')
    assert res.status_code == 405


# ============================================================================
# INTEGRATION TESTS - STATIC ROUTES
# ============================================================================

def test_serve_index(client):
    """GET / liefert index.html."""
    res = client.get('/')
    assert res.status_code == 200
    assert b'Version Tracker' in res.data


def test_serve_index_explicit(client):
    """GET /index.html liefert index.html."""
    res = client.get('/index.html')
    assert res.status_code == 200
    assert b'Version Tracker' in res.data


def test_serve_puppet_page(client):
    """GET /puppet.html liefert die Puppet-Seite."""
    res = client.get('/puppet.html')
    assert res.status_code == 200
    assert b'Puppet Module' in res.data


def test_serve_unknown_path_returns_404(client):
    """Unbekannte Pfade liefern 404 statt 200."""
    res = client.get('/nonexistent-page')
    assert res.status_code == 404


def test_serve_unknown_path_returns_html(client):
    """404 gibt dennoch HTML zurück (index.html als Fallback)."""
    res = client.get('/nonexistent-page')
    assert b'Version Tracker' in res.data


def test_serve_no_file_existence_oracle(client):
    """Pfade außerhalb von public/ liefern dieselbe 404-Antwort, egal ob
    die Datei existiert (server.py) oder nicht."""
    existing = client.get('/..%2fserver.py')
    missing = client.get('/..%2fdoes-not-exist.py')
    assert existing.status_code == missing.status_code == 404
    assert existing.data == missing.data
    assert b'import' not in existing.data


def test_serve_static_file_from_public():
    """Der Catch-all liefert weitere Dateien unter public/ aus."""
    with server.app.test_request_context():
        res = server.serve('styles/shared.css')
    assert res.status_code == 200
    res.close()


def test_serve_directory_returns_404(client):
    """Verzeichnisse unter public/ sind keine Dateien -> 404-Fallback."""
    res = client.get('/scripts')
    assert res.status_code == 404
    assert b'Version Tracker' in res.data


def test_favicon_returns_svg(client):
    """GET /favicon.ico gibt SVG zurück."""
    res = client.get('/favicon.ico')
    assert res.status_code == 200
    assert 'svg' in res.content_type


def test_favicon_contains_valid_svg(client):
    """Favicon enthält gültiges SVG-Markup."""
    res = client.get('/favicon.ico')
    assert b'<svg' in res.data
    assert b'</svg>' in res.data


def test_favicon_contains_v_letter(client):
    """Favicon enthält den Buchstaben V."""
    res = client.get('/favicon.ico')
    assert b'>V</text>' in res.data


def test_serve_css(client):
    """GET /styles/shared.css gibt CSS zurück."""
    res = client.get('/styles/shared.css')
    assert res.status_code == 200


def test_serve_js_shared(client):
    """GET /scripts/shared.js gibt JavaScript zurück."""
    res = client.get('/scripts/shared.js')
    assert res.status_code == 200


def test_serve_js_index(client):
    """GET /scripts/index.js gibt JavaScript zurück."""
    res = client.get('/scripts/index.js')
    assert res.status_code == 200


def test_serve_js_puppet(client):
    """GET /scripts/puppet.js gibt JavaScript zurück."""
    res = client.get('/scripts/puppet.js')
    assert res.status_code == 200


def test_serve_theme_init_js(client):
    """GET /scripts/theme-init.js gibt JavaScript zurück."""
    res = client.get('/scripts/theme-init.js')
    assert res.status_code == 200


# ============================================================================
# INTEGRATION TESTS - SECURITY HEADERS
# ============================================================================

def test_security_headers_present(client):
    """Alle Sicherheits-Header werden gesetzt."""
    res = client.get('/')
    assert res.headers.get('X-Content-Type-Options') == 'nosniff'
    assert res.headers.get('X-Frame-Options') == 'DENY'
    assert res.headers.get('Referrer-Policy') == 'strict-origin-when-cross-origin'
    assert 'Content-Security-Policy' in res.headers


def test_security_headers_on_api(client):
    """Sicherheits-Header auch auf API-Endpoints."""
    with patch.object(server, 'fetch_all_data', return_value={'modules': []}):
        res = client.get('/api/modules')
    assert res.headers.get('X-Content-Type-Options') == 'nosniff'
    assert res.headers.get('X-Frame-Options') == 'DENY'


def test_permissions_policy(client):
    """Permissions-Policy blockiert Kamera, Mikrofon, Geolocation."""
    res = client.get('/')
    pp = res.headers.get('Permissions-Policy', '')
    assert 'camera=()' in pp
    assert 'microphone=()' in pp
    assert 'geolocation=()' in pp


def test_csp_no_unsafe_inline(client):
    """CSP enthält kein unsafe-inline."""
    res = client.get('/')
    csp = res.headers.get('Content-Security-Policy', '')
    assert 'unsafe-inline' not in csp


def test_csp_contains_default_src(client):
    """CSP enthält default-src 'self'."""
    res = client.get('/')
    csp = res.headers.get('Content-Security-Policy', '')
    assert "default-src 'self'" in csp


def test_csp_contains_script_src(client):
    """CSP enthält script-src 'self'."""
    res = client.get('/')
    csp = res.headers.get('Content-Security-Policy', '')
    assert "script-src 'self'" in csp


def test_csp_contains_frame_ancestors_none(client):
    """CSP enthält frame-ancestors 'none'."""
    res = client.get('/')
    csp = res.headers.get('Content-Security-Policy', '')
    assert "frame-ancestors 'none'" in csp


def test_csp_restricts_non_fallback_directives(client):
    """base-uri/form-action fallen nicht auf default-src zurück und sind
    explizit gesperrt; Plugins (object-src) ebenso."""
    csp = client.get('/').headers.get('Content-Security-Policy', '')
    for directive in ("base-uri 'none'", "form-action 'none'", "object-src 'none'"):
        assert directive in csp


def test_cross_origin_isolation_headers(client):
    """COOP/CORP auf Seiten und API."""
    with patch.object(server, 'fetch_all_data', return_value={'modules': []}):
        for path in ('/', '/api/modules'):
            res = client.get(path)
            assert res.headers.get('Cross-Origin-Opener-Policy') == 'same-origin', path
            assert res.headers.get('Cross-Origin-Resource-Policy') == 'same-origin', path


def test_api_sends_no_cors_headers(client):
    """Fremde Origins bekommen keine CORS-Freigabe (App ist same-origin)."""
    with patch.object(server, 'fetch_all_data', return_value={'modules': []}):
        res = client.get('/api/modules', headers={'Origin': 'https://evil.example'})
    assert 'Access-Control-Allow-Origin' not in res.headers


def test_vercel_static_headers_match_flask():
    """Die in vercel.json für statische HTML-Seiten gesetzten Security-Header
    entsprechen denen aus Flask (sonst driftet die Prod-CSP ab)."""
    with open(os.path.join(os.path.dirname(server.__file__), 'vercel.json'),
              encoding='utf-8') as f:
        routes = json.load(f)['routes']
    html_routes = [r for r in routes if 'Content-Security-Policy' in r.get('headers', {})]
    assert len(html_routes) == 2
    for route in html_routes:
        for name, value in server._SECURITY_HEADERS.items():
            assert route['headers'].get(name) == value, (route['src'], name)


def test_api_responses_have_cdn_cache_headers(client):
    """API-Antworten tragen s-maxage fuer das Vercel-Edge-Caching."""
    with patch.object(server, 'fetch_all_data',
                      return_value={'modules': [{'name': 'a', 'status': 'current'}]}):
        res = client.get('/api/modules')
    cc = res.headers.get('Cache-Control', '')
    assert 's-maxage=300' in cc
    assert 'stale-while-revalidate' in cc


def test_api_error_responses_not_cdn_cached(client):
    """Fehlerantworten (500) werden nicht am Edge gecacht."""
    with patch.object(server, 'fetch_all_data', side_effect=Exception('x')):
        res = client.get('/api/modules')
    assert 's-maxage' not in res.headers.get('Cache-Control', '')


def test_static_files_have_cache_headers(client):
    """Statische Dateien haben Cache-Control Header."""
    res = client.get('/styles/shared.css')
    assert 'max-age' in res.headers.get('Cache-Control', '')


def test_js_files_have_cache_headers(client):
    """JS-Dateien haben Cache-Control Header."""
    res = client.get('/scripts/shared.js')
    assert 'max-age' in res.headers.get('Cache-Control', '')


def test_font_is_served_and_cached(client):
    """Die in CSS und HTML referenzierte Schrift kommt lokal und auf Vercel an."""
    font = '/fonts/atkinson-hyperlegible-next.woff2'
    res = client.get(font)
    assert res.status_code == 200
    assert res.data[:4] == b'wOF2'
    assert '86400' in res.headers.get('Cache-Control', '')

    assert font in client.get('/styles/shared.css').get_data(as_text=True)
    for page in ('/', '/puppet.html'):
        assert f'rel="preload" href="{font}"' in client.get(page).get_data(as_text=True)

    # Auf Vercel liefert Flask keine statischen Dateien: ohne Route -> 404
    with open('vercel.json', encoding='utf-8') as f:
        routes = json.load(f)['routes']
    route = next(r for r in routes if re.fullmatch(r['src'], font))
    path = re.sub(r'\$1', re.fullmatch(route['src'], font).group(1), route['dest'])
    assert os.path.isfile(path)
    assert '86400' in route['headers']['Cache-Control']


def test_pages_use_one_asset_version(client):
    """Alle Assets tragen dieselbe ?v=N, sonst mischen Browser alte und neue."""
    versions = set()
    for page in ('/', '/puppet.html'):
        html = client.get(page).get_data(as_text=True)
        assets = re.findall(r'"/(?:scripts|styles)/[^"]+"', html)
        assert any('/modules.js' in a for a in assets)
        versions.update(re.search(r'\?v=(\d+)"$', a).group(1) for a in assets)
    assert len(versions) == 1


def test_static_cache_is_one_day(client):
    """Statische Dateien cachen für 1 Tag (86400s)."""
    res = client.get('/styles/shared.css')
    assert '86400' in res.headers.get('Cache-Control', '')


def test_favicon_has_long_cache(client):
    """Favicon hat langen Cache-Header (1 Woche)."""
    res = client.get('/favicon.ico')
    assert '604800' in res.headers.get('Cache-Control', '')


def test_html_pages_no_explicit_cache(client):
    """HTML-Seiten haben keinen expliziten max-age Cache-Header."""
    res = client.get('/')
    cache = res.headers.get('Cache-Control', '')
    # HTML-Seiten sollten keinen langen Cache haben
    assert '86400' not in cache


# ============================================================================
# INTEGRATION TESTS - RESOURCE HINTS (autoresearch-Pattern)
# ============================================================================

def test_no_dns_prefetch_for_server_side_apis(client):
    """Kein DNS-Prefetch für forgeapi: den Host kontaktiert nur der Server,
    der Browser nie (CSP connect-src 'self') - der Lookup wäre verschwendet."""
    for page in ('/', '/puppet.html'):
        res = client.get(page)
        assert b'forgeapi.puppet.com' not in res.data


def test_index_has_page_prefetch(client):
    """Index-Seite enthält Prefetch für die Detail-Seite."""
    res = client.get('/')
    assert b'rel="prefetch" href="/puppet.html"' in res.data


# ============================================================================
# INTEGRATION TESTS - HTML CONTENT
# ============================================================================

def test_index_has_nav(client):
    """Index enthält Navigation."""
    res = client.get('/')
    assert b'nav' in res.data
    assert b'Dashboard' in res.data


def test_index_has_dashboard_stats(client):
    """Index enthält Dashboard-Stats."""
    res = client.get('/')
    assert b'puppetStatus' in res.data


def test_index_has_card_links(client):
    """Index enthält den Link zur Puppet-Seite."""
    res = client.get('/')
    assert b'puppet.html' in res.data


def test_avd_removed(client):
    """Der AVD-Teil ist vollständig entfernt: keine Links, keine Seite,
    kein Endpoint."""
    for path in ['/', '/puppet.html']:
        assert b'avd' not in client.get(path).data.lower(), path
    assert client.get('/avd.html').status_code == 404
    assert client.get('/scripts/avd.js').status_code == 404
    assert client.get('/api/avd-components').status_code == 404


def test_puppet_has_filter(client):
    """Puppet-Seite hat Filter-Input."""
    res = client.get('/puppet.html')
    assert b'filter' in res.data


def test_puppet_has_refresh_button(client):
    """Puppet-Seite hat Aktualisieren-Button."""
    res = client.get('/puppet.html')
    assert b'refreshBtn' in res.data


def test_puppet_has_sortable_headers(client):
    """Puppet-Seite hat sortierbare Tabellen-Header."""
    res = client.get('/puppet.html')
    assert b'sortable' in res.data


def test_all_pages_have_theme_toggle(client):
    """Alle Seiten haben Theme-Toggle Button."""
    for path in ['/', '/puppet.html']:
        res = client.get(path)
        assert b'themeToggle' in res.data, f"{path} hat keinen Theme-Toggle"


def test_all_pages_have_viewport_meta(client):
    """Alle Seiten haben Viewport-Meta-Tag."""
    for path in ['/', '/puppet.html']:
        res = client.get(path)
        assert b'viewport' in res.data, f"{path} hat kein Viewport-Meta"


def test_all_pages_load_shared_js(client):
    """Alle Seiten laden shared.js."""
    for path in ['/', '/puppet.html']:
        res = client.get(path)
        assert b'shared.js' in res.data, f"{path} lädt nicht shared.js"


def test_all_pages_load_shared_css(client):
    """Alle Seiten laden shared.css."""
    for path in ['/', '/puppet.html']:
        res = client.get(path)
        assert b'shared.css' in res.data, f"{path} lädt nicht shared.css"


def test_all_pages_load_theme_init(client):
    """Alle Seiten laden theme-init.js."""
    for path in ['/', '/puppet.html']:
        res = client.get(path)
        assert b'theme-init.js' in res.data, f"{path} lädt nicht theme-init.js"


# ============================================================================
# UNIT TESTS - KNOWN PAGES
# ============================================================================

def test_known_pages_set():
    """_KNOWN_PAGES enthält alle erwarteten Seiten."""
    assert '' in server._KNOWN_PAGES
    assert 'index.html' in server._KNOWN_PAGES
    assert 'puppet.html' in server._KNOWN_PAGES
    assert 'avd.html' not in server._KNOWN_PAGES


def test_known_pages_count():
    """_KNOWN_PAGES hat genau 3 Einträge."""
    assert len(server._KNOWN_PAGES) == 3



# ============================================================================
# INTEGRATION TESTS - ETAG / CONDITIONAL GET / JSON-ENCODING
# ============================================================================

def test_api_responses_have_etag(client):
    """API-Antworten tragen einen ETag für Conditional GETs."""
    with patch.object(server, 'fetch_all_data', return_value={'modules': []}):
        res = client.get('/api/modules')
    assert res.headers.get('ETag')


def test_api_conditional_request_returns_304(client):
    """Passender If-None-Match liefert 304 ohne Body."""
    with patch.object(server, 'fetch_all_data', return_value={'modules': [{'name': 'x'}]}):
        first = client.get('/api/modules')
        etag = first.headers['ETag']
        second = client.get('/api/modules', headers={'If-None-Match': etag})
    assert first.status_code == 200
    assert second.status_code == 304
    assert second.data == b''


def test_api_conditional_request_stale_etag_returns_200(client):
    """Nicht passender If-None-Match liefert die volle Antwort."""
    with patch.object(server, 'fetch_all_data', return_value={'modules': [{'name': 'x'}]}):
        res = client.get('/api/modules', headers={'If-None-Match': '"veraltet"'})
    assert res.status_code == 200
    assert res.get_json() == [{'name': 'x'}]


def test_api_error_responses_have_no_etag(client):
    """Fehlerantworten (500) bekommen keinen ETag."""
    with patch.object(server, 'fetch_all_data', side_effect=Exception('x')):
        res = client.get('/api/modules')
    assert res.status_code == 500
    assert 'ETag' not in res.headers


def test_api_json_is_compact_utf8(client):
    """JSON ist kompakt und liefert Umlaute als UTF-8 statt \\uXXXX."""
    with patch.object(server, 'fetch_all_data', return_value={'modules': [{'name': 'Prüfung'}]}):
        res = client.get('/api/modules')
    assert res.data.strip() == '[{"name":"Prüfung"}]'.encode('utf-8')
    assert b'\\u00fc' not in res.data


def test_system_status_timestamp_is_fetch_time(client):
    """Der Timestamp im System-Status ist der (gecachte) Abrufzeitpunkt."""
    all_data = {'modules': [], 'fetched_at': '2026-01-02 03:04:05'}
    with patch.object(server, 'fetch_all_data', return_value=all_data):
        res = client.get('/api/system_status')
    assert res.get_json()['timestamp'] == '2026-01-02 03:04:05'


def test_system_status_etag_stable_while_cached(client):
    """Bei gecachten Daten bleibt der ETag von /api/system_status gleich."""
    all_data = {'modules': [], 'fetched_at': '2026-01-02 03:04:05'}
    with patch.object(server, 'fetch_all_data', return_value=all_data):
        a = client.get('/api/system_status')
        b = client.get('/api/system_status')
    assert a.headers['ETag'] == b.headers['ETag']


def test_fetch_all_data_includes_fetched_at(mock_versions):
    """fetch_all_data liefert den Abrufzeitpunkt mit."""
    with patch.object(server, 'load_versions', return_value=mock_versions), \
         patch.object(server, '_fetch_single_module', return_value={'name': 'm'}):
        result = server.fetch_all_data()
    assert 'fetched_at' in result
    time.strptime(result['fetched_at'], "%Y-%m-%d %H:%M:%S")


# ============================================================================
# INTEGRATION TESTS - HTML: LADEREIHENFOLGE & ACCESSIBILITY
# ============================================================================

def test_theme_init_loads_before_stylesheet(client):
    """theme-init.js steht vor dem Stylesheet, damit es nicht auf das CSS wartet."""
    for path in ['/', '/puppet.html']:
        html = client.get(path).data
        assert html.index(b'theme-init.js') < html.index(b'shared.css'), path


def test_nav_toggle_is_accessible(client):
    """Mobile-Menü-Button hat aria-expanded und aria-controls."""
    for path in ['/', '/puppet.html']:
        html = client.get(path).data
        assert b'aria-expanded="false"' in html, path
        assert b'aria-controls="navLinks"' in html, path
        assert b'id="navLinks"' in html, path


def test_pages_have_skip_link_and_main_id(client):
    """Skip-Link zeigt auf den main-Bereich."""
    for path in ['/', '/puppet.html']:
        html = client.get(path).data
        assert b'class="skip-link"' in html, path
        assert b'id="main"' in html, path


def test_active_nav_link_has_aria_current(client):
    """Die aktive Seite ist per aria-current markiert."""
    for path in ['/', '/puppet.html']:
        html = client.get(path).data
        assert html.count(b'aria-current="page"') == 1, path


def test_puppet_sortable_headers_are_keyboard_focusable(client):
    """Sortierbare Spalten sind per Tab erreichbar."""
    html = client.get('/puppet.html').data
    assert html.count(b'class="sortable"') == 4
    assert html.count(b'tabindex="0"') == 4


def test_puppet_filter_has_label(client):
    """Filter-Input ist per aria-label beschriftet."""
    html = client.get('/puppet.html').data
    assert b'aria-label="Module filtern"' in html


# ============================================================================
# UNIT TESTS - ProxyFix / Rate-Limit-Key
# ============================================================================

def _remote_addr_app(env):
    """Mini-App, die die vom Rate-Limiter genutzte Client-IP zurückgibt."""
    from flask import Flask
    from flask_limiter.util import get_remote_address
    mini = Flask(__name__)
    mini.wsgi_app = server._trust_proxy_headers(mini.wsgi_app, env)
    mini.add_url_rule('/ip', 'ip', get_remote_address)
    return mini.test_client()


def test_proxy_fix_active_on_vercel():
    """Auf Vercel (VERCEL=1) wird genau ein Proxy-Hop vertraut."""
    wrapped = server._trust_proxy_headers(server.app.wsgi_app, {'VERCEL': '1'})
    assert isinstance(wrapped, server.ProxyFix)
    assert wrapped.x_for == 1
    assert wrapped.x_proto == 1


def test_proxy_fix_inactive_without_vercel():
    """Ohne VERCEL bleibt die WSGI-App unverändert."""
    original = object()
    assert server._trust_proxy_headers(original, {}) is original
    assert server._trust_proxy_headers(original, {'VERCEL': ''}) is original


def test_vercel_uses_forwarded_client_ip():
    """Auf Vercel ist X-Forwarded-For der Rate-Limit-Key (nicht die Proxy-IP)."""
    resp = _remote_addr_app({'VERCEL': '1'}).get(
        '/ip', headers={'X-Forwarded-For': '203.0.113.7'})
    assert resp.get_data(as_text=True) == '203.0.113.7'


def test_local_ignores_forwarded_for():
    """Ohne Proxy wird ein gefälschter X-Forwarded-For ignoriert."""
    resp = _remote_addr_app({}).get(
        '/ip', headers={'X-Forwarded-For': '203.0.113.7'})
    assert resp.get_data(as_text=True) == '127.0.0.1'


@pytest.mark.skipif(bool(os.environ.get('VERCEL')),
                    reason='Test-Umgebung läuft mit VERCEL gesetzt')
def test_rate_limit_not_bypassable_with_fake_forwarded_for(client):
    """Lokal bringt eine neue Fake-IP pro Request kein frisches Limit."""
    server.limiter.enabled = True
    server.limiter.reset()
    try:
        with patch('server.load_versions', return_value={}):
            codes = [
                client.get('/api/versions',
                           headers={'X-Forwarded-For': f'198.51.100.{i}'}
                           ).status_code
                for i in range(31)
            ]
    finally:
        server.limiter.reset()
        server.limiter.enabled = False
    assert codes[:30] == [200] * 30
    assert codes[30] == 429


# ============================================================================
# UNIT TESTS - Abhängigkeiten
# ============================================================================

def _requirements_pins():
    path = os.path.join(os.path.dirname(server.__file__), 'requirements.txt')
    pins = {}
    with open(path, encoding='utf-8') as f:
        for line in f:
            line = line.split('#', 1)[0].strip()
            if line:
                name, _, version = line.partition('==')
                pins[name.strip().lower().replace('_', '-')] = version.strip()
    return pins


def test_requirements_are_pinned_exactly():
    """Jede Abhängigkeit ist mit == auf eine Version festgelegt."""
    pins = _requirements_pins()
    assert pins
    for name, version in pins.items():
        assert version, f'{name} ist nicht mit == gepinnt'


def test_direct_imports_are_pinned():
    """Jedes direkt importierte Drittpaket steht gepinnt in requirements.txt
    (urllib3 wird für Retry direkt importiert, nicht nur über requests)."""
    import ast
    import sys
    from importlib.metadata import packages_distributions

    with open(server.__file__, encoding='utf-8') as f:
        tree = ast.parse(f.read())
    modules = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update(a.name.split('.')[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module and not node.level:
            modules.add(node.module.split('.')[0])
    third_party = modules - set(sys.stdlib_module_names)
    assert 'urllib3' in third_party

    dists = packages_distributions()
    pins = _requirements_pins()
    for module in sorted(third_party):
        names = {d.lower().replace('_', '-') for d in dists.get(module, [module])}
        assert names & pins.keys(), f'{module} fehlt in requirements.txt'


# ============================================================================
# UNIT TESTS - Deckelung (constraint)
# ============================================================================

PWSHLIB_CAP = {'constraint': '< 2.0.0',
               'constrainedBy': ['dsc-auditpolicydsc 1.4.0-0-9 (>= 0.9.0 < 2.0.0)'],
               'note': 'test'}


def _forge_get(latest, releases=None, releases_status=200):
    """Fake für Session.get: Releases-Endpoint (neueste Version) und
    Modul-Endpoint (alle Releases)."""
    calls = []

    def get(url, params=None, timeout=None, headers=None):
        calls.append(url)
        resp = MagicMock()
        if url == server._FORGE_RELEASES_URL:
            resp.status_code = 200
            resp.json.return_value = _forge_release(latest)
        else:
            resp.status_code = releases_status
            resp.json.return_value = {'releases': [
                r if isinstance(r, dict) else {'version': r} for r in (releases or [])]}
        return resp

    return get, calls


def test_parse_constraint_puppet_syntax():
    """Puppet-Schreibweise mit und ohne Komma wird ausgewertet."""
    for text in ('>= 1.2.0 < 2.0.0', '>=1.2.0, <2.0.0', ' >= 1.2 < 2 '):
        clauses = server._parse_constraint(text)
        assert clauses, text
        assert server._satisfies('1.2.3', clauses)
        assert not server._satisfies('2.0.0', clauses)
        assert not server._satisfies('1.1.9', clauses)


def test_parse_constraint_invalid_is_none():
    """Leere oder unbekannte Angaben sind nicht auswertbar."""
    for text in ('', '   ', 'latest', '~> 1.2', '< 2.0.0 oder so', None):
        assert server._parse_constraint(text) is None, text


def test_satisfies_handles_suffix_versions():
    """'1.4.0-0-9' (dsc-Module) wird über die numerische Version verglichen."""
    clauses = server._parse_constraint('< 1.5.0')
    assert server._satisfies('1.4.0-0-9', clauses)
    assert not server._satisfies('kaputt', clauses)


def test_split_module_entry():
    """String bleibt Version, Objekt liefert Version und Deckelung."""
    assert server._split_module_entry('9.7.0') == ('9.7.0', None)
    version, cap = server._split_module_entry({
        'installed': '1.2.3', 'constraint': '< 2.0.0',
        'constrained_by': ['x'], 'note': 'n'})
    assert version == '1.2.3'
    assert cap == {'constraint': '< 2.0.0', 'constrainedBy': ['x'], 'note': 'n'}


def test_fetch_single_module_capped():
    """Neueste Version außerhalb, höchste erlaubte installiert -> capped."""
    get, calls = _forge_get('2.1.1', ['2.1.1', '2.0.0', '1.2.3', '1.2.2'])
    with patch.object(server.requests.Session, 'get', side_effect=get):
        result = server._fetch_single_module('puppetlabs-pwshlib', '1.2.3', PWSHLIB_CAP)

    assert result['status'] == 'capped'
    assert result['forgeVersion'] == '2.1.1'
    assert result['allowedVersion'] == '1.2.3'
    assert result['constraint'] == '< 2.0.0'
    assert result['constrainedBy'] == PWSHLIB_CAP['constrainedBy']
    assert len(calls) == 2


def test_fetch_single_module_capped_but_update_in_range():
    """Neuere Release innerhalb der Deckelung ist ein echtes Update."""
    get, _ = _forge_get('2.1.1', ['2.1.1', '1.2.4', '1.2.3'])
    with patch.object(server.requests.Session, 'get', side_effect=get):
        result = server._fetch_single_module('puppetlabs-pwshlib', '1.2.3', PWSHLIB_CAP)

    assert result['status'] == 'outdated'
    assert result['allowedVersion'] == '1.2.4'


def test_fetch_single_module_capped_ignores_deleted_releases():
    """Zurückgezogene Releases zählen nicht als erlaubtes Update."""
    get, _ = _forge_get('2.1.1', ['2.1.1', {'version': '1.2.4', 'deleted_at': '2026-01-01'},
                                  '1.2.3'])
    with patch.object(server.requests.Session, 'get', side_effect=get):
        result = server._fetch_single_module('puppetlabs-pwshlib', '1.2.3', PWSHLIB_CAP)

    assert result['status'] == 'capped'
    assert result['allowedVersion'] == '1.2.3'


def test_fetch_single_module_constraint_not_limiting():
    """Liegt die neueste Version im Bereich, bleibt es ein normales Update
    ohne zweite Abfrage."""
    cap = dict(PWSHLIB_CAP, constraint='< 3.0.0')
    get, calls = _forge_get('2.1.1')
    with patch.object(server.requests.Session, 'get', side_effect=get):
        result = server._fetch_single_module('puppetlabs-pwshlib', '1.2.3', cap)

    assert result['status'] == 'outdated'
    assert 'allowedVersion' not in result
    assert calls == [server._FORGE_RELEASES_URL]


def test_fetch_single_module_capped_current_needs_no_release_list():
    """Installiert == neueste Version: current, keine zweite Abfrage."""
    get, calls = _forge_get('1.2.3')
    with patch.object(server.requests.Session, 'get', side_effect=get):
        result = server._fetch_single_module('puppetlabs-pwshlib', '1.2.3', PWSHLIB_CAP)

    assert result['status'] == 'current'
    assert len(calls) == 1


def test_fetch_single_module_release_list_error_stays_outdated():
    """Ist die Release-Liste nicht abrufbar, wird kein Update versteckt."""
    get, _ = _forge_get('2.1.1', releases_status=500)
    with patch.object(server.requests.Session, 'get', side_effect=get):
        result = server._fetch_single_module('puppetlabs-pwshlib', '1.2.3', PWSHLIB_CAP)

    assert result['status'] == 'outdated'
    assert 'allowedVersion' not in result
    assert 'error' not in result


def test_fetch_single_module_release_list_timeout_stays_outdated():
    """Timeout der zweiten Abfrage macht das Modul nicht zum Fehler."""
    first = MagicMock()
    first.status_code = 200
    first.json.return_value = _forge_release('2.1.1')
    with patch.object(server.requests.Session, 'get',
                      side_effect=[first, server.requests.Timeout]):
        result = server._fetch_single_module('puppetlabs-pwshlib', '1.2.3', PWSHLIB_CAP)

    assert result['status'] == 'outdated'


def test_fetch_single_module_invalid_constraint_is_plain_update():
    """Nicht auswertbare Deckelung: normales Update, keine zweite Abfrage."""
    cap = dict(PWSHLIB_CAP, constraint='irgendwas')
    get, calls = _forge_get('2.1.1')
    with patch.object(server.requests.Session, 'get', side_effect=get):
        result = server._fetch_single_module('puppetlabs-pwshlib', '1.2.3', cap)

    assert result['status'] == 'outdated'
    assert len(calls) == 1


def test_fetch_all_data_passes_cap_from_versions_json():
    """Objekt-Einträge kommen als String-Version plus Deckelung an."""
    versions = {'puppet_modules': {'puppetlabs-pwshlib': {
        'installed': '1.2.3', 'constraint': '< 2.0.0',
        'constrained_by': ['dsc-auditpolicydsc'], 'note': 'n'}}}
    get, _ = _forge_get('2.1.1', ['2.1.1', '1.2.3'])
    with patch.object(server, 'load_versions', return_value=versions), \
         patch.object(server.requests.Session, 'get', side_effect=get):
        module = server.fetch_all_data()['modules'][0]

    assert module['serverVersion'] == '1.2.3'
    assert module['status'] == 'capped'
    assert module['constrainedBy'] == ['dsc-auditpolicydsc']


def test_fetch_all_data_timeout_keeps_cap_fields():
    """Auch das Timeout-Ergebnis trägt String-Version und Deckelung."""
    release = threading.Event()

    def slow_module(name, version, cap=None):
        release.wait(5)
        return server._forge_result(name, version, cap)

    versions = {'puppet_modules': {'slow-mod': {'installed': '1.0.0',
                                                'constraint': '< 2.0.0'}}}
    try:
        with patch.object(server, 'load_versions', return_value=versions), \
             patch.object(server, '_fetch_single_module', side_effect=slow_module), \
             patch.object(server, '_FETCH_DEADLINE', 0.2):
            module = server.fetch_all_data()['modules'][0]
    finally:
        release.set()

    assert module['error'] == 'Timeout'
    assert module['serverVersion'] == '1.0.0'
    assert module['constraint'] == '< 2.0.0'


def test_api_system_status_only_capped_is_ok(client):
    """Nur gedeckelte Module: OK, aber in den Details sichtbar."""
    mock_data = {'modules': [{'status': 'current', 'deprecated': False},
                             {'status': 'capped', 'deprecated': False}]}
    with patch.object(server, 'fetch_all_data', return_value=mock_data):
        data = client.get('/api/system_status').get_json()

    assert data['puppet']['status'] == 'OK'
    assert data['puppet']['details'] == 'Keine offenen Updates, 1 Modul gedeckelt'


def test_api_system_status_capped_with_updates(client):
    """Gedeckelte Module zählen nicht als Update."""
    mock_data = {'modules': [{'status': 'outdated', 'deprecated': False},
                             {'status': 'capped', 'deprecated': False},
                             {'status': 'capped', 'deprecated': False}]}
    with patch.object(server, 'fetch_all_data', return_value=mock_data):
        data = client.get('/api/system_status').get_json()

    assert data['puppet']['status'] == 'Info'
    assert data['puppet']['details'] == '1 Update verfügbar, 2 Module gedeckelt'


def test_puppet_page_has_capped_stat(client):
    """Puppet-Seite hat eine eigene Kachel für gedeckelte Module."""
    html = client.get('/puppet.html').data
    assert b'id="cappedCount"' in html
    assert b'Gedeckelt' in html


# ============================================================================
# UNIT TESTS - Build-Suffix (dsc-Module)
# ============================================================================

DSC_RELEASES = ['1.4.0-0-9', '1.4.0-0-8', '1.4.0-0-13', '1.4.0-0-10',
                '1.4.0-0-1', '1.3.0-0-3']


def test_release_key_order():
    """Prerelease < Release < Builds (numerisch), die Hauptversion zählt zuerst."""
    order = ['1.4.0-rc.2', '1.4.0-rc.10', '1.4.0', '1.4.0-0-9', '1.4.0-0-13',
             '1.5.0-0-0', '10.0.0']
    assert sorted(reversed(order), key=server._release_key) == order
    assert server._release_key('2.0') == server._release_key('2.0.0')
    for text in ('', None, 'kaputt', 'N/A'):
        assert server._release_key(text) is None, text


def test_is_current():
    """Gleich oder neuer ist aktuell, nicht Vergleichbares nur bei Gleichheit."""
    assert server._is_current('2.0.0', '1.9.0')
    assert server._is_current('10.0.0', '9.0.0')
    assert server._is_current('kaputt', 'kaputt')
    assert not server._is_current('2.0.0-rc1', '2.0.0')
    assert not server._is_current('1.4.0-0-9', '1.4.0-0-13')
    assert not server._is_current('kaputt', '1.0.0')


def test_fetch_single_module_build_suffix_uses_release_list():
    """Die Forge meldet '-0-9' als neueste Release, obwohl '-0-13' existiert:
    die Release-Liste entscheidet."""
    get, calls = _forge_get('1.4.0-0-9', DSC_RELEASES)
    with patch.object(server.requests.Session, 'get', side_effect=get):
        result = server._fetch_single_module('dsc-auditpolicydsc', '1.4.0-0-9')

    assert result['forgeVersion'] == '1.4.0-0-13'
    assert result['status'] == 'outdated'
    assert calls == [server._FORGE_RELEASES_URL,
                     server._FORGE_MODULES_URL + 'dsc-auditpolicydsc']


def test_fetch_single_module_build_suffix_current():
    """Neueste Build installiert: current."""
    get, _ = _forge_get('1.4.0-0-9', DSC_RELEASES)
    with patch.object(server.requests.Session, 'get', side_effect=get):
        result = server._fetch_single_module('dsc-auditpolicydsc', '1.4.0-0-13')

    assert result['forgeVersion'] == '1.4.0-0-13'
    assert result['status'] == 'current'


def test_fetch_single_module_build_suffix_ignores_deleted_and_prereleases():
    """Zurückgezogene Releases und echte Prereleases zählen nicht."""
    releases = DSC_RELEASES + [{'version': '1.4.0-0-14', 'deleted_at': '2026-01-01'},
                               '1.5.0-rc1']
    get, _ = _forge_get('1.4.0-0-9', releases)
    with patch.object(server.requests.Session, 'get', side_effect=get):
        result = server._fetch_single_module('dsc-auditpolicydsc', '1.4.0-0-9')

    assert result['forgeVersion'] == '1.4.0-0-13'


def test_fetch_single_module_build_suffix_release_list_error_keeps_forge_version():
    """Ohne Release-Liste bleibt die Angabe der Forge, kein Fehlerstatus."""
    get, _ = _forge_get('1.4.0-0-9', releases_status=500)
    with patch.object(server.requests.Session, 'get', side_effect=get):
        result = server._fetch_single_module('dsc-auditpolicydsc', '1.4.0-0-9')

    assert result['forgeVersion'] == '1.4.0-0-9'
    assert result['status'] == 'current'
    assert 'error' not in result


def test_fetch_single_module_plain_and_prerelease_versions_need_no_release_list():
    """Nur ein rein numerisches Suffix löst die zweite Abfrage aus."""
    for latest in ('10.2.0', '2.0.0-rc1'):
        get, calls = _forge_get(latest)
        with patch.object(server.requests.Session, 'get', side_effect=get):
            result = server._fetch_single_module('puppetlabs-stdlib', '9.7.0')

        assert result['forgeVersion'] == latest
        assert calls == [server._FORGE_RELEASES_URL], latest


def test_fetch_single_module_build_suffix_with_cap_fetches_release_list_once():
    """Build-Suffix und Deckelung teilen sich eine Release-Liste."""
    cap = {'constraint': '< 1.4.0', 'constrainedBy': ['x'], 'note': 'n'}
    get, calls = _forge_get('1.4.0-0-9', DSC_RELEASES)
    with patch.object(server.requests.Session, 'get', side_effect=get):
        result = server._fetch_single_module('dsc-auditpolicydsc', '1.3.0-0-3', cap)

    assert result['forgeVersion'] == '1.4.0-0-13'
    assert result['allowedVersion'] == '1.3.0-0-3'
    assert result['status'] == 'capped'
    assert len(calls) == 2


def test_fetch_single_module_installed_newer_is_current():
    """Installierte Version neuer als die Forge: kein Update."""
    get, _ = _forge_get('1.9.0')
    with patch.object(server.requests.Session, 'get', side_effect=get):
        result = server._fetch_single_module('puppetlabs-stdlib', '2.0.0')

    assert result['status'] == 'current'
    assert result['forgeVersion'] == '1.9.0'


def test_github_release_tracked_newer_is_current():
    """Getrackte Version neuer als die letzte Release: kein Update."""
    with patch.object(server.requests.Session, 'get',
                      return_value=_github_response('v7.0.1')):
        result = server._fetch_single_github_release('voxpupuli/puppetboard', '7.0.2')

    assert result['status'] == 'current'


def test_fetch_single_module_capped_sees_newer_build():
    """Neuere Build innerhalb der Deckelung ist ein Update, nicht 'capped'."""
    cap = {'constraint': '< 1.5.0', 'constrainedBy': [], 'note': ''}
    get, _ = _forge_get('1.6.0-0-1', DSC_RELEASES + ['1.6.0-0-1'])
    with patch.object(server.requests.Session, 'get', side_effect=get):
        result = server._fetch_single_module('dsc-auditpolicydsc', '1.4.0-0-9', cap)

    assert result['allowedVersion'] == '1.4.0-0-13'
    assert result['status'] == 'outdated'


def test_fetch_single_module_capped_ignores_prereleases():
    """Eine Prerelease innerhalb der Deckelung ist kein Upgrade-Pfad."""
    get, _ = _forge_get('2.1.0', ['2.1.0', '1.3.0-rc.1', '1.2.3'])
    with patch.object(server.requests.Session, 'get', side_effect=get):
        result = server._fetch_single_module('puppetlabs-pwshlib', '1.2.3', PWSHLIB_CAP)

    assert result['allowedVersion'] == '1.2.3'
    assert result['status'] == 'capped'


# ============================================================================
# UNVOLLSTÄNDIGE ERGEBNISSE & REFRESH
# ============================================================================

def _all_data(*statuses, fetched_at='2026-01-02 03:04:05'):
    return {'modules': [{'name': f'm{i}', 'status': st, 'deprecated': False}
                        for i, st in enumerate(statuses)],
            'fetched_at': fetched_at}


def test_api_system_status_without_modules_is_warning(client):
    """Kaputte versions.json: nichts geprüft ist nicht 'Alle Module aktuell'."""
    with patch('builtins.open', side_effect=FileNotFoundError):
        res = client.get('/api/system_status')

    assert res.get_json()['puppet']['status'] == 'Warnung'


def test_api_system_status_unknown_counts_as_failed(client):
    """Ein Check ohne gelieferte Version ist nicht 'aktuell'."""
    with patch.object(server, 'fetch_all_data', return_value=_all_data('current', 'unknown')):
        res = client.get('/api/system_status')

    assert res.get_json()['puppet'] == {
        'status': 'Warnung', 'details': '1 Check fehlgeschlagen'}


@pytest.mark.parametrize('path', ['/api/modules', '/api/system_status'])
@pytest.mark.parametrize('statuses', [(), ('current', 'error'), ('unknown',)])
def test_degraded_responses_are_cached_briefly(client, path, statuses):
    """Unvollständige Ergebnisse bleiben höchstens 1 Minute am Edge."""
    with patch.object(server, 'fetch_all_data', return_value=_all_data(*statuses)):
        res = client.get(path)

    cc = res.headers['Cache-Control']
    assert 's-maxage=60' in cc
    assert 'stale-while-revalidate' not in cc


def test_cache_ttl_shorter_for_degraded_data():
    """Fehlerhafte Ergebnisse werden nach 1 Minute neu geholt, gute nach 5."""
    for statuses, age, expected_calls in ((('current',), 61, 1), (('error',), 61, 2),
                                          (('error',), 59, 1), (('current',), 301, 2)):
        server.cache.clear()
        with patch.object(server, '_fetch_all_data_uncached',
                          return_value=_all_data(*statuses)) as fetch, \
             patch.object(server.time, 'monotonic', return_value=1000) as clock:
            server.fetch_all_data()
            clock.return_value += age
            server.fetch_all_data()
        assert fetch.call_count == expected_calls, (statuses, age)


def test_refresh_bypasses_caches_with_minimum_age(client):
    """?refresh=1 holt neu, aber höchstens einmal pro Minute, und wird
    nirgends gespeichert."""
    with patch.object(server, '_fetch_all_data_uncached',
                      return_value=_all_data('current')) as fetch, \
         patch.object(server.time, 'monotonic', return_value=1000) as clock:
        client.get('/api/modules')
        clock.return_value += 59
        client.get('/api/modules?refresh=1')
        assert fetch.call_count == 1
        clock.return_value += 2
        client.get('/api/modules')
        assert fetch.call_count == 1
        res = client.get('/api/modules?refresh=1')
        assert fetch.call_count == 2

    assert res.headers['Cache-Control'] == 'no-store'


def test_refresh_error_is_not_cached(client):
    """Schlägt der Refresh fehl, kommt 500 ohne Edge-Caching."""
    with patch.object(server, 'fetch_all_data', side_effect=Exception('x')):
        res = client.get('/api/modules?refresh=1')
    assert res.status_code == 500
    assert 's-maxage' not in res.headers.get('Cache-Control', '')


def test_fetched_at_header_and_etag(client):
    """X-Fetched-At nennt den Datenstand. Neuer Stand -> neuer ETag, auch bei
    gleichen Daten: die Vercel-Edge lässt den Header im 304 weg."""
    with patch.object(server, 'fetch_all_data', return_value=_all_data('current')):
        first = client.get('/api/modules')
        again = client.get('/api/modules', headers={'If-None-Match': first.headers['ETag']})
    later = _all_data('current', fetched_at='2026-01-02 03:09:05')
    with patch.object(server, 'fetch_all_data', return_value=later):
        second = client.get('/api/modules', headers={'If-None-Match': first.headers['ETag']})

    assert first.headers['X-Fetched-At'] == '2026-01-02 03:04:05'
    assert again.status_code == 304
    assert second.status_code == 200
    assert second.headers['X-Fetched-At'] == '2026-01-02 03:09:05'


def _css_vars(css, selector):
    block = css.split(selector + ' {', 1)[1].split('}', 1)[0]
    return dict(re.findall(r'--([a-z-]+):\s*(#[0-9a-f]{6})', block))


def _contrast(a, b):
    def luminance(color):
        rgb = [int(color[i:i + 2], 16) / 255 for i in (1, 3, 5)]
        r, g, b = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in rgb]
        return 0.2126 * r + 0.7152 * g + 0.0722 * b
    high, low = sorted((luminance(a), luminance(b)), reverse=True)
    return (high + 0.05) / (low + 0.05)


@pytest.mark.parametrize('selector', [':root', '.dark'])
def test_css_contrast_meets_wcag_aa(selector):
    """Text auf Buttons und Flächen erreicht in beiden Themes 4.5:1."""
    with open('public/styles/shared.css', encoding='utf-8') as f:
        colors = _css_vars(f.read(), selector)
    for fg, bg in (('on-primary', 'primary'), ('danger', 'surface'), ('danger', 'bg'),
                   ('text', 'bg'), ('text', 'surface'),
                   ('text-muted', 'bg'), ('text-muted', 'surface'),
                   ('primary', 'bg'), ('primary', 'surface')):
        assert _contrast(colors[fg], colors[bg]) >= 4.5, (selector, fg, bg)
