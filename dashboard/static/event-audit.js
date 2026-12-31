(() => {
  const summary = document.getElementById('auditSummary');
  const detail = document.getElementById('auditDetail');
  const fmt = n => n.toLocaleString('nl-NL');
  const date = value => new Date(value).toLocaleString('nl-NL');
  const reasons = {
    hash_backfill_job: 'Hash-backfill',
    reconciliation_batch: 'Reconciliatiescan',
    sha256_and_size_changed: 'Andere SHA-256 en bestandsgrootte',
    scanner_delay_only: 'Alleen tijdsverschil bij scanner',
    watcher_delay_only: 'Alleen tijdsverschil bij watcher',
    backfill: 'Hash aangevuld zonder vastgelegde inhoudsvergelijking',
    scanner_delay: 'Scanner · bestandstijd meer dan vijf minuten ouder dan melding',
    watcher_delay: 'Watcher · bestandstijd meer dan vijf minuten ouder dan melding',
    equal_sha256: 'Gelijke SHA-256 en grootte · correctie mogelijk',
    duplicate_observation: 'Dubbele verwijdermelding',
    invalidated_as_non_material: 'Wijziging ongeldig verklaard'
  };
  const total = rows => rows.reduce((sum, item) => sum + item.count, 0);
  const effective = rows => rows.reduce((sum, item) => sum + item.effective, 0);
  const labels = {
    document_activity:'Documentactiviteit', file_management:'Bestandsbeheer',
    index_management:'Indexbeheer', identity_management:'Identiteitsbeheer', other:'Overig'
  };
  function showCategories(rows) {
    if (!rows) {
      line('p', 'Eventcategorieën wachten op de databasemigratie van SCRUM-216.');
      return;
    }
    line('h4', 'Eventcategorieën · ' + fmt(total(rows)) + ' geregistreerd · ' +
      fmt(effective(rows)) + ' effectief');
    line('p', 'Een scan of watchermelding bewijst geen menselijke activiteit. Klap een categorie open voor type en bron.');
    for (const [key,label] of Object.entries(labels)) {
      const items = rows.filter(r => r.category === key);
      if (!items.length && key === 'other') continue;
      const group = document.createElement('details');
      const header = document.createElement('summary');
      header.textContent = label + ' · ' + fmt(total(items)) + ' geregistreerd · ' +
        fmt(effective(items)) + ' effectief';
      group.append(header);
      for (const item of items) {
        const row = document.createElement('p');
        row.textContent = item.event + ' · ' + (item.source || 'onbekende bron') +
          ' · ' + fmt(item.effective) + ' van ' + fmt(item.count) + ' effectief';
        group.append(row);
      }
      detail.append(group);
    }
  }
  function line(tag, text) {
    const node = document.createElement(tag);
    node.textContent = text;
    detail.append(node);
  }
  async function refreshAudit() {
    try {
      const response = await fetch('/api/v1/event-corrections', {cache:'no-store'});
      if (!response.ok) throw Error();
      const {modified, maintenance, candidates, applied, history, categories, assessments} = await response.json();
      const expanded = [...detail.querySelectorAll('details')].map(group => group.open);
      const ready = total(candidates.filter(r => r.rule === 'equal_sha256'));
      summary.textContent = [
        fmt(modified) + ' effectieve MODIFIED-events',
        fmt(total(candidates) - ready) + ' te onderzoeken',
        assessments ? fmt(total(assessments)) + ' beoordeeld' : 'Beoordelingen nog niet beschikbaar',
        fmt(ready) + ' met correctiebewijs',
        fmt(total(applied)) + ' correcties toegepast'
      ].join('   ·   ');
      detail.replaceChildren();
      showCategories(categories);
      detail.querySelectorAll('details').forEach((group,i) => { group.open = !!expanded[i]; });
      if (assessments) {
        line('h4', 'Beoordeelde gebeurtenissen');
        for (const [key,label] of Object.entries({
          probable_administrative:'Vermoedelijk administratief',
          confirmed_change:'Bewezen inhoudswijziging', uncertain:'Onzeker'
        })) {
          const rows = assessments.filter(row => row.outcome === key);
          line('p', label + ' · ' + fmt(total(rows)) +
            rows.map(row => ' · ' + (reasons[row.reason] || row.reason) + ' (' + fmt(row.count) + ')').join(''));
        }
        line('p', 'Onzekere en vermoedelijk administratieve meldingen blijven geldig. Alleen bewezen wijzigingen leveren een extra activiteitsdatum op.');
      }
      line('h4', 'Signalen binnen de effectieve historie');
      line('p', 'Een tijdsverschil of hashopdracht bewijst geen fout. Deze meldingen blijven meetellen totdat een correctie is toegepast.');
      for (const r of candidates) line('p', fmt(r.count) + ' × ' + reasons[r.rule] + ' · laatste ' + date(r.last));
      line('p', fmt(maintenance) + ' administratieve aanvullingen (INDEX_METADATA_FILLED)');
      line('h4', 'Toegepaste correcties');
      for (const r of applied) line('p', fmt(r.count) + ' × ' + (reasons[r.kind] || r.kind) + ' · ' + r.source + ' · ' + r.event);
      if (!history.length) line('p', 'Nog geen correcties.');
      else line('h4', 'Laatste ' + history.length + ' correcties');
      for (const r of history) line('p', date(r.at) + ' · ' + reasons[r.kind] + ' · bestand ' + r.file_id + ' · event ' + r.event_id);
    } catch {
      summary.textContent = 'Correctiehistorie niet beschikbaar';
      detail.replaceChildren();
    }
  }
  refreshAudit();
  setInterval(refreshAudit, 300000);
})();
