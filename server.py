import os
import json
import logging
import operator
import re
import time
import threading
from concurrent.futures import ThreadPoolExecutor, as_completed
from concurrent.futures import TimeoutError as FuturesTimeoutError
from functools import partial
from datetime import datetime, timezone
from flask import Flask, jsonify, request, send_from_directory
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from werkzeug.exceptions import NotFound
from werkzeug.http import generate_etag
from werkzeug.middleware.proxy_fix import ProxyFix

# ============================================================================
# APP SETUP
# ============================================================================

app = Flask(__name__)

def _trust_proxy_headers(wsgi_app, env=None):
    """ProxyFix nur auf Vercel (Vercel setzt VERCEL=1).

    Hinter dem Vercel-Proxy steht die Client-IP in X-Forwarded-For; Vercel
    überschreibt den Header, der Client kann ihn nicht fälschen. Ohne
    ProxyFix sähe der Rate-Limiter dort nur die Proxy-IP und alle Nutzer
    teilten sich ein Limit. Ohne vorgeschalteten Proxy (lokal, HOST=0.0.0.0)
    käme der Header direkt vom Client: jeder Request mit neuer Fake-IP
    bekäme ein frisches Limit.
    """
    env = os.environ if env is None else env
    if env.get('VERCEL'):
        return ProxyFix(wsgi_app, x_for=1, x_proto=1)
    return wsgi_app


app.wsgi_app = _trust_proxy_headers(app.wsgi_app)

# Kompaktes JSON ohne \uXXXX-Escapes: Umlaute (z.B. in Statusdetails) werden
# als UTF-8 ausgeliefert statt 6 Byte pro Zeichen (kleinere Antworten).
app.json.compact = True
app.json.ensure_ascii = False

# Kein CORS: Frontend und API laufen auf derselben Origin. Ohne
# Access-Control-*-Header dürfen fremde Seiten die API-Antworten nicht lesen.

# Rate-Limiting zum Schutz der API-Endpoints
limiter = Limiter(
    get_remote_address,
    app=app,
    default_limits=["60 per minute"],
    storage_uri="memory://"
)

# Logging
logging.basicConfig(level=logging.WARNING)
logger = logging.getLogger(__name__)

# ============================================================================
# SECURITY HEADERS
# ============================================================================

# base-uri, form-action und frame-ancestors fallen nicht auf default-src
# zurück und müssen explizit gesetzt werden. Muss mit vercel.json
# übereinstimmen (dort für die statisch ausgelieferten HTML-Seiten).
_CSP = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self'; "
    "img-src 'self' data:; "
    "connect-src 'self'; "
    "object-src 'none'; "
    "base-uri 'none'; "
    "form-action 'none'; "
    "frame-ancestors 'none'"
)

_SECURITY_HEADERS = {
    'X-Content-Type-Options': 'nosniff',
    'X-Frame-Options': 'DENY',
    'Referrer-Policy': 'strict-origin-when-cross-origin',
    'Permissions-Policy': 'camera=(), microphone=(), geolocation=()',
    'Content-Security-Policy': _CSP,
    # Fenster-Isolation gegen fremde Opener; Antworten nur für die eigene
    # Origin einbettbar (kein Auslesen per <script>/<img> von Fremdseiten)
    'Cross-Origin-Opener-Policy': 'same-origin',
    'Cross-Origin-Resource-Policy': 'same-origin',
}


@app.after_request
def add_security_headers(response):
    """Sicherheits- und Cache-Header für alle Responses."""
    response.headers.update(_SECURITY_HEADERS)

    # Cache-Header für statische Dateien
    if request.path.startswith('/styles/') or request.path.startswith('/scripts/'):
        response.headers['Cache-Control'] = 'public, max-age=86400'

    # CDN-Caching für API-Antworten: Browser cacht nicht (max-age=0), aber die
    # Vercel-Edge cacht 5 Minuten (s-maxage) und liefert danach bis zu 10
    # Minuten stale aus, während im Hintergrund revalidiert wird. Damit
    # erreichen die meisten Requests die Serverless Function gar nicht.
    # Routen mit eigenem Cache-Control (siehe _data_response) bleiben so.
    if (request.path.startswith('/api/') and request.method == 'GET'
            and response.status_code == 200
            and 'Cache-Control' not in response.headers):
        response.headers['Cache-Control'] = (
            'public, max-age=0, s-maxage=300, stale-while-revalidate=600')

    # ETag + Conditional GET: max-age=0 lässt den Browser bei jedem
    # Seitenaufruf revalidieren. Mit passendem If-None-Match geht nur
    # ein 304 ohne Body über die Leitung statt der kompletten JSON-Antwort.
    if (request.path.startswith('/api/') and request.method == 'GET'
            and response.status_code == 200
            and not response.direct_passthrough):
        response.add_etag()
        response = response.make_conditional(request)

    return response

