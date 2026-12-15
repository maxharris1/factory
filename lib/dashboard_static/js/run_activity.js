  function raTool(list, t) {
    var line = add(list, el('div', 'ra-tool'));
    add(line, el('span', 'ra-tool-time', rvClock(t.start_ts)));
    add(line, el('span', 'ra-tool-title', t.title));
    add(line, el('span', 'ra-tool-detail', t.detail));
    add(line, el('span', 'ra-tool-status' + (t.status === 'error' ? ' ra-bad' : ''), t.status));
    add(line, el('span', 'ra-tool-dur', t.dur === null ? '' : sdSecs(t.dur)));
    if (t.status === 'error' && t.output_preview) add(list, el('pre', 'ra-fail', t.output_preview));
  }

  function raBurst(node, b) {
    var summary = el('summary', 'ra-burst-sum'), tools = el('div', 'ra-tools');
    var kinds = Object.keys(b.kinds).map(function (k) { return k + ' ' + b.kinds[k]; });
    add(summary, el('b', null, rrCount(b.count, 'action', 'actions')));
    add(summary, el('span', null, kinds.join(' · ')));
    if (b.errors) add(summary, el('span', 'ra-bad', rrCount(b.errors, 'error', 'errors')));
    if (b.dur !== null) add(summary, el('span', 'ra-burst-dur', sdSecs(b.dur)));
    b.tools.forEach(function (t) { raTool(tools, t); });
    node.replaceChildren(summary, tools);
  }

  function raAgent(node, a, label) {
    var ran = typeof a.started_at === 'number' && typeof a.finished_at === 'number';
    var status = a.status !== 'running' && ran ? a.status + ' · ' + sdSecs(a.finished_at - a.started_at) : a.status;
    node.replaceChildren(el('span', 'ra-agent-tag', 'sub-agent'), el('span', null, label),
                         el('span', 'ra-agent-status', status));
  }

  function raActivity(thread) {
    var card = sdSection('rr-activity'), summary = add(card, el('summary', 'sd-sum'));
    card.hidden = false;
    add(summary, el('span', null, 'Activity'));
    var count = add(summary, el('span', 'ra-total', 'No actions yet'));
    var list = add(card, el('div', 'ra-list')), total = 0, kinds = new Map();
    var agents = new Map(), agentRow, errors = 0, failure;
    var more = add(card, el('button', 'ra-more', 'show activity log'));
    var log = el('div', 'ra-log'), back = add(log, el('button', 'ra-back', 'back'));
    var entries = add(log, el('ol', 'ra-entries')), bySeq = Object.create(null), agentNodes = new Map(), rail, cards;
    more.type = back.type = 'button';
    more.addEventListener('click', function () {
      rail = card.parentNode;
      cards = Array.from(rail.children);
      rail.replaceChildren(log);
    });
    back.addEventListener('click', function () { rail.replaceChildren.apply(rail, cards); });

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
        if (!agentNodes.has(key)) agentNodes.set(key, add(entries, el('li', 'ra-agent')));
        raAgent(agentNodes.get(key), a, label);
      });
      if (!agents.size) return;
      agentRow = line('sub-agents', rrAgents(Array.from(agents.values())));
      agentRow.classList.add('ra-agents');
      renderList();
    }

    thread.on(function (type, row, isNew) {
      if (type === 'agents' && !row.seeded) subagents(row);
      if (type !== 'row') return;
      if (row.type === 'error') add(entries, el('li', 'ra-error', row.record.title));
      if (row.type === 'burst') {
        if (isNew) {
          bySeq[row.seq] = add(entries, el('details', 'ra-burst'));
          bySeq[row.seq].open = true;
        }
        raBurst(bySeq[row.seq], row);
      }
      if (row.type !== 'tool') return;
      if (isNew) {
        count.textContent = rrCount(++total, 'action', 'actions');
        kinds.set(row.title, (kinds.get(row.title) || 0) + 1);
        renderList();
      } else if (row.status === 'error') {
        if (!failure) failure = card.insertBefore(el('div', 'ra-err'), more);
        failure.replaceChildren(el('div', 'ra-err-head', rrCount(++errors, 'error', 'errors')));
        if (row.output_preview) add(failure, el('pre', 'ra-err-preview', row.output_preview));
      }
    });
    return card;
  }
