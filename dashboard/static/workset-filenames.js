// Separate from target-path reviews. Never reload another card's unsaved edits.
(() => {
  const labels = { saved: 'Voorstel bewaard', queued: 'In wachtrij', completed: 'Hernoemd', blocked: 'Geblokkeerd' };
  const reasons = { busy: 'Andere uitvoering of verwijderreview actief.', conflict: 'Naam al in gebruik.',
    source_changed: 'Bron gewijzigd. Vernieuw Werkset.', filesystem: 'Controleer de bron en NAS-rechten.' };

  async function submit(payload) {
    const response = await fetch('/api/v1/workset/filename-requests', {
      method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(payload)
    });
    const data = await response.json();
    if (!response.ok) throw Error(data.detail || 'Controleer de status in de naamhistorie.');
    return data;
  }

  function decorate(panel, doc) {
    if (!doc || panel.parentElement.querySelector('.filename-actions')) return;
    if (!/^\/volume1\/data\/Persoonlijk\/(Actief|Inactief)\//.test(doc.path)) return;
    const box = document.createElement('details');
    box.className = 'filename-actions';
    box.innerHTML = '<summary>Bestandsnaam wijzigen</summary>' +
      '<label>Nieuwe bestandsnaam<input class="proposed-filename" maxlength="255"></label>' +
      '<small>De huidige extensie blijft behouden. De map en beoordeling blijven gelijk.</small>' +
      '<div><button type="button" data-name-action="save">Als voorstel bewaren</button> ' +
      '<button type="button" data-name-action="rename">Nu hernoemen</button> ' +
      '<button type="button" data-history>Naamhistorie</button></div>' +
      '<p role="status"></p><ol hidden></ol>';
    panel.before(box);
    const input = box.querySelector('input'), message = box.querySelector('p'), list = box.querySelector('ol');
    const buttons = [...box.querySelectorAll('[data-name-action]')];
    const current = doc.path.split('/').pop();
    const stem = name => name.lastIndexOf('.') > 0 ? name.slice(0, name.lastIndexOf('.')) : name;
    const changed = value => {
      const name = value.trim().toLowerCase();
      const original = current.toLowerCase();
      return name && name !== original && name !== stem(original) && stem(name) !== stem(original);
    };
    input.autocomplete = 'off';
    const saved = doc.open_filename || '';
    input.value = changed(saved) ? saved : '';
    box.open = Boolean(input.value);
    const updateButtons = () => {
      const disabled = input.disabled || !changed(input.value);
      buttons.forEach(button => button.disabled = disabled);
    };
    input.oninput = updateButtons;
    const lock = busy => { input.disabled = busy; updateButtons(); };
    const status = (key, reason) => {
      message.textContent = [labels[key], reasons[reason]].filter(Boolean).join(' ');
      if (key === 'queued') message.textContent += ' Vernieuw Werkset voor de uitkomst.';
    };
    status(doc.filename_status, doc.filename_reason);
    lock(doc.filename_status === 'queued' || !state.reviewEnabled);
    const historyUrl = '/api/v1/workset/' + doc.file_id + '/filename-history';
    async function watch(id, attempts = 12) {
      if (!box.isConnected || !attempts) return;
      try {
        const response = await fetch(historyUrl, {cache:'no-store'});
        if (!response.ok) return;
        const row = (await response.json()).find(item => item.id === id);
        if (row && row.status !== 'queued') {
          status(row.status, row.reason);
          if (row.status === 'completed') {
            message.textContent = 'Hernoemd naar ' + row.filename + '. Vernieuw Werkset voor het nieuwe pad.';
            panel.querySelectorAll('button').forEach(button => button.disabled = true);
          } else lock(false);
          return;
        }
        setTimeout(() => watch(id, attempts - 1), 5000);
      } catch { message.textContent = 'Vernieuw Werkset om de status te controleren.'; }
    }
    box.querySelector('[data-history]').onclick = async () => {
      if (!list.hidden) { list.hidden = true; return; }
      try {
        const response = await fetch(historyUrl, {cache:'no-store'});
        if (!response.ok) throw Error();
        const rows = await response.json();
        list.replaceChildren();
        for (const row of rows) {
          const li = document.createElement('li');
          li.textContent = wsDt(row.created_at) + ' · ' + row.source_path.split('/').pop() + ' → ' +
            row.filename + ' · ' + labels[row.status] + ' ' + (reasons[row.reason] || '');
          list.append(li);
        }
        if (!rows.length) list.textContent = 'Geen zelfstandige aanvragen. Eerdere voorstellen staan in de beoordelingshistorie.';
        list.hidden = false;
      } catch { message.textContent = 'Naamhistorie niet beschikbaar.'; }
    };
    for (const button of buttons) button.onclick = async () => {
      if (button.disabled) return;
      const action = button.dataset.nameAction;
      const request = {file_id: doc.file_id, source_path: doc.path, content_sha256: doc.content_sha256,
        idempotency_key: reviewId(), filename: input.value.trim()};
      lock(true);
      list.hidden = true;
      let queued = false;
      try {
        if (action === 'rename') {
          const preview = await submit({...request, action:'preview'});
          if (!window.confirm('Alleen dit bestand hernoemen in de huidige map?\n\n' + current + '\n→ ' + preview.filename)) return;
          request.confirmed_name = preview.filename;
        }
        const data = await submit({...request, action});
        input.value = data.filename;
        queued = data.status === 'queued';
        status(data.status);
        if (queued) watch(data.id);
      } catch (error) { message.textContent = error.message; }
      finally { lock(queued); }
    };
  }
  document.addEventListener('workset:rendered', () => {
    document.querySelectorAll('.review-panel').forEach(panel =>
      decorate(panel, state.documents.find(d => String(d.file_id) === panel.dataset.fileId)));
  });
})();