# ============================================================================
# VERSION LOADING FROM JSON (cached in memory)
# ============================================================================

_versions_cache = None

def load_versions():
    """Lädt die installierten Versionen aus versions.json (einmalig gecached)."""
    global _versions_cache
    if _versions_cache is not None:
        return _versions_cache

    versions_file = os.path.join(os.path.dirname(__file__), 'versions.json')
    try:
        with open(versions_file, 'r', encoding='utf-8') as f:
            _versions_cache = json.load(f)
            return _versions_cache
    except FileNotFoundError:
        logger.warning("versions.json not found, using empty defaults")
        return {"puppet_modules": {}, "github_releases": {}}
    except json.JSONDecodeError as e:
        logger.error("Error parsing versions.json: %s", e)
        return {"puppet_modules": {}, "github_releases": {}}


# ============================================================================
# DECKELUNG (ein anderes Modul begrenzt die nutzbare Version)
# ============================================================================

_VERSION_RE = re.compile(r'\d+(?:\.\d+)*')
_CLAUSE_RE = re.compile(r'\s*(>=|<=|>|<|=)?\s*(\d+(?:\.\d+)*)\s*,?')
_CONSTRAINT_OPS = {'>=': operator.ge, '<=': operator.le, '>': operator.gt,
                   '<': operator.lt, '=': operator.eq}


def _version_key(text):
    """'1.4.0-0-9' -> (1, 4, 0, 0) für numerische Vergleiche; None ohne Version."""
    m = _VERSION_RE.search(str(text or ''))
    if not m:
        return None
    parts = [int(p) for p in m.group(0).split('.')]
    return tuple(parts + [0] * (4 - len(parts)))


# dsc-Module zählen Builds als numerisches Suffix ('1.4.0-0-13'). Die Forge
# vergleicht das als SemVer-Prerelease zeichenweise, '-0-9' liegt dort über
# '-0-13': sort_by=version und current_release liefern eine alte Build.
_BUILD_VERSION_RE = re.compile(r'\d+(?:\.\d+)*(?:-\d+)+')
_NUMERIC_VERSION_RE = re.compile(r'\d+(?:\.\d+)*(?:-\d+)*')
_RELEASE_RE = re.compile(r'(\d+(?:\.\d+)*)(?:-([0-9A-Za-z.-]+))?(?:\+.*)?')


def _release_key(text):
    """Sortierschlüssel für vollständige Versionen; None, wenn keine Version.

    Reihenfolge: 2.0.0-rc1 < 2.0.0 < 2.0.0-0-9 < 2.0.0-0-13. Anders als
    _version_key (nur Hauptversion, für Bereiche wie '< 2.0.0') zählt das
    Suffix mit.
    """
    m = _RELEASE_RE.fullmatch(str(text or '').strip())
    if not m:
        return None
    base, suffix = _version_key(m.group(1)), m.group(2)
    if not suffix:
        return base, 1, ()
    parts = re.split(r'[.-]', suffix)
    if all(p.isdecimal() for p in parts) and '.' not in suffix:
        return base, 1, tuple(int(p) for p in parts)
    # Prerelease nach SemVer: numerische Teile liegen unter alphanumerischen
    return base, 0, tuple((0, int(p), '') if p.isdecimal() else (1, 0, p)
                          for p in parts)


def _is_current(installed, latest):
    """Installiert ist mindestens so neu wie latest.

    Nur auf Gleichheit zu prüfen, meldete eine neuere installierte Version
    als "Update" (z.B. wenn die Forge eine Release zurückzieht).
    """
    if installed == latest:
        return True
    installed_key, latest_key = _release_key(installed), _release_key(latest)
    return (installed_key is not None and latest_key is not None
            and installed_key >= latest_key)


