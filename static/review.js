const Review = (() => {
    const $ = id => document.getElementById(id);
    const labels = {new:'Neu', working:'In Bearbeitung', done:'Erledigt', ignored:'Ignoriert'};
    const selected = new Set(), cursors = new Map(), pages = new Map();
    let rows = [], generation = 0, counter, lastKey = '';
    function button(text, fn) {
        const b = document.createElement('button');
        b.type='button'; b.textContent=text;
        b.onclick=e=>{e.stopPropagation();fn(e)};
        return b;
    }
    async function api(path, body, signal) {
        const r = await fetch('/api/review/'+path, {method:body?'POST':'GET',signal,
            headers:{'Content-Type':'application/json','X-RSyslog-Action':'review'},body:JSON.stringify(body)});
        if (!r.ok) throw Error((await r.json()).detail || 'Anfrage fehlgeschlagen');
        return r.json();
    }
    const multi = ['host','app','level'];
    function choices(){
        for(const key of multi){
            const dest=$('many-'+key), old=new Set([...dest.selectedOptions].map(o=>o.value));
            dest.replaceChildren();
            for(const o of $('filter-'+key).options){
                if(['ALL','ERROR_CRITICAL'].includes(o.value)) continue;
                const v=o.value==='CRITICAL_ALL'?'CRITICAL':o.value;
                if(v) dest.add(new Option(o.text,v,false,old.has(v)));
            }
        }
    }
    function reset(){
        for(const k of multi) $('many-'+k).selectedIndex=-1;
        $('omit-text').value=''; $('review-state').value='all'; $('quiet').checked=true;
    }
    function refresh(){fetchLogs(1)}
    function selection(){
        $('bulk').hidden=!selected.size;
        $('selection-count').textContent=selected.size+' ausgewählt';
    }
    async function edit(ids, patch){
        try {
            await api('edit',{ids,...patch});
            selected.clear();selection();pages.clear();
            closeDetailModal();fetchLogs(currentPage);
        } catch(e){showToast(e.message,'error')}
    }
    async function rules(body){
        try {
            const list=[...(await api('rules',body))].sort((a,b)=>`${a.host} ${a.app} ${a.message}`.localeCompare(`${b.host} ${b.app} ${b.message}`,'de',{numeric:true,sensitivity:'base'}));
            $('quiet-list').replaceChildren();
            for(const rule of list){
                const line=document.createElement('div');
                line.textContent=(rule.action==='discard'?'Verwerfen':'Ausblenden')+' · '+rule.host+' / '+rule.app+' · '+rule.message.slice(0,120)+' ';
                line.append(button('Regel entfernen',()=>rules({id:rule.id,action:'remove'})));
                $('quiet-list').append(line);
            }
            if(!list.length) $('quiet-list').textContent='Keine eigenen Regeln';
            if(body){pages.clear();refresh()}
        }catch(e){showToast(e.message,'error')}
    }
    function menu(e,log){
        e.preventDefault(); activeModalLog=log;
        const box=$('review-menu');box.replaceChildren();
        const actions={'Details öffnen':()=>openDetailModal(log),'Nur dieser Host':modalFilterHost,'Host ausschließen':modalExcludeHost,
            'Nur dieser Dienst':modalFilterApp,'Ähnliche Meldungen':modalSearchSimilar,'Alarmregel erstellen':modalCreateAlertRule,
            'Mit KI analysieren':modalAnalyzeWithAi,'Meldung kopieren':copyModalMessage,
            'Ignoriert markieren':()=>edit([log.id],{state:'ignored'}),
            'Immer ausblenden':()=>rules({id:log.id,action:'hide'}),
            'Künftig verwerfen':()=>{if(confirm('Identische neue Meldungen von '+log.host+' / '+log.app+' unwiderruflich vor Speicherung und Alarmierung verwerfen?'))rules({id:log.id,action:'discard'})}};
        for(const [name,fn] of Object.entries(actions)) box.append(button(name,()=>{box.hidden=true;fn()}));
        box.hidden=false;box.style.left=Math.max(0,Math.min(e.clientX,innerWidth-box.offsetWidth-8))+'px';
        box.style.top=Math.max(0,Math.min(e.clientY,innerHeight-box.offsetHeight-8))+'px';
        box.firstChild.focus();
    }
    function draw(){
        const groups=new Map();
        for(const l of rows){
            const key=$('group-logs').checked?JSON.stringify([l.host,l.app,l.level,l.message]):l.id;
            if(!groups.has(key)) groups.set(key,[]);
            groups.get(key).push(l);
        }
        const flat=[...groups.values()].flat();
        renderTable(flat);
        const trs=[...$('logs-table-body').rows];
        let index=0;
        for(const g of groups.values()){
            const start=index;
            for(const log of g){
                const tr=trs[index++], first=tr.cells[0], action=tr.cells[5];
                tr.oncontextmenu=e=>menu(e,log);
                const check=document.createElement('input');check.type='checkbox';check.checked=selected.has(log.id);
                check.setAttribute('aria-label','Meldung auswählen');check.onclick=e=>{e.stopPropagation();check.checked?selected.add(log.id):selected.delete(log.id);selection()};
                first.prepend(check,document.createTextNode(' '));
                const star=button(log.starred?'★':'☆',()=>edit([log.id],{starred:!log.starred}));
                star.title='Markierung ändern';star.className='review-star';
                action.prepend(star,button('•••',e=>menu(e,log)));
                const state=document.createElement('small');state.className='review-tag';
                state.textContent=(labels[log.state]||'Neu')+(log.note?' · Notiz':'');state.title=log.note||'';
                tr.cells[1].append(state);
                if(index>start+1)tr.hidden=true;
            }
            if(g.length>1){
                const times=g.map(l=>l.received_at||l.timestamp).sort();
                const toggle=button(g.length+'× ▸',()=>{
                    const open=trs[start+1].hidden;
                    for(let n=start+1;n<start+g.length;n++)trs[n].hidden=!open;
                    toggle.textContent=g.length+(open?'× ▾':'× ▸');
                });
                toggle.className='review-tag';
                trs[start].cells[4].prepend(toggle);
                const range=document.createElement('small');range.className='review-tag';
                range.textContent=formatTimestamp(times[0])+' – '+formatTimestamp(times.at(-1));
                trs[start].cells[0].append(range);
            }
        }
        selection();
    }
    async function load(params,signal,live){
        const id=++generation;
        if(!live) counter?.abort();
        const q=Object.fromEntries(params);
        for(const k of ['exclude_host','exclude_level'])q[k]=params.getAll(k);
        for(const k of multi){
            q[k+'s']=[...$('many-'+k).selectedOptions].map(o=>o.value);
            if(q[k+'s'].length)q[k]='ALL';
        }
        if(q.levels.includes('WARN'))q.levels.push('WARNING');
        if(q.levels.includes('CRITICAL'))q.levels.push('ALERT','EMERGENCY');
        q.omit=$('omit-text').value;q.state=$('review-state').value;q.quiet=$('quiet').checked;
        const key=JSON.stringify({...q,page:0});
        if(key!==lastKey){pages.clear();cursors.clear();lastKey=key;live=false;counter?.abort()}
        const page=Number(q.page);
        if(page===1)cursors.clear();
        if(q.sort_by==='received')q.cursor=cursors.get(page);
        const cacheKey=JSON.stringify(q);
        selected.clear();
        if(!live && page>1 && pages.has(cacheKey)){rows=pages.get(cacheKey);draw()}
        const data=await api('list',q,signal);
        if(id!==generation||signal.aborted)return;
        rows=data.logs;pages.set(cacheKey,rows);
        if(pages.size>5)pages.delete(pages.keys().next().value);
        if(rows.length)cursors.set(page+1,rows.at(-1).id);
        draw();$('new-logs').hidden=true;
        totalPages=page+Number(data.more);
        $('current-page-num').innerText=page;
        $('pagination-info').innerText='Seite '+page+' · '+rows.length+' Meldungen';
        $('btn-prev-page').disabled=page===1;$('btn-next-page').disabled=!data.more;
        if(!live || !counter || Date.now() - counter.started > 30000){
            counter?.abort();
            $('filtered-count').innerText='…';
            counter=new AbortController();counter.started=Date.now();
            api('list?count=true',q,counter.signal).then(d=>{
                if(lastKey===key)$('filtered-count').innerText=d.total>10000?'10.000+':d.total.toLocaleString('de-DE');
            }).catch(()=>{if(lastKey===key)$('filtered-count').innerText='–'});
        }
    }
    function detail(l){
        const box=$('review-detail');box.replaceChildren();
        const neighbor=rows.findIndex(x=>x.id===l.id);
        for(const [delta,label] of [[-1,'← Vorherige'],[1,'Nächste →']]){
            const next=rows[neighbor+delta];
            if(neighbor>=0&&next)box.append(button(label,()=>openDetailModal(next)));
        }
        const device=(lastDashboardData || DashboardCache.load(dashboardStorage()))?.hosts?.find(h=>h.host===l.host)?.resources;
        if(device){
            const p=document.createElement('p');p.textContent='Letzter Messstand · '+formatTimestamp(new Date(device.sampled_at*1000).toISOString())+' · CPU '+device.cpu+' % · RAM '+device.ram+' % · '+Object.entries(device.disks).map(([k,v])=>k+' '+v+' %').join(' · ');box.append(p);
        }
        if(neighbor<0)return;
        const state=document.createElement('select');
        for(const [v,name] of Object.entries(labels))state.add(new Option(name,v));
        state.value=l.state||'new';
        const note=document.createElement('textarea');note.placeholder='Gemeinsame Notiz';note.maxLength=2000;note.value=l.note||'';
        box.append(state,note,button('Status und Notiz speichern',()=>edit([l.id],{state:state.value,note:note.value})));
    }
    function hold(){
        const busy=selected.size||currentPage>1||!$('detail-modal').classList.contains('hidden')||!$('review-menu').hidden||$('logs-table').getBoundingClientRect().top<0||$('logs-table').parentElement.scrollTop>0;
        if(busy)$('new-logs').hidden=false;
        return busy;
    }
    $('review-options').ontoggle=()=>{if($('review-options').open){choices();rules()}};
    $('group-logs').onchange=draw;
    $('review-state').onchange=refresh;
    $('quiet').onchange=refresh;
    $('review-apply').onclick=refresh;
    $('review-reset').onclick=()=>{reset();resetFilters()};
    $('new-logs').onclick=refresh;
    $('select-page').onclick=()=>{if(selected.size===rows.length)selected.clear();else rows.forEach(l=>selected.add(l.id));draw()};
    $('bulk-apply').onclick=()=>{const v=$('bulk-state').value;edit([...selected],v==='star'?{starred:true}:v==='unstar'?{starred:false}:{state:v})};
    document.addEventListener('pointerdown',e=>{if(!$('review-menu').contains(e.target))$('review-menu').hidden=true});
    document.addEventListener('keydown',e=>{if(e.key==='Escape'){$('review-menu').hidden=true;closeDetailModal()}});
    for(const th of $('logs-table').querySelectorAll('th')){
        const grip=document.createElement('span');grip.className='review-grip';th.append(grip);
        grip.onpointerdown=e=>{
            e.preventDefault();grip.setPointerCapture(e.pointerId);
            const start=e.clientX,w=th.offsetWidth;
            grip.onpointermove=event=>th.style.minWidth=Math.max(70,w+event.clientX-start)+'px';
            grip.onlostpointercapture=()=>grip.onpointermove=null;
        };
    }
    return {load,hold,detail,reset};
})();
