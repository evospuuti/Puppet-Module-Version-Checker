// Gemeinsame Auswertung und Darstellung der Moduldaten (/api/modules) für
// Dashboard und Modulseite.

// Reihenfolge der Status-Leiste: was Aufmerksamkeit braucht, steht links
var KINDS = ['error', 'major', 'update', 'capped', 'current'];
var KIND_LABELS = {
    error: 'Fehler',
    major: 'Major-Update',
    update: 'Update',
    capped: 'Gedeckelt',
    current: 'Aktuell'
};

/**
 * Zerlegt die neueste Version in den unveränderten Anfang und den Teil ab der
 * ersten Abweichung: ('6.4.1', '6.6.1') -> { same: '6.', changed: '6.1' }.
 * major ist gesetzt, wenn schon die erste Stelle abweicht.
 */
function splitVersion(installed, latest) {
    var from = String(installed || '').split(/[.-]/);
    // Trennzeichen bleiben erhalten: ['6', '.', '6', '.', '1']
    var to = String(latest || '').split(/([.-])/);
    for (var i = 0; i < to.length; i += 2) {
        if (to[i] !== from[i / 2]) {
            return {
                same: to.slice(0, i).join(''),
                changed: to.slice(i).join(''),
                major: i === 0
            };
        }
    }
    return { same: to.join(''), changed: '', major: false };
}

function moduleKind(m) {
    if (m.deprecated) return 'error';
    if (m.status === 'current' || m.status === 'capped') return m.status;
    if (m.status !== 'outdated') return 'error'; // error, unknown
    // Mit Deckelung zählt die höchste erlaubte Version, nicht die neueste
    return splitVersion(m.serverVersion, m.allowedVersion || m.forgeVersion).major
        ? 'major' : 'update';
}

function moduleStatusText(m) {
    return m.deprecated ? 'Deprecated' : KIND_LABELS[moduleKind(m)];
}

function countKinds(modules) {
    var counts = { error: 0, major: 0, update: 0, capped: 0, current: 0 };
    modules.forEach(function(m) { counts[moduleKind(m)]++; });
    return counts;
}

// Gesamtstatus wie in /api/system_status: { status, kind, headline }
function summarizeModules(modules) {
    if (!modules.length) {
        return { status: 'Warnung', kind: 'error', headline: 'Keine Module geprüft' };
    }
    var counts = countKinds(modules);
    var updates = counts.major + counts.update;
    var deprecated = modules.filter(function(m) { return m.deprecated; }).length;
    var failed = counts.error - deprecated;

    var parts = [];
    if (updates) {
        parts.push(updates + ' von ' + modules.length +
            (updates === 1 ? ' Modulen hat ein Update' : ' Modulen haben ein Update'));
    }
    if (failed) parts.push(failed === 1 ? '1 Check fehlgeschlagen' : failed + ' Checks fehlgeschlagen');
    if (deprecated) parts.push(deprecated === 1 ? '1 Modul deprecated' : deprecated + ' Module deprecated');

    if (counts.error) return { status: 'Warnung', kind: 'error', headline: parts.join(', ') };
    if (updates) return { status: 'Info', kind: 'update', headline: parts.join(', ') };
    return {
        status: 'OK', kind: 'current',
        headline: counts.capped ? 'Keine offenen Updates' : 'Alle Module aktuell'
    };
}

// Status-Leiste (ein Segment pro Modul, nach Status gruppiert) samt Legende
function renderOverview(modules) {
    var strip = document.getElementById('statusStrip');
    var counts = countKinds(modules);
    var fragment = document.createDocumentFragment();

    KINDS.forEach(function(kind) {
        document.getElementById(kind + 'Count').textContent = counts[kind];
        if (!counts[kind]) return;
        var group = document.createElement('div');
        group.className = 'strip-group';
        // Gruppenbreite proportional zur Anzahl (CSSOM, von der CSP erlaubt)
        group.style.flexGrow = counts[kind];
        modules.forEach(function(m) {
            if (moduleKind(m) !== kind) return;
            var segment = document.createElement('span');
            segment.className = 'segment kind-' + kind;
            segment.title = m.name + ': ' + moduleStatusText(m) +
                (m.status === 'outdated' ? ' ' + m.serverVersion + ' auf ' +
                    (m.allowedVersion || m.forgeVersion) : '');
            group.appendChild(segment);
        });
        fragment.appendChild(group);
    });

    strip.textContent = '';
    strip.appendChild(fragment);
}