def _newest_build(versions, forge_version):
    """Neueste Release bei numerisch verglichenem Build-Suffix.

    Ohne Release-Liste (Fehler) bleibt es bei der Angabe der Forge.
    """
    numeric = [v for v in versions or [] if _NUMERIC_VERSION_RE.fullmatch(v)]
    return max(numeric + [forge_version], key=_release_key)


def _parse_constraint(text):
    """Versionsbereich in Puppet-Schreibweise auswerten.

    '>= 1.2.0 < 2.0.0' (Komma optional) -> Liste von (Operator, Version).
    None, wenn die Angabe leer oder nicht auswertbar ist.
    """
    text = str(text or '')
    clauses, pos = [], 0
    while pos < len(text):
        m = _CLAUSE_RE.match(text, pos)
        if not m:
            return None
        clauses.append((_CONSTRAINT_OPS[m.group(1) or '='], _version_key(m.group(2))))
        pos = m.end()
    return clauses or None


def _satisfies(version, clauses):
    key = _version_key(version)
    return key is not None and all(op(key, ref) for op, ref in clauses)


def _split_module_entry(entry):
    """Ein Modul in versions.json ist eine Version oder ein Objekt mit Deckelung.

    {"installed": "1.2.3", "constraint": "< 2.0.0",
     "constrained_by": ["dsc-auditpolicydsc ..."], "note": "..."}
    """
    if not isinstance(entry, dict):
        return entry, None
    cap = {
        'constraint': entry.get('constraint', ''),
        'constrainedBy': list(entry.get('constrained_by') or []),
        'note': entry.get('note', ''),
    }
    return entry.get('installed', ''), cap


# ============================================================================
# CONNECTION POOLING (autoresearch-inspired: reuse connections, reduce overhead)
# ============================================================================

_thread_local = threading.local()

def _get_http_session():
    """Thread-lokale Session mit Connection Pooling und Retry (autoresearch-Pattern).

    Inspiriert von autoresearch: Wiederverwendung von Connections statt
    Neuaufbau pro Request. Exponential Backoff bei transienten Fehlern.
    """
    if not hasattr(_thread_local, 'session'):
        session = requests.Session()
        session.headers.update({'User-Agent': 'Version-Checker/2.0'})

        # Exponential Backoff Retry (autoresearch-Pattern: retry with 2^attempt backoff)
        # Nur 1 Retry mit kurzem Backoff: worst case bleibt ein einzelner
        # Check unter ~9s statt >30s (3 Retries mit exponentiellem Backoff)
        # Retry-After wird ignoriert: urllib3 würde sonst bis zu 6h schlafen
        # (retry_after_max) und den Worker-Thread blockieren. 429 wird nicht
        # wiederholt - ein sofortiger Retry ohne Wartezeit bringt nichts.
        retry_strategy = Retry(
            total=1,
            backoff_factor=0.5,
            status_forcelist=[500, 502, 503, 504],
            allowed_methods=["GET"],
            raise_on_status=False,
            respect_retry_after_header=False,
        )
        adapter = HTTPAdapter(
            max_retries=retry_strategy,
            pool_connections=20,
            pool_maxsize=20,
        )
        session.mount("https://", adapter)
        session.mount("http://", adapter)

        _thread_local.session = session
    return _thread_local.session

# ============================================================================
# EINZELNE MODULE/PROVIDER ABRUFEN (für parallele Ausführung)
# ============================================================================

def _module_result(name, version, url):
    """Basis-Ergebnis für Puppet-Module und GitHub-Releases."""
    return {
        'name': name,
        'serverVersion': version,
        'forgeVersion': 'N/A',
        'status': 'unknown',
        'deprecated': False,
        'url': url,
    }


# Neueste Release (höchste Version = current_release des Moduls) statt
# /v3/modules/<slug>: der Modul-Endpoint liefert README, Changelog, Reference
# und die komplette Release-Liste mit (~330 KB pro Modul), hier ~2 KB.
_FORGE_RELEASES_URL = 'https://forgeapi.puppet.com/v3/releases'
_FORGE_MODULES_URL = 'https://forgeapi.puppet.com/v3/modules/'
_FORGE_EXCLUDE_FIELDS = 'readme changelog license reference metadata tasks plans'


