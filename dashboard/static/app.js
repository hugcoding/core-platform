const $=id=>document.getElementById(id), nf=new Intl.NumberFormat('nl-NL');
const dt=v=>v?new Date(v).toLocaleString('nl-NL',{day:'2-digit',month:'short',hour:'2-digit',minute:'2-digit'}):'—';
const bytes=v=>{if(v==null)return'—';let i=0,n=Number(v);for(;n>=1024&&i<4;i++)n/=1024;return`${n.toFixed(i?1:0)} ${['B','KB','MB','GB','TB'][i]}`};
function metric(id,v){$(id).textContent=v==null?'—':nf.format(v)}
function serviceCard(s){return `<article class="service ${s.state}"><i></i><div><strong>${s.name.replace('_',' ')}</strong><small>${s.detail}</small></div><span>${s.state}</span></article>`}
function renderRecentScans(scans){
 $('scans').innerHTML=scans.map(s=>`<tr><td><span class="tag">${s.type}</span></td><td>${s.status}</td><td>${dt(s.started_at)}</td><td>${nf.format(s.files_discovered)}</td><td>${nf.format(s.jobs_enqueued)} / ${nf.format(s.jobs_processed)}</td></tr>`).join('')||'<tr><td colspan="5">Geen scans beschikbaar</td></tr>';
 Array.from($('scans').rows).forEach((row,i)=>{
   const s=scans[i];
   if (!s?.backfill_source || s.type!=='hash_backfill') return;
   const source=document.createElement('div');
   source.textContent=s.backfill_source;
   row.cells[0].append(source);
   const phase=s.backfill_enqueued_at?'Verwerken':'Selecteren en aanbieden';
   row.cells[1].textContent=(s.status==='running'?phase:s.status)+(s.backfill_error?' / '+s.backfill_error:'');
   row.cells[4].textContent=nf.format(s.jobs_processed)+' verwerkt / '+
     (s.backfill_enqueued_at?nf.format(s.jobs_enqueued)+' aangeboden / ':'')+nf.format(s.backfill_failed)+(s.backfill_failed===1?' fout':' fouten');
 });
}
async function refresh(){try{const r=await fetch('/api/v1/overview',{cache:'no-store'});if(!r.ok)throw Error(r.status);const d=await r.json();
 renderReconciliation(d);
 document.body.dataset.state=d.overall;$('overall').textContent={healthy:'All systems nominal',attention:'Attention required',degraded:'Platform degraded'}[d.overall];
 $('summary').textContent=d.errors.length?d.errors.join(' · '):'CORE verwerkt en bewaakt je gegevens.';$('updated').textContent=dt(d.generated_at);
 $('services').innerHTML=d.services.map(serviceCard).join('');metric('activeFiles',d.metrics.active_files);metric('contentGroups',d.metrics.content_groups);metric('duplicates',d.metrics.duplicate_groups);metric('events',d.metrics.active_events);
 const c=d.classifier;$('progress').style.width=`${c.percent||0}%`;$('progressPct').textContent=`${c.percent||0}%`;$('progressCount').textContent=`${nf.format(c.processed||0)} / ${nf.format(c.total||0)}`;$('classifierState').textContent=c.active?'actief':'gereed / inactief';
 const h=d.host, storagePct=h.storage_total?Math.round(h.storage_used*100/h.storage_total):0, memPct=h.memory_total&&h.memory_used!=null?`${h.memory_estimated?'≈':''}${Math.round(h.memory_used*100/h.memory_total)}%`:'—';
 const memoryInfo=h.memory_used==null?'':`<details class="memory-info"><summary aria-label="Toelichting geheugengebruik">ⓘ</summary><p>${h.memory_estimated?'Geschat geheugengebruik. Herbruikbare cache wordt niet als gebruik geteld.':'Berekend op basis van beschikbaar geheugen.'}</p></details>`;
 $('host').innerHTML=`<div><span>Opslag</span><b>${storagePct}%</b><small>${bytes(h.storage_free)} vrij</small></div><div><span>Geheugen</span>${memoryInfo}<b>${memPct}</b><small>${h.memory_used==null?'Niet beschikbaar':`${bytes(h.memory_used)} gebruikt`}</small></div><div><span>CPU</span><b>${h.cpu_percent==null?"Niet beschikbaar":h.cpu_percent+"%"}</b><small>Centrale meting, 5 seconden${h.cpu_admission?'<br>'+[['finance','Finance'],['ai','AI'],['ocr','OCR'],['execution','Uitvoering']].map(([key,label])=>label+': '+(h.cpu_admission[key]?.paused?'wacht op CPU':'CPU vrij')).join(' / '):''}</small></div><div><span>Load</span><b>${h.load_1m??'—'}</b><small>1 minuut</small></div>`;
 renderRecentScans(d.recent_scans);
 $('queues').innerHTML=[['Polling',d.metrics.polling_queue],['Realtime',d.metrics.realtime_queue],['DLQ',d.metrics.dlq],['AI wachtend',d.metrics.ai_pending],['AI bezig',d.metrics.ai_running],['AI gereed',d.metrics.ai_ready],['AI mislukt',d.metrics.ai_failed],['Finance wachtend',d.metrics.finance_pending],['Finance bezig',d.metrics.finance_running],['Finance mislukt',d.metrics.finance_failed],['OCR wachtend',d.metrics.ocr_pending],['OCR bezig',d.metrics.ocr_running],['OCR gereed',d.metrics.ocr_ready],['OCR mislukt',d.metrics.ocr_failed],['Dirty scopes',d.metrics.dirty_roots],['Uitgesteld',d.metrics.deferred_roots],['Lege bestanden',d.metrics.empty_files],['Gewijzigd 24u',d.metrics.changed_24h]].map(([k,v])=>`<div><span>${k}</span><b>${v==null?'�':nf.format(v)}</b></div>`).join('');
 }catch(e){renderReconciliation({errors:['offline']});document.body.dataset.state='degraded';$('overall').textContent='Dashboard offline';$('summary').textContent='Live API niet bereikbaar.'}}
