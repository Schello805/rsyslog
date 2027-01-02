/* The app only deletes its local data; optional client commands are copied, never executed remotely. */
(() => {
    const byId = id => document.getElementById(id);
    const dialog = byId('remove-host-dialog');
    if (!dialog) return;

    let targets = [];
    let command = '';
    let commandLoadedFor = '';
    let busy = false;
    let generation = 0;

    const submit = byId('remove-host-submit');
    const cancelBtn = byId('remove-host-cancel');
    const closeBtn = byId('remove-host-close');
    const clientDetails = byId('remove-host-client-details');
    const copyBtn = byId('remove-host-copy');

    function syncState() {
        submit.disabled = busy || !targets.length;
        if (cancelBtn) cancelBtn.disabled = busy;
        if (closeBtn) closeBtn.disabled = busy;
    }

    function closeDialog() {
        if (!busy) dialog.close();
    }

    closeBtn?.addEventListener('click', closeDialog);
    cancelBtn?.addEventListener('click', closeDialog);
    dialog.addEventListener('cancel', event => { if (busy) event.preventDefault(); });

    async function parseJson(response) {
        let data;
        try { data = await response.json(); } catch (_) { throw Error('Serverantwort ungültig. Bitte erneut versuchen.'); }
        if (!response.ok) throw Error(typeof data.detail === 'string' ? data.detail : 'Löschen fehlgeschlagen.');
        return data;
    }

    window.openHostRemoval = hostOrList => {
        if (busy) return;
        ++generation;
        const list = (Array.isArray(hostOrList) ? hostOrList : [hostOrList]).filter(item => item && item.host);
        if (!list.length) return;
        targets = list;
        command = '';
        commandLoadedFor = '';

        const totalLogs = list.reduce((sum, h) => sum + (Number(h.log_count) || 0), 0);
        const titleEl = byId('remove-host-title');
        const identityEl = byId('remove-host-identity');
        const scopeEl = byId('remove-host-scope');
        const statusEl = byId('remove-host-status');

        if (list.length === 1) {
            const h = list[0];
            const label = h.display_host && h.display_host !== h.host ? `${h.display_host} (${h.host})` : h.host;
            titleEl.textContent = 'Gerät löschen';
            identityEl.textContent = label;
            scopeEl.textContent = `Entfernt dieses Gerät samt ${totalLogs.toLocaleString('de-DE')} gespeicherten Logs, Vorfällen, Überwachungsstatus und Anzeigenamen aus RSyslog Web.`;
            submit.textContent = 'Jetzt löschen';
            if (clientDetails) {
                clientDetails.hidden = false;
                clientDetails.open = false;
                byId('remove-host-command').textContent = 'Wird bei Bedarf geladen …';
                if (copyBtn) copyBtn.disabled = true;
            }
        } else {
            titleEl.textContent = `${list.length} Geräte löschen`;
            const preview = list.slice(0, 8).map(h => (h.display_host && h.display_host !== h.host ? `${h.display_host} (${h.host})` : h.host)).join(', ');
            identityEl.textContent = list.length > 8 ? `${preview} … (+${list.length - 8} weitere)` : preview;
            scopeEl.textContent = `Entfernt alle ${list.length} ausgewählten Geräte samt insgesamt ${totalLogs.toLocaleString('de-DE')} gespeicherten Logs, Vorfällen, Überwachungsstatus und Anzeigenamen.`;
            submit.textContent = `${list.length} Geräte jetzt löschen`;
            if (clientDetails) {
                clientDetails.open = false;
                clientDetails.hidden = true;
            }
        }

        statusEl.textContent = '';
        syncState();
        dialog.showModal();
        submit.focus?.();
    };

    clientDetails?.addEventListener('toggle', async () => {
        if (!clientDetails.open || targets.length !== 1) return;
        const hostIp = targets[0].host;
        if (commandLoadedFor === hostIp) return;
        const reqGen = generation;
        byId('remove-host-command').textContent = 'Deinstallationsbefehl wird geladen …';
        if (copyBtn) copyBtn.disabled = true;
        try {
            const data = await parseJson(await fetch(`/api/hosts/removal?host=${encodeURIComponent(hostIp)}`, { cache: 'no-store' }));
            if (reqGen !== generation) return;
            commandLoadedFor = hostIp;
            command = data.uninstall_command || '';
            byId('remove-host-command').textContent = command || 'Serveradresse nicht ermittelbar. Deinstallationsskript mit --server ADRESSE aufrufen.';
            if (copyBtn) copyBtn.disabled = !command;
        } catch (error) {
            if (reqGen === generation) byId('remove-host-command').textContent = error.message;
        }
    });

    copyBtn?.addEventListener('click', async () => {
        if (!command) return;
        byId('remove-host-status').textContent = await copyText(command)
            ? 'Befehl kopiert. Optional auf dem Linux-Client ausführen.'
            : 'Bitte den Befehl markieren und manuell kopieren.';
    });

    submit.addEventListener('click', async () => {
        if (busy || !targets.length) return;
        busy = true;
        syncState();
        byId('remove-host-status').textContent = targets.length === 1 ? 'Gerät wird gelöscht …' : `${targets.length} Geräte werden gelöscht …`;
        const controller = new AbortController();
        const timer = setTimeout(() => controller.abort(), 25000);
        try {
            const hostIps = targets.map(h => h.host);
            const data = await parseJson(await fetch('/api/hosts/remove-batch', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json', 'X-RSyslog-Action': 'remove-host' },
                body: JSON.stringify({ hosts: hostIps }),
                signal: controller.signal,
            }));
            busy = false;
            syncState();
            dialog.close();
            window.dispatchEvent(new CustomEvent('rsyslog-host-removed', {
                detail: {
                    host: hostIps[0],
                    hosts: data.hosts || hostIps,
                    deleted_logs: data.deleted_logs || 0,
                    background_cleanup: Boolean(data.background_cleanup),
                },
            }));
        } catch (error) {
            byId('remove-host-status').textContent = error?.name === 'AbortError'
                ? 'Zeitüberschreitung beim Löschen. Bitte Verbindung prüfen und erneut versuchen.'
                : error.message;
        } finally {
            clearTimeout(timer);
            busy = false;
            syncState();
        }
    });
})();