def _forge_result(module_name, installed_version, cap=None):
    result = _module_result(
        module_name, installed_version,
        f'https://forge.puppet.com/modules/{module_name.replace("-", "/", 1)}')
    if cap:
        result.update(cap)
    return result


def _release_versions(session, module_name):
    """Alle nicht zurückgezogenen Release-Versionen eines Moduls.

    Nur wenn die neueste Release allein nicht reicht (Deckelung, Build-
    Suffix): der Modul-Endpoint listet alle Releases (~40 KB statt ~2 KB).
    Bei Fehlern None.
    """
    try:
        response = session.get(_FORGE_MODULES_URL + module_name,
                               params={'exclude_fields': _FORGE_EXCLUDE_FIELDS},
                               timeout=_REQUEST_TIMEOUT)
        if response.status_code != 200:
            logger.warning("Forge API status %d for %s (Releases)",
                           response.status_code, module_name)
            return None
        releases = response.json().get('releases') or []
    except (requests.RequestException, ValueError):
        logger.warning("Release-Liste für %s nicht abrufbar", module_name)
        return None
    return [r['version'] for r in releases
            if r.get('version') and not r.get('deleted_at')]


def _highest_allowed_version(versions, clauses):
    """Höchste Forge-Release innerhalb der Deckelung (z.B. 1.2.4 bei < 2.0.0).

    Prereleases zählen nicht als Upgrade-Pfad, Build-Suffixe schon.
    Ohne Release-Liste None - das Modul bleibt dann 'outdated', statt ein
    Update zu verstecken.
    """
    allowed = [v for v in versions or []
               if _NUMERIC_VERSION_RE.fullmatch(v) and _satisfies(v, clauses)]
    return max(allowed, key=_release_key, default=None)


def _github_result(repo_name, tracked_version):
    return _module_result(repo_name, tracked_version,
                          f'https://github.com/{repo_name}')


def _fetch_single_module(module_name, installed_version, cap=None):
    """Holt Daten für ein einzelnes Puppet-Modul vom Forge.

    Mit Deckelung (cap) und neuester Version außerhalb des erlaubten
    Bereichs zählt die höchste erlaubte Release: ist sie installiert, ist
    der Status 'capped' (kein Upgrade-Pfad), sonst 'outdated'.

    Bei Versionen mit Build-Suffix (dsc-Module) bestimmt die Release-Liste
    die neueste Version, nicht die Sortierung der Forge.
    """
    module_data = _forge_result(module_name, installed_version, cap)

    session = _get_http_session()
    try:
        params = {'module': module_name, 'limit': 1, 'sort_by': 'version',
                  'exclude_fields': _FORGE_EXCLUDE_FIELDS}
        response = session.get(_FORGE_RELEASES_URL, params=params,
                               timeout=_REQUEST_TIMEOUT)

        if response.status_code == 200:
            results = response.json().get('results') or []
            if not results:
                # Unbekanntes Modul: Forge antwortet mit 200 und leerer Liste
                module_data['status'] = 'error'
                module_data['error'] = 'Modul nicht gefunden'
                return module_data

            release = results[0]
            forge_version = release.get('version')
            versions = None
            if forge_version and _BUILD_VERSION_RE.fullmatch(forge_version):
                versions = _release_versions(session, module_name)
                forge_version = _newest_build(versions, forge_version)
            if forge_version:
                module_data['forgeVersion'] = forge_version
                module_data['status'] = 'current' if _is_current(installed_version, forge_version) else 'outdated'

            clauses = _parse_constraint(cap['constraint']) if cap else None
            if cap and cap['constraint'] and clauses is None:
                logger.warning("Ungültige constraint für %s: %r", module_name, cap['constraint'])
            if (clauses and module_data['status'] == 'outdated'
                    and not _satisfies(forge_version, clauses)):
                if versions is None:
                    versions = _release_versions(session, module_name)
                allowed = _highest_allowed_version(versions, clauses)
                if allowed:
                    module_data['allowedVersion'] = allowed
                    if _is_current(installed_version, allowed):
                        module_data['status'] = 'capped'

            module_data['deprecated'] = (release.get('module') or {}).get('deprecated_at') is not None
        else:
            logger.warning("Forge API status %d for %s", response.status_code, module_name)
            module_data['status'] = 'error'
            module_data['error'] = f"HTTP {response.status_code}"

    except requests.Timeout:
        module_data['status'] = 'error'
        module_data['error'] = 'Timeout'
    except requests.RequestException:
        module_data['status'] = 'error'
        module_data['error'] = 'Verbindungsfehler'
    except Exception:
        logger.exception("Unexpected error for module %s", module_name)
        module_data['status'] = 'error'
        module_data['error'] = 'Unerwarteter Fehler'

    return module_data


