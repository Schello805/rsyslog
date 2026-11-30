(() => {
    const el=id=>document.getElementById(id);
    let page=1, controller=null, startedAt=0, pending=false, refresh;
    async function load(force=false) {
        if(location.hash!=='#incidents' || document.hidden)return;
        const stale=controller && (Date.now()-startedAt>22000);
        if(controller){
            if(!force && !stale){pending=true;return;}
            controller.abort();
            controller=null;
        }
        const active=new AbortController();
        controller=active; startedAt=Date.now();
        const timer=setTimeout(()=>active.abort(),20000);
        try {
            const response=await fetch('/api/incidents?'+new URLSearchParams({state:el('incident-state').value,search:el('incident-search').value,page}),{cache:'no-store',signal:active.signal});
            if(!response.ok)throw Error('Vorfälle konnten nicht geladen werden.');
            const data=await response.json();
            if(controller!==active)return;
            const tbody=el('incident-rows'); tbody.replaceChildren();
            const maximum=Math.max(1,Math.ceil(data.total/data.per_page));
            if(page>maximum){page=maximum;pending=true;return;}
            const ignoredNote = data.ignored_count ? ` · ${data.ignored_count} stummgeschaltet` : '';
            el('incident-result-status').textContent=`${data.total} ${data.total===1?'passender Vorfall':'passende Vorfälle'} · ${data.open_count} insgesamt offen${ignoredNote} · Seite ${data.page}`;
            el('incident-prev').disabled=page<=1; el('incident-next').disabled=page*data.per_page>=data.total;
            if(!data.incidents.length){const row=document.createElement('tr'),td=document.createElement('td');td.colSpan=4;td.textContent='Keine passenden Vorfälle.';row.append(td);tbody.append(row);}
            for(const item of data.incidents){
                const row=document.createElement('tr');
                function cell(text){const td=document.createElement('td');td.textContent=text;row.append(td);return td;}
                const first=cell('');
                const heading=document.createElement('p');heading.className='font-semibold level-caption '+severityClass(item.level);heading.textContent=`${item.level} · ${item.display_host} · ${item.app}`;
                const message=document.createElement('p');message.className='text-xs mt-2';message.style.cssText='max-width:520px;white-space:pre-wrap;overflow-wrap:anywhere';message.textContent=item.message;
                const jump=document.createElement('button');jump.type='button';jump.className='text-xs text-sky-700 hover:underline mt-1.5';jump.textContent='Passende Logs ansehen →';
                jump.addEventListener('click',()=>{if(typeof openLogFilter==='function')openLogFilter('ALL',item.host,'ALL',item.app);});
                first.append(heading,message,jump);
                cell(item.occurrences.toLocaleString('de-DE'));
                cell(`${new Date(item.first_seen).toLocaleString('de-DE')} / ${new Date(item.last_seen).toLocaleString('de-DE')}`);
                let statusLabel = item.status==='open' ? 'Offen' : (item.status==='ignored' ? 'Dauerhaft ignoriert' : 'Erledigt');
                if (item.status==='ignored' && item.muted_until) {
                    statusLabel = `Stumm bis ${new Date(item.muted_until * 1000).toLocaleString('de-DE', {day:'2-digit',month:'2-digit',hour:'2-digit',minute:'2-digit'})}`;
                }
                const actions=cell('');
                const statusBadge=document.createElement('span');
                statusBadge.className='block font-medium text-xs '+(item.status==='open'?'text-amber-800':item.status==='ignored'?'text-slate-500':'text-emerald-700');
                statusBadge.textContent=statusLabel;
                actions.append(statusBadge);

                const btnGroup=document.createElement('div');
                btnGroup.className='flex flex-wrap gap-x-3 gap-y-1 mt-2 text-xs';
                async function updateState(payload, triggerBtn) {
                    triggerBtn.disabled=true;
                    try{
                        const res=await fetch('/api/incidents/'+encodeURIComponent(item.fingerprint),{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(payload)});
                        if(!res.ok)throw Error('Status konnte nicht gespeichert werden.');
                        await load(true);
                        if(typeof fetchStats==='function')fetchStats({force:true});
                    }catch(error){el('incident-result-status').textContent=error.message;triggerBtn.disabled=false;}
                }
                if (item.status==='open') {
                    const resolveBtn=document.createElement('button');resolveBtn.type='button';resolveBtn.className='text-sky-700 hover:underline';resolveBtn.textContent='Als erledigt markieren';
                    resolveBtn.addEventListener('click',()=>updateState({status:'resolved'},resolveBtn));
                    const mute24Btn=document.createElement('button');mute24Btn.type='button';mute24Btn.className='text-amber-700 hover:underline';mute24Btn.textContent='24 h stumm';
                    mute24Btn.addEventListener('click',()=>updateState({status:'ignored',mute_hours:24},mute24Btn));
                    const ignoreBtn=document.createElement('button');ignoreBtn.type='button';ignoreBtn.className='text-slate-600 hover:underline';ignoreBtn.textContent='Dauerhaft ignorieren';
                    ignoreBtn.addEventListener('click',()=>updateState({status:'ignored'},ignoreBtn));
                    btnGroup.append(resolveBtn, mute24Btn, ignoreBtn);
                } else {
                    const reopenBtn=document.createElement('button');reopenBtn.type='button';reopenBtn.className='text-sky-700 hover:underline';reopenBtn.textContent='Wieder öffnen';
                    reopenBtn.addEventListener('click',()=>updateState({status:'open'},reopenBtn));
                    btnGroup.append(reopenBtn);
                    if (item.status==='resolved') {
                        const ignoreBtn=document.createElement('button');ignoreBtn.type='button';ignoreBtn.className='text-slate-600 hover:underline';ignoreBtn.textContent='Dauerhaft ignorieren';
                        ignoreBtn.addEventListener('click',()=>updateState({status:'ignored'},ignoreBtn));
                        btnGroup.append(ignoreBtn);
                    }
                }
                actions.append(btnGroup);
                tbody.append(row);
            }
        }catch(error){if(controller===active)el('incident-result-status').textContent=error.message;}
        finally{clearTimeout(timer);if(controller===active){controller=null;startedAt=0;if(pending){pending=false;load();}}}
    }
    el('incident-search').addEventListener('input',()=>{clearTimeout(refresh);page=1;refresh=setTimeout(()=>load(true),250);});
    el('incident-state').addEventListener('change',()=>{page=1;load(true);});
    el('incident-prev').addEventListener('click',()=>{page=Math.max(1,page-1);load(true);});
    el('incident-next').addEventListener('click',()=>{page++;load(true);});
    window.addEventListener('hashchange',()=>load(true));
    window.addEventListener('rsyslog-tab-resumed',(e)=>load(Boolean(e.detail?.wake)));
    load();
    setInterval(()=>{if(!document.hidden)load();},10000);
})();
