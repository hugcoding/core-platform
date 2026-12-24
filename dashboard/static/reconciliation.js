function reconciliationState(scan, metrics, errors) {
  if (!scan) return ['unknown', 'Geen volledige scan beschikbaar', 'Controleer de verbinding of vraag een volledige scan aan via Instellingen.'];
  if (scan.status === 'running') return ['busy', 'Scan loopt', 'De aantallen verschijnen zodra de scanner klaar is.'];
  if (scan.status !== 'finished') return ['warn', 'Scan mislukt of afgebroken', 'Controleer de scanner voordat je opnieuw scant.'];
  if (metrics.dlq > 0) return ['warn', 'Foutwachtrij controleren', 'De DLQ geldt voor alle metadataberichten, ook van andere scans.'];
  if (scan.jobs_processed < scan.jobs_enqueued) return ['busy', 'Verwerking loopt', 'Wacht tot de metadata-worker alle opdrachten heeft verwerkt.'];
  if (!scan.counts || errors.length || [metrics.polling_queue, metrics.realtime_queue, metrics.dlq].some(v => v == null))
    return ['unknown', 'Meting onvolledig', 'Controleer de verbinding. Detailtellers zijn beschikbaar vanaf de eerste volledige scan na de update.'];
  if (scan.jobs_processed !== scan.jobs_enqueued || scan.counts.unverified)
    return ['warn', 'Controle onvolledig', 'Controleer de scanner en herhaal de volledige scan.'];
  if (metrics.polling_queue || metrics.realtime_queue)
    return ['busy', 'Metadata in de wachtrij', 'Wacht tot de wachtrijen leeg zijn.'];
  if (scan.counts.absent > scan.counts.deletes)
    return ['warn', 'Afwezigheid opnieuw controleren', 'Bij de volgende volledige scan controleert CORE de ontbrekende paden opnieuw.'];
  if (scan.jobs_enqueued || scan.counts.cache_only || scan.counts.evicted)
    return ['warn', 'Controlescan nodig', 'Kies Instellingen → Volledige scan aanvragen om het herstel te bevestigen.'];
  return ['ok', 'Geen afwijkingen gevonden', 'Binnen de gescande mappen. Finance en tijdelijke bestanden zijn uitgesloten.'];
}

function renderReconciliation({full_scans = [], metrics = {}, errors = []}) {
  const [scan, previous] = full_scans;
  const [state, title, advice] = reconciliationState(scan, metrics, errors);
  const fmt = value => value == null ? '—' : nf.format(value);
  const counts = scan?.counts;
  const done = scan?.status === 'finished';
  $('reconStatus').dataset.state = state;
  $('reconStatus').textContent = title;
  $('reconAdvice').textContent = advice;
  $('reconTime').textContent = scan ? 'Volledige scan gestart op ' + dt(scan.started_at) : '';
  $('reconCounts').innerHTML = [
    ['Bestanden', done ? scan.files_discovered : null],
    ['Ontbreekt in index', counts?.new],
    ['Afwijkende metadata', counts?.changed],
    ['Alleen cache hersteld', counts?.cache_only],
    ['Cache opgeschoond', counts?.evicted],
    ['Afwezig op NAS', counts?.absent],
    ['Logische verwijderopdrachten', counts?.deletes],
    ['Niet gecontroleerd', counts?.unverified],
  ].map(([label, value]) => '<div><b>' + fmt(value) + '</b><span>' + label + '</span></div>').join('');
  $('reconQueues').textContent = 'Verwerkt voor deze scan ' + fmt(scan?.jobs_processed) + ' / ' +
    fmt(done ? scan.jobs_enqueued : null) + '   ·   Open op dit moment: polling ' + fmt(metrics.polling_queue) +
    ' · realtime ' + fmt(metrics.realtime_queue) + ' · DLQ ' + fmt(metrics.dlq);
  $('reconPrevious').textContent = previous ? 'Vorige volledige scan · ' + dt(previous.started_at) +
    (previous.status === 'finished' ? ' · ' + fmt(previous.files_discovered) + ' bestanden · ' +
      fmt(previous.jobs_processed) + ' / ' + fmt(previous.jobs_enqueued) + ' opdrachten verwerkt' : ' · niet afgerond') : '';
}
