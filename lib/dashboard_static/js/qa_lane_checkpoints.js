  function qaLaneLive(lane) {
    return lane.state === 'launching' || lane.state === 'running';
  }
  function qaLaneCheckpointRows(lane, scenarios) {
    var ids = lane.scenarios && lane.scenarios.length ? lane.scenarios : scenarios.map(function (s) { return s.id; });
    return ids.map(function (id) {
      return scenarios.find(function (s) { return s.id === id; }) || {id: id};
    });
  }
  function qaLaneCheckpointHead(lane, rows, results) {
    var head = qaPanel('ql-head'), top = add(head, el('div', 'qa-top'));
    add(top, chip('qa'));
    add(top, el('span', null, 'lane ' + lane.lane_no));
    add(top, chip((lane.state || '').toUpperCase(), qaLaneTone(lane)));
    var facts = [lane.runner, lane.reason];
    if (typeof lane.elapsed_seconds === 'number') facts.push(dur(lane.elapsed_seconds) + ' in');
    add(top, el('span', 'qa-facts', facts.filter(Boolean).join(' · ')));
    var url = qpHttps(lane.agent_url);
    if (url) {
      var out = add(top, link('qa-offer qc-out', url));
      out.setAttribute('target', '_blank');
      out.setAttribute('rel', 'noopener noreferrer');
      out.textContent = 'Open cloud session ↗';
    }
    var done = rows.filter(function (s) { return results[s.id]; }).length;
    var failed = rows.filter(function (s) { return results[s.id] === 'failed'; }).length;
    var title = add(head, el('h2', 'qa-says', done ? done + ' of ' + rows.length + ' scenarios checked' :
      qaLaneLive(lane) ? 'Starting the app. No scenario has finished yet.' :
      'No scenario finished. The lane ' + lane.state + '.'));
    if (failed) add(title, chip(failed + ' failed', 'bad'));
    var bar = add(head, el('div', 'qc-bar'));
    bar.setAttribute('aria-hidden', 'true');
    rows.forEach(function (s) { add(bar, el('span', SCENARIO_TONES[results[s.id]] || 'muted')); });
    return head;
  }
  function qaLaneCheckpointTable(rows, results) {
    var box = qaPanel(), table = add(box, el('table', 'qa-table'));
    var hr = add(add(table, el('thead')), el('tr')), body = add(table, el('tbody'));
    ['Id', 'Passes when', 'Checkpoint', 'Result'].forEach(function (name) {
      add(hr, el('th', null, name)).setAttribute('scope', 'col');
    });
    rows.forEach(function (s) {
      var tr = add(body, el('tr', 'qa-row')), result = results[s.id];
      add(tr, el('th', 'qa-id', s.id)).setAttribute('scope', 'row');
      var what = add(tr, el('td', null, s.pass_test || ''));
      if (s.criterion) add(what, el('span', 'qa-ac', s.criterion));
      add(tr, el('td'));
      add(tr, el('td', 'qa-word ' + (SCENARIO_TONES[result] || 'muted'), result ? QA_WORDS[result] || result : 'waiting'));
    });
    return box;
  }
  function qaLaneCheckpoints(host, job) {
    var lane, scenarios, results = Object.create(null), source = null;
    function paint() {
      var rows = qaLaneCheckpointRows(lane, scenarios), shown = Object.create(null);
      var reported = lane.kind === 'head' && lane.state === 'reported';
      rows.forEach(function (s) { shown[s.id] = results[s.id] || (reported && s.result) || undefined; });
      host.replaceChildren(qaLaneCheckpointHead(lane, rows, shown), qaLaneCheckpointTable(rows, shown));
    }
    function close() {
      if (source) source.close();
      source = null;
    }
    if (job) {
      var thread = liveThread();
      thread.on(function (type, row) {
        if (type === 'side' && row.kind === 'scenario' && row.phase === 'end' && row.result) {
          results['qa-' + row.id.replace(/^s-/, '')] = row.result;
          if (lane) paint();
        }
      });
      source = new EventSource('/api/jobs/' + job + '/stream');
      source.onmessage = function (event) {
        if (!source) return;
        var record;
        try { record = JSON.parse(event.data); } catch (err) { return; }
        thread.push(record);
      };
      source.addEventListener('end', close);
      source.onerror = function () {
        if (source && source.readyState === EventSource.CLOSED) close();
      };
    }
    return {
      job: job, feed: 'checkpoints', close: close,
      update: function (next, rows) {
        lane = next;
        scenarios = rows;
        paint();
      }
    };
  }