def _fetch_single_github_release(repo_name, tracked_version):
    """Holt die neueste Release-Version eines GitHub-Repos."""
    release_data = _github_result(repo_name, tracked_version)

    session = _get_http_session()
    headers = {'Accept': 'application/vnd.github+json',
               'X-GitHub-Api-Version': '2022-11-28'}
    gh_token = os.environ.get('GITHUB_TOKEN')
    if gh_token:
        headers['Authorization'] = f'Bearer {gh_token}'

    try:
        url = f'https://api.github.com/repos/{repo_name}/releases/latest'
        response = session.get(url, timeout=_REQUEST_TIMEOUT, headers=headers)

        if response.status_code == 200:
            data = response.json()
            tag = data.get('tag_name', '')
            if tag:
                latest = tag.lstrip('v')
                release_data['forgeVersion'] = latest
                tracked_clean = tracked_version.lstrip('v')
                release_data['status'] = 'current' if _is_current(tracked_clean, latest) else 'outdated'
        else:
            logger.warning("GitHub API status %d for %s", response.status_code, repo_name)
            release_data['status'] = 'error'
            release_data['error'] = f"HTTP {response.status_code}"

    except requests.Timeout:
        release_data['status'] = 'error'
        release_data['error'] = 'Timeout'
    except requests.RequestException:
        release_data['status'] = 'error'
        release_data['error'] = 'Verbindungsfehler'
    except Exception:
        logger.exception("Unexpected error for GitHub repo %s", repo_name)
        release_data['status'] = 'error'
        release_data['error'] = 'Unerwarteter Fehler'

    return release_data


# Kurzer Timeout pro Upstream-Call: auch der langsamste Call muss sicher
# unter dem Vercel-Funktionslimit (10s) bleiben.
_REQUEST_TIMEOUT = 4



# ============================================================================
# DATA FETCHING LOGIC (cached, parallel, optimized worker count)
# ============================================================================

# Mindestens so viele Worker wie HTTP-Checks (aktuell 15: Forge-Module +
# GitHub-Releases), damit alle Upstream-Calls in einer Welle laufen statt in
# zwei nacheinander. Threads entstehen erst bei Bedarf.
_MAX_WORKERS = 20

# Gesamtbudget für den Fan-out. Ein einzelner Call kann trotz
# _REQUEST_TIMEOUT länger dauern (Retry; der Read-Timeout gilt pro recv,
# nicht gesamt). Was nach Ablauf nicht fertig ist, geht als Timeout-Fehler
# in die Antwort, statt die Function ins Vercel-Limit laufen zu lassen.
_FETCH_DEADLINE = 8

# Geteilter Executor: Threads (und damit deren thread-lokale Sessions samt
# Connection Pools) überleben einzelne Requests. Ein per-Request erzeugter
# ThreadPoolExecutor würde bei jedem Aufruf neue Threads starten und das
# Connection Pooling wirkungslos machen.
_executor = ThreadPoolExecutor(max_workers=_MAX_WORKERS)

# Alles andere ('error', 'unknown') heißt: der Check hat nichts Verwertbares
# geliefert.
_OK_STATUSES = {'current', 'outdated', 'capped'}


def _check_failed(module):
    return module.get('status') not in _OK_STATUSES


def _is_degraded(data):
    """Unvollständiges Ergebnis: Check fehlgeschlagen oder gar keine Module."""
    return not data['modules'] or any(_check_failed(m) for m in data['modules'])

