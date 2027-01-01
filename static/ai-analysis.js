/* Keys are write-only; model output is always rendered as plain text. */
(() => {
    const byId = id => document.getElementById(id);
    async function api(path, body, signal) {
        const response = await fetch(`/api/ai/${path}`, body === undefined ? {cache: 'no-store', signal} : {
            method: 'POST', signal, headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)
        });
        const data = await response.json();
        if (!response.ok) throw new Error(typeof data.detail === 'string' ? data.detail : 'Eingaben prüfen oder erneut versuchen.');
        return data;
    }
    const CUSTOM_VALUE = '__custom__';
    function getSelectedModel(provider) {
        const sel = byId(`ai-${provider}-model`);
        if (!sel) return '';
        if (sel.tagName === 'SELECT' && sel.value === CUSTOM_VALUE) {
            return (byId(`ai-${provider}-model-custom`)?.value || '').trim();
        }
        return sel.value.trim();
    }
    function syncCustomModelInput(provider) {
        const sel = byId(`ai-${provider}-model`);
        const customInput = byId(`ai-${provider}-model-custom`);
        if (!sel || !customInput || sel.tagName !== 'SELECT') return;
        const isCustom = sel.value === CUSTOM_VALUE;
        customInput.hidden = !isCustom;
        if (isCustom && !customInput.value) customInput.focus();
    }
    function populateModelSelect(provider, currentModel, models, { configured = false, errorMsg = '' } = {}) {
        const sel = byId(`ai-${provider}-model`);
        const hint = byId(`ai-${provider}-models-hint`);
        const customInput = byId(`ai-${provider}-model-custom`);
        if (!sel) return;
        if (sel.tagName !== 'SELECT') {
            sel.value = currentModel || '';
            return;
        }
        sel.replaceChildren();
        const list = Array.isArray(models) ? models : [];
        const hasCurrentInList = Boolean(currentModel) && list.some(m => m.id === currentModel);

        if (currentModel && !hasCurrentInList) {
            const savedOpt = new Option(
                list.length ? `${currentModel} (gespeichert – nicht in Anbieterliste)` : currentModel,
                currentModel
            );
            sel.add(savedOpt);
        }

        const currentGroup = list.filter(m => m.group !== 'snapshot');
        const snapshotGroup = list.filter(m => m.group === 'snapshot');
        if (currentGroup.length) {
            const grp = document.createElement('optgroup');
            grp.label = 'Aktuelle Modelle';
            for (const m of currentGroup) grp.append(new Option(m.label || m.id, m.id));
            sel.append(grp);
        }
        if (snapshotGroup.length) {
            const grp = document.createElement('optgroup');
            grp.label = 'Weitere Versionen & Snapshots';
            for (const m of snapshotGroup) grp.append(new Option(m.label || m.id, m.id));
            sel.append(grp);
        }

        sel.add(new Option('Eigene Modell-ID manuell eingeben …', CUSTOM_VALUE));

        if (currentModel) {
            sel.value = currentModel;
        } else if (list.length) {
            sel.value = list[0].id;
        }
        if (customInput) customInput.hidden = (sel.value !== CUSTOM_VALUE);

        if (hint) {
            hint.className = 'text-xs mt-1 text-slate-500';
            if (errorMsg) {
                hint.className = 'text-xs mt-1 text-rose-700';
                hint.textContent = errorMsg;
            } else if (!configured && !list.length) {
                hint.textContent = 'API-Key oben eintragen, um die aktuellen Modelle automatisch zu laden.';
            } else if (list.length && currentModel && !hasCurrentInList) {
                hint.className = 'text-xs mt-1 text-amber-700 font-medium';
                hint.textContent = `Gespeichertes Modell „${currentModel}“ wurde beim Anbieter nicht gefunden – bitte ein verfügbares Modell aus dem Dropdown wählen.`;
            } else if (list.length) {
                hint.textContent = `${list.length} aktuelle Modelle live vom Anbieter geladen.`;
            } else {
                hint.textContent = 'Keine kompatiblen Textmodelle vom Anbieter gemeldet.';
            }
        }
    }
    async function loadProviderModels(provider, { refresh = false, currentModel = '' } = {}) {
        const sel = byId(`ai-${provider}-model`);
        const hint = byId(`ai-${provider}-models-hint`);
        const refreshBtn = byId(`ai-refresh-${provider}`);
        if (!sel || sel.tagName !== 'SELECT') return;
        const preserveModel = currentModel || (sel.value !== CUSTOM_VALUE ? sel.value : '') || '';
        const typedKey = (byId(`ai-${provider}-key`)?.value || '').trim();
        if (hint) {
            hint.className = 'text-xs mt-1 text-slate-500';
            hint.textContent = 'Lade verfügbare Modelle vom Anbieter …';
        }
        if (refreshBtn) refreshBtn.disabled = true;
        try {
            const data = await api('models', { provider, key: typedKey, refresh });
            const chosen = preserveModel || data.current_model || '';
            populateModelSelect(provider, chosen, data.models || [], { configured: Boolean(data.configured) });
        } catch (error) {
            populateModelSelect(provider, preserveModel, [], { configured: true, errorMsg: error.message });
        } finally {
            if (refreshBtn) refreshBtn.disabled = false;
        }
    }
    function settingsStatus(data) {
        for (const provider of ['openai', 'gemini']) {
            byId(`ai-${provider}-status`).textContent = data[provider].configured ? 'Schlüssel gespeichert' : 'Kein Schlüssel gespeichert';
            const keyField = byId(`ai-${provider}-key`);
            keyField.value = '';
            // A placeholder signals saved credentials without submitting a dummy key.
            keyField.placeholder = data[provider].configured ? '********' : 'Neuen Schlüssel eingeben';
            keyField.setAttribute('aria-describedby', `ai-${provider}-status`);
            byId(`ai-${provider}-delete`).checked = false;
            populateModelSelect(provider, data[provider].model, [], { configured: data[provider].configured });
            if (data[provider].configured) {
                loadProviderModels(provider, { currentModel: data[provider].model });
            }
        }
    }
    if (byId('ai-save')) {
        for (const provider of ['openai','gemini']) {
            const sel = byId(`ai-${provider}-model`);
            if (sel && sel.tagName === 'SELECT') {
                sel.addEventListener('change', () => syncCustomModelInput(provider));
            }
            const refreshBtn = byId(`ai-refresh-${provider}`);
            if (refreshBtn) {
                refreshBtn.addEventListener('click', () => loadProviderModels(provider, { refresh: true }));
            }
            const keyField = byId(`ai-${provider}-key`);
            if (keyField) {
                keyField.addEventListener('change', () => {
                    if (keyField.value.trim()) loadProviderModels(provider, { refresh: true });
                });
            }
            byId(`ai-check-${provider}`).addEventListener('click', async () => {
                const button = byId(`ai-check-${provider}`); button.disabled = true;
                const selectedModel = getSelectedModel(provider);
                const typedKey = (byId(`ai-${provider}-key`)?.value || '').trim();
                byId('ai-settings-result').textContent = 'Prüfe Schlüssel und gewähltes Modell (max. 12 Sekunden) …';
                try {
                    const data = await api('check', { provider, model: selectedModel, key: typedKey });
                    byId('ai-settings-result').textContent = data.message;
                }
                catch (error) { byId('ai-settings-result').textContent = error.message; }
                finally { button.disabled = false; }
            });
        }
        api('settings').then(settingsStatus).catch(error => {byId('ai-settings-result').textContent = error.message;});
        byId('ai-save').addEventListener('click', async () => {
            const button = byId('ai-save'); button.disabled = true;
            try {
                const body = {};
                for (const provider of ['openai', 'gemini']) body[provider] = {
                    key: byId(`ai-${provider}-key`).value.trim(), model: getSelectedModel(provider),
                    delete: byId(`ai-${provider}-delete`).checked
                };
                settingsStatus(await api('settings', body));
                byId('ai-settings-result').textContent = 'KI-Einstellungen gespeichert.';
            } catch (error) {byId('ai-settings-result').textContent = error.message;}
            finally {button.disabled = false;}
        });
    }
    if (!byId('ai-open')) return;
    function updateSetupLink(settings) {
        const ready = ['openai', 'gemini'].some(provider => settings[provider]?.configured && settings[provider]?.model);
        byId('ai-setup').hidden = ready;
    }
    async function refreshSetupLink() {
        try { updateSetupLink(await api('settings')); }
        catch { byId('ai-setup').hidden = false; }
    }
    refreshSetupLink();
    window.addEventListener('focus', refreshSetupLink);
    window.addEventListener('pageshow', event => { if (event.persisted) refreshSetupLink(); });
    let token = null, loading = false, hasCachedAnalysis = false, manualPrompt = '', previewRequest = 0;
    let previewController = null;
    let modalContext = null; // { log, mode: 'single' | 'host24h' } when opened from Log-Details modal
    const dialog = byId('ai-dialog');
    byId('ai-close').addEventListener('click', () => dialog.close());
    dialog.addEventListener('close', () => { if (previewController) { previewController.abort(); previewController = null; } });
    function syncScopeUi() {
        const scopeBar = byId('ai-modal-scope-bar');
        const limitWrap = byId('ai-sample-limit-wrap');
        const titleEl = byId('ai-dialog-title');
        const singleBtn = byId('ai-scope-single');
        const hostBtn = byId('ai-scope-host');
        if (!modalContext) {
            if (scopeBar) scopeBar.hidden = true;
            if (limitWrap) limitWrap.hidden = false;
            if (titleEl) titleEl.textContent = 'Warnungen analysieren';
            return;
        }
        const hostDisplay = modalContext.log.display_host && modalContext.log.display_host !== modalContext.log.host
            ? `${modalContext.log.display_host} (${modalContext.log.host})`
            : (modalContext.log.host || 'Host');
        if (titleEl) titleEl.textContent = modalContext.mode === 'single' ? 'Einzelne Meldung mit KI analysieren' : `Warnungen von ${hostDisplay} analysieren`;
        if (scopeBar) scopeBar.hidden = false;
        if (hostBtn) {
            hostBtn.textContent = `Alle Warnungen von ${modalContext.log.display_host || modalContext.log.host} (24 h)`;
            hostBtn.setAttribute('aria-pressed', modalContext.mode === 'host24h' ? 'true' : 'false');
        }
        if (singleBtn) singleBtn.setAttribute('aria-pressed', modalContext.mode === 'single' ? 'true' : 'false');
        if (limitWrap) limitWrap.hidden = (modalContext.mode === 'single');
    }
    function renderAnalysis(data) {
        const when = new Date(data.created_at * 1000).toLocaleString('de-DE');
        byId('ai-result-status').textContent = `${data.cached ? 'Gespeicherte' : 'Neue'} Analyse · ${when} · ${data.provider} · ${data.model} · ${data.count} ${data.count === 1 ? 'Meldung' : 'Meldungen'}${data.incomplete ? ' · Antwort gekürzt.' : ''}${data.cache_saved === false ? ' · Nicht gespeichert; Speicher prüfen oder Antwort unvollständig.' : ''}`;
        byId('ai-result').textContent = data.analysis;
        if (byId('ai-result-wrap')) byId('ai-result-wrap').hidden = !data.analysis;
        hasCachedAnalysis = data.cache_saved;
        byId('ai-send').textContent = hasCachedAnalysis ? 'Erneut analysieren (neuer API-Aufruf)' : 'Vorschau senden & analysieren';
    }
    async function loadCached() {
        const currentToken = token, provider = byId('ai-provider').value;
        hasCachedAnalysis = false;
        byId('ai-result').textContent = ''; byId('ai-result-status').textContent = '';
        if (byId('ai-result-wrap')) byId('ai-result-wrap').hidden = true;
        byId('ai-send').textContent = 'Vorschau senden & analysieren';
        if (!currentToken || loading) return;
        try {
            const data = await api('cached', {provider, token: currentToken});
            if (token !== currentToken || provider !== byId('ai-provider').value || loading) return;
            if (data.cached) renderAnalysis(data);
        } catch (error) { byId('ai-result-status').textContent = error.message; }
    }
    byId('ai-provider').addEventListener('change', loadCached);
    byId('ai-copy').addEventListener('click', async () => {
        if (!manualPrompt) return;
        const copied = await copyText(manualPrompt);
        byId('ai-copy-status').textContent = copied ? 'Meldungen mit Analyseauftrag kopiert. Du kannst sie jetzt manuell in deine KI einfügen.' : 'Kopieren nicht möglich. Bitte den Vorschautext markieren und manuell kopieren.';
    });

    async function loadPreview() {
        if (loading) return;
        const request = ++previewRequest;
        if (previewController) previewController.abort();
        const controller = new AbortController();
        previewController = controller;
        let timedOut = false;
        const previewTimer = setTimeout(() => { timedOut = true; controller.abort(); }, 20000);
        syncScopeUi();
        token = null; hasCachedAnalysis = false; manualPrompt = '';
        byId('ai-copy').disabled = true; byId('ai-copy-status').textContent = '';
        byId('ai-send').disabled = true;
        byId('ai-result').textContent = '';
        byId('ai-result-status').textContent = '';
        if (byId('ai-result-wrap')) byId('ai-result-wrap').hidden = true;
        byId('ai-preview').textContent = '';
        byId('ai-empty-hint').hidden = true; byId('ai-clear-level').hidden = true;
        byId('ai-summary').textContent = 'Vorschau wird geladen …';
        if (!dialog.open) dialog.showModal();
        try {
            const body = {};
            const isSingle = modalContext && modalContext.mode === 'single';
            if (isSingle) {
                const rawId = Number(modalContext.log?.id);
                if (Number.isInteger(rawId) && rawId > 0) {
                    body.log_id = rawId;
                } else {
                    body.host = modalContext.log?.host || 'ALL';
                    body.app = modalContext.log?.app || 'ALL';
                    body.search = String(modalContext.log?.message || '').slice(0, 200);
                    body.limit = 25;
                }
            } else if (modalContext && modalContext.mode === 'host24h') {
                body.level = 'ALL';
                body.host = modalContext.log?.host || 'ALL';
                body.app = 'ALL';
                body.search = '';
                body.hours = 24;
                body.limit = Number(byId('ai-sample-limit').value);
            } else {
                for (const name of ['level', 'host', 'app', 'search']) body[name] = byId(`filter-${name}`).value;
                const sinceVal = byId('filter-since')?.value || '';
                const untilVal = byId('filter-until')?.value || '';
                if (sinceVal && !isNaN(new Date(sinceVal).getTime())) body.since = new Date(sinceVal).toISOString();
                if (untilVal && !isNaN(new Date(untilVal).getTime())) body.until = new Date(untilVal).toISOString();
                const period = byId('filter-period').value;
                if (period !== 'ALL' && !body.since && !body.until) body.hours = Number(period);
                body.exclude_hosts = Array.from(excludedHosts);
                if (typeof excludedLevels !== 'undefined') body.exclude_levels = Array.from(excludedLevels);
                body.limit = Number(byId('ai-sample-limit').value);
            }
            const [preview, settings] = await Promise.all([api('preview', body, controller.signal), api('settings', undefined, controller.signal)]);
            if (request !== previewRequest) return;
            updateSetupLink(settings);
            manualPrompt = preview.manual_prompt || '';
            byId('ai-copy').disabled = !manualPrompt;
            token = preview.token;
            byId('ai-summary').textContent = isSingle && preview.groups === 1
                ? `Ausgewählte Einzelmeldung (${preview.count}× in den letzten 24 h auf diesem Host aufgetreten). Texte ggf. bereinigt. Vorschau 10 Minuten gültig.`
                : `${preview.count} von ${preview.total} passenden Warnungen/Fehlern, ${preview.groups || preview.count} unterschiedliche Meldungen. Wiederholungen zusammengefasst, Texte ggf. gekürzt. Vorschau 10 Minuten gültig.`;
            byId('ai-preview').textContent = preview.preview;
            if (!preview.count) {
                const blockedLevel = !modalContext && ['INFO', 'NOTICE', 'DEBUG'].includes((body.level || '').toUpperCase());
                byId('ai-empty-hint').hidden = false;
                byId('ai-empty-hint').textContent = modalContext
                    ? 'Für diesen Host wurden in den letzten 24 Stunden keine Warnungen, Fehler oder kritischen Meldungen gefunden.'
                    : (blockedLevel
                        ? `Der aktive Schweregradfilter „${body.level}“ schließt alle analysierbaren Meldungen aus. Die KI analysiert WARN, ERROR und kritische Meldungen. Du kannst nur diesen Filter aufheben; Host, Dienst, Suchtext, Zeitraum und Host-Ausschlüsse bleiben erhalten.`
                        : 'Für die aktuellen Filter gibt es keine Warnungen, Fehler oder kritischen Meldungen. Bitte prüfe Host, Dienst, Suchtext, Zeitraum und Host-Ausschlüsse in der Logansicht. Es wurde keine Anfrage an den KI-Anbieter gesendet.');
                byId('ai-clear-level').hidden = !blockedLevel;
            }

            for (const option of byId('ai-provider').options) {
                const cfg = settings[option.value];
                option.disabled = !cfg.configured || !cfg.model;
                option.textContent = `${option.value === 'openai' ? 'OpenAI' : 'Gemini'}${option.disabled ? ' – bitte einrichten' : ` · ${cfg.model}`}`;
            }
            const available = Array.from(byId('ai-provider').options).find(option => !option.disabled);
            if (available) byId('ai-provider').value = available.value;
            else byId('ai-result-status').textContent = 'Bitte zuerst unter Einstellungen → KI-Analyse einen API-Schlüssel und eine Modell-ID speichern.';
            byId('ai-send').disabled = !token || !available;
            if (token && available) await loadCached();
        } catch (error) {
            if (request !== previewRequest) return;
            if (error && error.name === 'AbortError' && !timedOut) return;
            byId('ai-summary').textContent = timedOut
                ? 'Zeitüberschreitung beim Laden der Vorschau. Bitte Umfang wechseln oder Dialog erneut öffnen.'
                : error.message;
        } finally {
            clearTimeout(previewTimer);
            if (previewController === controller) previewController = null;
        }
    }
    byId('ai-clear-level').addEventListener('click', () => {
        byId('filter-level').value = 'ALL';
        fetchLogs(1);
        loadPreview();
    });
    const openFromToolbar = () => { modalContext = null; loadPreview(); };
    byId('ai-open').addEventListener('click', openFromToolbar);
    byId('ai-copy-open').addEventListener('click', openFromToolbar);
    byId('ai-sample-limit').addEventListener('change', loadPreview);
    if (byId('ai-scope-single')) {
        byId('ai-scope-single').addEventListener('click', () => {
            if (!modalContext || loading) return;
            modalContext.mode = 'single';
            loadPreview();
        });
    }
    if (byId('ai-scope-host')) {
        byId('ai-scope-host').addEventListener('click', () => {
            if (!modalContext || loading) return;
            modalContext.mode = 'host24h';
            loadPreview();
        });
    }
    window.openModalAiAnalysis = log => {
        if (!log || loading) return;
        modalContext = { log, mode: 'single' };
        loadPreview();
    };
    byId('ai-send').addEventListener('click', async () => {
        if (loading || !token) return;
        loading = true; byId('ai-send').disabled = true;
        byId('ai-provider').disabled = true; byId('ai-sample-limit').disabled = true;
        byId('ai-result').textContent = '';
        const started = Date.now();
        const progress = () => {byId('ai-result-status').textContent = `Analyse läuft seit ${Math.floor((Date.now() - started) / 1000)} Sekunden · warte auf Anbieter (max. 60 Sekunden) …`;};
        progress();
        const timer = setInterval(progress, 1000);
        try {
            const data = await api('analyze', {provider: byId('ai-provider').value, token, refresh: Boolean(hasCachedAnalysis)}, AbortSignal.timeout(70000));
            renderAnalysis(data);
        } catch (error) {byId('ai-result-status').textContent = ['TimeoutError', 'AbortError'].includes(error.name) ? 'Zeitüberschreitung. Verbindung zum Server prüfen und Analyse erneut starten.' : error.message;}
        finally {clearInterval(timer); loading = false; byId('ai-send').disabled = false; byId('ai-provider').disabled = false; byId('ai-sample-limit').disabled = false;}
    });
})();
