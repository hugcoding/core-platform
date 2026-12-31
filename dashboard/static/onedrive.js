(() => {
  const el = id => document.getElementById(id);
  const titles = {ok: 'Geen afwijkingen', warning: 'Controle nodig', incomplete: 'Meting onvolledig'};
  const labels = {missing:'ontbrekend', extra:'extra', size:'andere grootte', leaked:'uitsluiting doorbroken',
    index:'indexverschil', conflicts:'mogelijke conflictkopie', returned:'terug uit quarantaine',
    log:'Cloud Sync-logsignalen', scan:'reconciliatie', workers:'services', dlq:'DLQ',
    realtime_queue:'realtime', polling_queue:'polling'};
  function summary(run) {
    const c = run.counts;
    const details = run.issues.map(k => (labels[k] || k) + (k in c ? ' (' + c[k] + ')' : ''));
    return [run.day, titles[run.status], 'NAS ' + (c.expected ?? '—') + ' verwacht',
      'OneDrive ' + (c.cloud ?? '—'), 'uitgesloten ' + (c.excluded ?? '—'), ...details].join(' · ');
  }
  async function update() {
    const state = el('driveState');
    try {
      const response = await fetch('/api/v1/onedrive-monitor', {cache:'no-store'});
      if (!response.ok) throw Error();
      const {runs, ready, due, healthy, measured} = await response.json();
      const latest = runs[0];
      const elapsed = Math.max(0, Math.min(30, (Date.parse(due) - Date.UTC(2026,11,31))/86400000));
      const stale = !latest || latest.day < due;
      state.textContent = !ready ? 'Nog niet ingericht' : !latest ? 'Geen NAS-meting' :
        stale ? 'Dagmeting ontbreekt' : titles[latest.status];
      state.style.color = !stale && latest.status === 'ok' ? 'var(--green)' : 'var(--amber)';
      el('driveProgress').textContent = ready ?
        '1–30 januari 2027 · ' + measured + '/30 gemeten · ' + healthy + ' goed · ' + (elapsed-measured) + ' gemist' : '';
      el('driveDetail').textContent = latest ? summary(latest) : '';
      el('driveHistory').replaceChildren(...runs.map(run => {
        const li = document.createElement('li');
        li.textContent = summary(run);
        return li;
      }));
    } catch {
      state.textContent = 'Meetgegevens niet bereikbaar';
      state.style.color = 'var(--amber)';
      el('driveDetail').textContent = el('driveProgress').textContent = '';
      el('driveHistory').replaceChildren();
    }
  }
  update();
  setInterval(update, 60000);
})();
