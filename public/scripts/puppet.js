var modules = [];
var sortColumn = 'name';
var sortAsc = true;

var debouncedFilter = debounce(function() { renderTable(); }, 150);

document.addEventListener('DOMContentLoaded', function() {
    fetchModules(false);
    document.getElementById('refreshBtn').addEventListener('click', function() {
        // Manueller Refresh: Cache umgehen, vorhandene Daten bleiben sichtbar
        fetchModules(true);
    });
    document.getElementById('filter').addEventListener('input', debouncedFilter);
});

function fetchModules(force) {
    var btn = document.getElementById('refreshBtn');
    var ts = document.getElementById('lastUpdated');
    setBusy(btn, true);

    return fetchSWR('/api/modules',
        // onData: Daten anzeigen (cached oder frisch)
        function(data, isFresh, fetchedAt) {
            modules = (data || []).map(function(m) {
                // Suchtext einmal vorberechnen statt pro Tastendruck
                m._search = (m.name + ' ' + m.serverVersion + ' ' + m.forgeVersion).toLowerCase();
                return m;
            });
            renderTable();
            renderOverview(modules);
            renderUpdatedAt(ts, isFresh, fetchedAt);
        },
        // onError
        function(e, hadCache) {
            console.error(e);
            if (hadCache) {
                // Alte Daten stehen noch - Fehler nur in der Statuszeile zeigen
                renderUpdateError(ts, e);
                return;
            }
            document.getElementById('moduleTable').innerHTML =
                '<tr><td colspan="5"><div class="error-message">' + escapeHtml(getErrorMessage(e)) + '</div></td></tr>';
        },
        // onLoading: Skeleton statt Spinner
        function() {
            var table = document.getElementById('moduleTable');
            table.textContent = '';
            table.appendChild(createSkeletonRows(6, 5));
        },
        { force: !!force }
    ).then(function() { setBusy(btn, false); });
}

function sortBy(column) {
    if (sortColumn === column) {
        sortAsc = !sortAsc;
    } else {
        sortColumn = column;
        sortAsc = true;
    }
    renderTable();
}

function renderTable() {
    var filter = document.getElementById('filter').value.trim().toLowerCase();
    var filtered = filter
        ? modules.filter(function(m) { return m._search.indexOf(filter) !== -1; })
        : modules.slice();

    filtered.sort(function(a, b) {
        var cmp;
        // Wie die Leiste: was Aufmerksamkeit braucht, zuerst
        if (sortColumn === 'status') cmp = KINDS.indexOf(moduleKind(a)) - KINDS.indexOf(moduleKind(b));
        else if (sortColumn === 'tracked') cmp = compareText(a.serverVersion, b.serverVersion);
        else if (sortColumn === 'forge') cmp = compareText(a.forgeVersion, b.forgeVersion);
        else cmp = compareText(a.name, b.name);
        // Stabile Zweitsortierung nach Name
        if (cmp === 0) cmp = compareText(a.name, b.name);
        return sortAsc ? cmp : -cmp;
    });

    document.getElementById('moduleCount').textContent =
        filtered.length + (filtered.length === 1 ? ' Modul' : ' Module');
    updateSortHeaders();

    var fragment = document.createDocumentFragment();
    for (var i = 0; i < filtered.length; i++) {
        var m = filtered[i];
        // role: auf Mobile ordnet CSS die Zellen als Grid an, dabei verlieren
        // Tabellenelemente in manchen Browsern ihre Semantik
        var tr = document.createElement('tr');
        tr.setAttribute('role', 'row');
        tr.innerHTML =
            '<td role="cell" class="c-name"><span class="module-name">' + escapeHtml(m.name) + '</span>' + buildCapInfo(m) + '</td>' +
            '<td role="cell" class="c-installed">' + escapeHtml(m.serverVersion) + '</td>' +
            '<td role="cell" class="c-latest">' + buildLatest(m) + '</td>' +
            '<td role="cell" class="c-status"><span class="status kind-' + moduleKind(m) + '">' + moduleStatusText(m) + '</span></td>' +
            '<td role="cell" class="c-source"><a href="' + escapeHtml(m.url) + '" target="_blank" rel="noopener noreferrer">' + (m.url.indexOf('github.com') !== -1 ? 'GitHub' : 'Forge') + '</a></td>';
        fragment.appendChild(tr);
    }
    var table = document.getElementById('moduleTable');
    table.textContent = '';
    if (!filtered.length) {
        table.innerHTML = '<tr><td colspan="5" class="text-muted">Keine Module gefunden</td></tr>';
        return;
    }
    table.appendChild(fragment);
}

// Den Pfeil zeichnet CSS anhand von aria-sort
function updateSortHeaders() {
    var headers = document.querySelectorAll('th[data-sort]');
    for (var i = 0; i < headers.length; i++) {
        if (headers[i].getAttribute('data-sort') === sortColumn) {
            headers[i].setAttribute('aria-sort', sortAsc ? 'ascending' : 'descending');
        } else {
            headers[i].removeAttribute('aria-sort');
        }
    }
}

// Neueste Version; bei einem Update ist der geänderte Teil hervorgehoben
function buildLatest(m) {
    if (m.status !== 'outdated' && m.status !== 'current' && m.status !== 'capped') {
        return '<span class="text-muted">' + escapeHtml(m.error || 'Keine Version geliefert') + '</span>';
    }
    if (m.status !== 'outdated') return escapeHtml(m.forgeVersion);
    var v = splitVersion(m.serverVersion, m.forgeVersion);
    return escapeHtml(v.same) + '<strong>' + escapeHtml(v.changed) + '</strong>';
}

// Unter dem Modulnamen: erlaubter Bereich, wer deckelt und warum
function buildCapInfo(m) {
    if (!m.constraint && !(m.constrainedBy && m.constrainedBy.length) && !m.note) return '';
    var lines = [];
    if (m.constraint) {
        lines.push('Erlaubt ' + escapeHtml(m.constraint) +
            (m.allowedVersion ? ', höchste Version ' + escapeHtml(m.allowedVersion) : ''));
    }
    if (m.constrainedBy && m.constrainedBy.length) {
        lines.push('Gedeckelt durch ' + escapeHtml(m.constrainedBy.join(', ')));
    }
    if (m.note) lines.push(escapeHtml(m.note));
    return '<div class="cap-info">' + lines.join('<br>') + '</div>';
}
