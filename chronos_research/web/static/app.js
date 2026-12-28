// Live run log on the Agents tab: polls the run's events.jsonl. Text is inserted as text, never HTML.
(function () {
  const box = document.getElementById('events');
  if (!box || !box.dataset.run) return;
  let after = 0;
  let done = false;
  async function poll() {
    try {
      const r = await fetch(`/api/events/${encodeURIComponent(box.dataset.run)}?after=${after}`);
      const evs = await r.json();
      for (const ev of evs) {
        after = ev.seq;
        const d = document.createElement('div');
        d.className = 'ev ' + ev.type;
        const t = document.createElement('span');
        t.className = 't';
        const extra = ev.data && (ev.data.provider || ev.data.model) ? ` [${ev.data.provider || ''} ${ev.data.model || ''}]` : '';
        t.textContent = `${ev.ts.slice(11, 19)} ${ev.agent || ''} ${ev.type}${extra} `;
        d.append(t, document.createTextNode(ev.message || ''));
        box.append(d);
        if (ev.type === 'run_finished') done = true;
      }
      if (evs.length) box.scrollTop = box.scrollHeight;
    } catch (e) { /* retry */ }
    if (!done) setTimeout(poll, 1500);
  }
  poll();
})();