setInterval(()=>{$('clock').textContent=new Date().toLocaleTimeString('nl-NL',{hour:'2-digit',minute:'2-digit',second:'2-digit'})},1000);refresh();setInterval(refresh,10000);

const scanDefaults={incremental_polling_enabled:false,dirty_parent_levels:1,dirty_min_depth:3,dirty_settle_seconds:60,full_scan_time:'02:30',timezone:'Europe/Amsterdam',missed_full_scan_policy:'next_window',full_scan_window_minutes:30};
function fillSettings(s){$('incrementalPolling').checked=s.incremental_polling_enabled;$('dirtyParentLevels').value=s.dirty_parent_levels;$('dirtyMinDepth').value=s.dirty_min_depth;$('dirtySettleSeconds').value=s.dirty_settle_seconds;$('fullScanTime').value=s.full_scan_time;$('scanTimezone').value=s.timezone;$('missedPolicy').value=s.missed_full_scan_policy;$('fullScanWindow').value=s.full_scan_window_minutes}
function readSettings(){return{incremental_polling_enabled:$('incrementalPolling').checked,dirty_parent_levels:Number($('dirtyParentLevels').value),dirty_min_depth:Number($('dirtyMinDepth').value),dirty_settle_seconds:Number($('dirtySettleSeconds').value),full_scan_time:$('fullScanTime').value,timezone:$('scanTimezone').value.trim(),missed_full_scan_policy:$('missedPolicy').value,full_scan_window_minutes:Number($('fullScanWindow').value)}}
async function loadSettings(){const r=await fetch('/api/v1/scan-settings',{cache:'no-store'});if(!r.ok)throw Error(await r.text());const d=await r.json();fillSettings(d.settings);$('scanRuntime').innerHTML=`<b>Runtime</b><span>Volgende full scan: ${dt(d.next_full_scan)}</span><span>Laatste full scan: ${dt(d.last_full_scan)}</span><span>Open scopes: ${nf.format(d.open_dirty_scopes)} · uitgesteld: ${nf.format(d.deferred_scopes)}</span><span>Scanroots: ${d.scan_roots.join(', ')||'via fallback'}</span><span>Watchroots: ${d.watch_roots.join(', ')}</span>`}
$('openSettings').onclick=async()=>{try{await loadSettings();$('settingsDialog').showModal()}catch(e){alert(`Instellingen konden niet worden geladen: ${e.message}`)}};$('closeSettings').onclick=()=>$('settingsDialog').close();$('resetSettings').onclick=()=>fillSettings(scanDefaults);
$('settingsForm').onsubmit=async e=>{e.preventDefault();$('settingsMessage').textContent='Opslaan…';const r=await fetch('/api/v1/scan-settings',{method:'PUT',headers:{'Content-Type':'application/json'},body:JSON.stringify({settings:readSettings(),updated_by:'core-pulse-ui'})});const d=await r.json();if(!r.ok){$('settingsMessage').textContent=d.detail||'Opslaan mislukt';return}$('settingsMessage').textContent=`Opgeslagen · volgende full scan ${dt(d.next_full_scan)}`;await loadSettings()};
$('requestFullScan').onclick=async()=>{if(!confirm('Een volledige scan aanvragen? De scanner voert deze uit zodra capaciteit beschikbaar is.'))return;const r=await fetch('/api/v1/scans/full-request',{method:'POST'});const d=await r.json();$('settingsMessage').textContent=d.status==='requested'?'Volledige scan aangevraagd.':'Er stond al een volledige scan klaar.'};
