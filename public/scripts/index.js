document.addEventListener('DOMContentLoaded', loadStatus);

function loadStatus() {
    var headline = document.getElementById('statusHeadline');
    var status = document.getElementById('puppetStatus');
    var updated = document.getElementById('lastUpdated');

    // Alles aus /api/modules: Überschrift und Leiste stammen so immer aus
    // demselben Abruf (die API-Endpoints sind getrennt gecacht)
    fetchSWR('/api/modules',
        // onData: Daten anzeigen (cached oder frisch)
        function(modules, isFresh, fetchedAt) {
            var summary = summarizeModules(modules);
            headline.textContent = summary.headline;
            status.textContent = summary.status;
            status.className = 'status kind-' + summary.kind;
            renderOverview(modules);
            renderUpdatedAt(updated, isFresh, fetchedAt);
        },
        // onError
        function(e, hadCache) {
            console.error(e);
            renderUpdateError(updated, e);
            // Alte Daten bleiben stehen, der Fehler steht in der Statuszeile
            if (!hadCache) headline.textContent = 'Status nicht abrufbar';
        }
    );
}