# ============================================================================
# IN-MEMORY CACHE (Single-Flight)
# ============================================================================
# Bewusst kein Flask-Caching FileSystemCache: der pickelt Werte in ein
# vorhersagbares Verzeichnis unter /tmp. Wer es vorab anlegt, kann dort
# manipulierte Pickles ablegen (Code-Ausführung beim Laden). Eine warme
# Vercel-Instanz behält Modul-Globals ohnehin über Invocations hinweg.

_CACHE_TTL = 300
# Unvollständige Ergebnisse nur kurz halten: ein kurzer Forge-Ausfall soll
# nicht minutenlang stehen bleiben. Nicht kürzer, sonst reißt ein dauerhafter
# Fehler ohne GITHUB_TOKEN das GitHub-Limit (60 Requests/h).
_DEGRADED_TTL = 60
# "Aktualisieren" im Frontend: Daten bis zu diesem Alter gelten als frisch.
# Begrenzt, wie oft Clients einen Upstream-Fan-out auslösen können.
_REFRESH_MAX_AGE = 60


class _SingleFlightCache:
    """TTL-Cache für einen einzelnen Wert.

    ttl ist eine Zahl oder eine Funktion(value) -> Sekunden.

    Bei einem Miss rechnet genau ein Thread neu; parallele Requests warten
    auf dessen Ergebnis, statt den kompletten Upstream-Fan-out mehrfach
    anzustoßen (Cache-Stampede).
    """

    def __init__(self, ttl):
        self._ttl = ttl
        self._lock = threading.Lock()
        self._entry = None  # (stored_at, ttl, value)

    def _fresh(self, max_age):
        entry = self._entry
        if not entry:
            return None
        stored_at, ttl, _ = entry
        if max_age is not None:
            ttl = min(ttl, max_age)
        return entry if time.monotonic() - stored_at < ttl else None

    def get_or_compute(self, compute, max_age=None):
        """Gecachter Wert oder compute(); max_age verkürzt die TTL für diesen
        Aufruf."""
        entry = self._fresh(max_age)
        if entry:
            return entry[2]
        with self._lock:
            entry = self._fresh(max_age)
            if entry:
                return entry[2]
            value = compute()
            ttl = self._ttl(value) if callable(self._ttl) else self._ttl
            self._entry = (time.monotonic(), ttl, value)
            return value

    def clear(self):
        self._entry = None


cache = _SingleFlightCache(
    ttl=lambda data: _DEGRADED_TTL if _is_degraded(data) else _CACHE_TTL)

# ============================================================================
# COMBINED DATA FETCH (autoresearch-Pattern: prefetch/overlap I/O)
# ============================================================================
# Einziger gecachter Fetch: /api/modules und /api/system_status teilen sich
# denselben Cache-Eintrag, statt dieselben Upstream-APIs mehrfach abzufragen.

def _utc_now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def fetch_all_data(max_age=None):
    """Holt Puppet-Module und GitHub-Releases (5 Minuten gecacht, bei
    fehlgeschlagenen Checks 1 Minute)."""
    return cache.get_or_compute(_fetch_all_data_uncached, max_age)


def _fetch_all_data_uncached():
    """Holt Puppet-Module und GitHub-Releases parallel in einem Aufruf.

    autoresearch-Pattern: Überlappung von I/O-Operationen - alle
    Upstream-Calls werden gleichzeitig gestartet.
    """
    versions = load_versions()
    installed_modules = versions.get('puppet_modules', {})
    github_releases = versions.get('github_releases', {})

    # future -> Builder für das Timeout-Ergebnis
    all_futures = {}
    for name, entry in installed_modules.items():
        version, cap = _split_module_entry(entry)
        future = _executor.submit(_fetch_single_module, name, version, cap)
        all_futures[future] = partial(_forge_result, name, version, cap)
    all_futures.update({
        _executor.submit(_fetch_single_github_release, name, version):
            partial(_github_result, name, version)
        for name, version in github_releases.items()
    })

    modules = []
    try:
        # as_completed arbeitet auf einer Kopie; abgeholte Futures werden
        # entfernt, damit im Timeout-Fall nur die offenen übrig bleiben
        for future in as_completed(all_futures, timeout=_FETCH_DEADLINE):
            del all_futures[future]
            modules.append(future.result())
    except FuturesTimeoutError:
        for future, timeout_result in all_futures.items():
            if future.done():
                modules.append(future.result())
                continue
            future.cancel()
            result = timeout_result()
            result['status'] = 'error'
            result['error'] = 'Timeout'
            modules.append(result)

    # as_completed liefert in Fertigstellungs-Reihenfolge: für eine stabile
    # Ausgabe nach Name sortieren.
    modules.sort(key=lambda m: m['name'])

    return {
        'modules': modules,
        # Zeitpunkt des Upstream-Abrufs: wird im Frontend als "Aktualisiert"
        # angezeigt und hält die ETags über die Cache-Laufzeit stabil (statt
        # bei jedem Request neu zu wechseln).
        'fetched_at': _utc_now(),
    }

