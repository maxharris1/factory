  function raActivity(thread) {
    var card = sdSection('rr-activity'), summary = add(card, el('summary', 'sd-sum'));
    card.hidden = false;
    add(summary, el('span', null, 'Activity'));
    var count = add(summary, el('span', 'ra-total', 'No actions yet'));
    var list = add(card, el('div', 'ra-list')), total = 0, kinds = new Map();
    var agents = new Map(), agentRow, errors = 0, failure;

    function line(label, value) {
      var row = el('div', 'ra-row');
      add(row, el('span', null, label));
      add(row, el('b', null, value));
      return row;
    }

    function renderList() {
      list.replaceChildren();
      Array.from(kinds).sort(function (a, b) { return b[1] - a[1]; }).forEach(function (pair) {
        add(list, line(pair[0], pair[1]));
      });
      if (agentRow) add(list, agentRow);
    }

    function subagents(r) {
      var seen = Object.create(null);
      sdList(r.subagents).concat(sdList(r.updates)).forEach(function (a) {
        var label = a.description ? a.kind + ': ' + a.description : a.kind, base = label + '\n' + a.started_at;
        var key = typeof a.id === 'number' ? a.id : base + '\n' + (seen[base] = (seen[base] || 0) + 1);
        agents.set(key, a);
      });
      if (!agents.size) return;
      agentRow = line('sub-agents', rrAgents(Array.from(agents.values())));
      agentRow.classList.add('ra-agents');
      renderList();
    }

    thread.on(function (type, row, isNew) {
      if (type === 'agents' && !row.seeded) subagents(row);
      if (type !== 'row' || row.type !== 'tool') return;
      if (isNew) {
        count.textContent = rrCount(++total, 'action', 'actions');
        kinds.set(row.title, (kinds.get(row.title) || 0) + 1);
        renderList();
      } else if (row.status === 'error') {
        if (!failure) failure = add(card, el('div', 'ra-err'));
        failure.replaceChildren(el('div', 'ra-err-head', rrCount(++errors, 'error', 'errors')));
        if (row.output_preview) add(failure, el('pre', 'ra-err-preview', row.output_preview));
      }
    });
    return card;
  }