# ============================================================================
# STATIC FILES ROUTES
# ============================================================================

@app.route('/styles/<path:filename>')
@limiter.exempt
def serve_styles(filename):
    """Serve CSS files."""
    return send_from_directory('public/styles', filename)

@app.route('/scripts/<path:filename>')
@limiter.exempt
def serve_scripts(filename):
    """Serve JavaScript files."""
    return send_from_directory('public/scripts', filename)

@app.route('/favicon.ico')
@limiter.exempt
def serve_favicon():
    """Serve favicon (SVG inline)."""
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
        '<rect width="32" height="32" rx="6" fill="#0066cc"/>'
        '<text x="16" y="23" font-size="20" text-anchor="middle" fill="white" '
        'font-family="sans-serif" font-weight="bold">V</text>'
        '</svg>'
    )
    return app.response_class(svg, mimetype='image/svg+xml',
                              headers={'Cache-Control': 'public, max-age=604800'})

# ============================================================================
# API ROUTES - PUPPET MODULES
# ============================================================================

def _data_response(payload, data, refresh=False):
    """JSON-Antwort zu einem fetch_all_data-Ergebnis.

    X-Fetched-At nennt den Zeitpunkt des Upstream-Abrufs, damit das Frontend
    den echten Datenstand zeigt: Function- und Edge-Cache können zusammen
    rund 20 Minuten alt sein. Der Zeitpunkt steckt mit im ETag, weil die
    Vercel-Edge eigene Header im 304 weglässt - der Browser behielte sonst
    den alten Wert.
    """
    response = jsonify(payload)
    fetched_at = data.get('fetched_at')
    if fetched_at:
        response.headers['X-Fetched-At'] = fetched_at
        response.set_etag(generate_etag(response.get_data() + fetched_at.encode()))
    if refresh:
        # Expliziter Refresh: weder Browser noch Edge dürfen das speichern
        response.headers['Cache-Control'] = 'no-store'
    elif _is_degraded(data):
        # Kein stale-while-revalidate: Fehler nicht länger als nötig zeigen
        response.headers['Cache-Control'] = (
            f'public, max-age=0, s-maxage={_DEGRADED_TTL}')
    return response


@app.route('/api/modules', methods=['GET'])
@limiter.limit("30 per minute")
def get_modules():
    """Ruft Puppet Module Informationen vom Puppet Forge ab.

    ?refresh=1 umgeht den Edge-Cache und akzeptiert nur Daten, die höchstens
    _REFRESH_MAX_AGE Sekunden alt sind.
    """
    refresh = request.args.get('refresh') == '1'
    try:
        data = fetch_all_data(max_age=_REFRESH_MAX_AGE if refresh else None)
        return _data_response(data['modules'], data, refresh)
    except Exception:
        logger.exception("Critical error in get_modules")
        return jsonify({'error': 'Serverfehler beim Laden der Module'}), 500

# ============================================================================
# API ROUTES - SYSTEM STATUS (optimized: parallel fetch)
# ============================================================================

def _plural(count, singular, plural):
    return f"{count} {singular if count == 1 else plural}"


def _summarize(modules):
    """Status und Details für das Dashboard."""
    if not modules:
        # versions.json fehlt oder ist kaputt (load_versions liefert dann
        # leere Defaults) - nichts geprüft heißt nicht "alles aktuell"
        return {"status": "Warnung",
                "details": "Keine Module geprüft (versions.json prüfen)"}

    outdated_count = 0
    capped_count = 0
    deprecated_count = 0
    error_count = 0
    for module in modules:
        if module.get('deprecated'):
            deprecated_count += 1
        elif module.get('status') == 'outdated':
            outdated_count += 1
        elif module.get('status') == 'capped':
            capped_count += 1
        elif _check_failed(module):
            error_count += 1

    # Fehlgeschlagene Checks (Timeout, HTTP 403/5xx, keine Version) dürfen
    # nicht als "Alle Module aktuell" durchgehen
    details = []
    if deprecated_count:
        details.append(_plural(deprecated_count, 'Modul', 'Module') + " deprecated")
    if error_count:
        details.append(_plural(error_count, 'Check', 'Checks') + " fehlgeschlagen")
    if outdated_count:
        details.append(_plural(outdated_count, 'Update', 'Updates') + " verfügbar")
    if capped_count:
        details.append(_plural(capped_count, 'Modul', 'Module') + " gedeckelt")

    if deprecated_count or error_count:
        return {"status": "Warnung", "details": ", ".join(details)}
    if outdated_count:
        return {"status": "Info", "details": ", ".join(details)}
    if capped_count:
        # Gedeckelt heißt: kein Upgrade-Pfad, also nichts zu tun
        return {"status": "OK",
                "details": "Keine offenen Updates, " + ", ".join(details)}
    return {"status": "OK", "details": "Alle Module aktuell"}


@app.route('/api/system_status', methods=['GET'])
@limiter.limit("30 per minute")
def get_system_status():
    """Gibt eine Zusammenfassung des gesamten System-Status zurück.

    autoresearch-Pattern: Nutzt fetch_all_data() für paralleles Laden
    statt sequentieller Einzelabfragen.
    """
    try:
        all_data = fetch_all_data()
        return _data_response({
            "puppet": _summarize(all_data['modules']),
            "timestamp": all_data.get('fetched_at') or _utc_now(),
        }, all_data)
    except Exception:
        # 500 statt 200: sonst cachen Edge und Browser den Fehler minutenlang
        logger.exception("Error fetching system status")
        return jsonify({
            "puppet": {"status": "Error", "details": "Fehler beim Laden"},
            "timestamp": _utc_now(),
        }), 500

# ============================================================================
# API ROUTES - VERSION MANAGEMENT
# ============================================================================

@app.route('/api/versions', methods=['GET'])
@limiter.limit("30 per minute")
def get_versions():
    """Gibt die aktuellen installierten Versionen aus versions.json zurück."""
    versions = load_versions()
    return jsonify(versions)

# ============================================================================
# MAIN ROUTES - HTML PAGES
# ============================================================================

# Bekannte statische Seiten
_KNOWN_PAGES = {'', 'index.html', 'puppet.html'}

@app.route('/', defaults={'path': ''})
@app.route('/<path:path>')
@limiter.exempt
def serve(path):
    """Serve static HTML files. Returns 404 for unknown paths."""
    if path in _KNOWN_PAGES:
        filename = 'index.html' if path == '' else path
        return send_from_directory('public', filename)

    # Statische Dateien (CSS, JS, Bilder) direkt ausliefern. Kein
    # os.path.exists vorab: das lief relativ zum CWD statt zu public/ und
    # verriet über die abweichende 404-Antwort, ob eine Datei außerhalb von
    # public/ existiert (z.B. /..%2fserver.py). send_from_directory prüft
    # Traversal selbst.
    if path:
        try:
            return send_from_directory('public', path)
        except NotFound:
            pass

    return send_from_directory('public', 'index.html'), 404

# ============================================================================
# VERCEL EXPORT & LOCAL DEVELOPMENT
# ============================================================================
# Die Flask App wird automatisch von Vercel als WSGI-App erkannt.

if __name__ == '__main__':
    # Nur lokal. Der Werkzeug-Debugger bietet eine interaktive Python-Konsole
    # (Code-Ausführung) - daher standardmäßig aus und nur auf localhost.
    # Aktivieren mit FLASK_DEBUG=1, im LAN erreichbar mit HOST=0.0.0.0.
    app.run(debug=os.environ.get('FLASK_DEBUG') == '1',
            host=os.environ.get('HOST', '127.0.0.1'),
            port=int(os.environ.get('PORT', '5000')))
