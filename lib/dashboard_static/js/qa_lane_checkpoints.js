  function qaLaneLive(lane) {
    return lane.state === 'launching' || lane.state === 'running';
  }
  function qaLaneCheckpointId(id) {
    return 'qa-' + String(id).replace(/^(s|qa)-/, '');
  }
  function qaLaneCheckpointRows(lane, scenarios) {
    var ids = lane.scenarios && lane.scenarios.length ? lane.scenarios : scenarios.map(function (s) { return s.id; });
    return ids.map(function (id) {
      return scenarios.find(function (s) { return s.id === id; }) || {id: id};
    });
  }
  function qaLaneCheckpointHead(lane, rows, results, checking) {
    var head = qaPanel('ql-head ql-head-replay');
    add(head, qaLaneStrip(lane));
    var body = add(head, el('div', 'ql-head-body qc-head')), main = add(body, el('div', 'ql-head-main'));
    var top = add(main, el('div', 'ql-top'));
    add(top, chip('qa'));
    if (lane.commit_short) add(top, el('span', 'ql-commit', lane.kind + ' ' + lane.commit_short));
    add(top, el('span', 'ql-state ' + (QL_STATE_TONES[lane.state] || qaLaneTone(lane)), (lane.state || '').toUpperCase()));
    var elapsed = typeof lane.elapsed_seconds === 'number' && dur(lane.elapsed_seconds) + ' in';
    var facts = [lane.runner, elapsed, lane.reason].filter(Boolean);
    if (facts.length) add(top, el('span', null, facts.join(' · ')));
    var done = rows.filter(function (s) { return results[s.id]; }).length;
    var failed = rows.filter(function (s) { return results[s.id] === 'failed'; }).length;
    var title = add(main, el('h2', 'ql-heading qc-heading'));
    add(title, el('span', null, done ? done + ' of ' + rows.length + ' scenarios checked' :
      qaLaneLive(lane) ? 'Starting the app. No scenario has finished yet.' :
      'No scenario finished. The lane ' + lane.state + '.'));
    if (failed) add(title, chip(failed + ' failed', 'bad'));
    var bar = add(main, el('div', 'qc-bar'));
    bar.setAttribute('aria-hidden', 'true');
    rows.forEach(function (s) {
      add(bar, el('span', s.id === checking ? 'accent' : SCENARIO_TONES[results[s.id]] || 'ql-wait'));
    });
    var url = qpHttps(lane.agent_url);
    if (url) {
      add(body, qaLaneSession('qc-out', url));
      add(body, qaLaneSession('qc-open', url));
    }
    return head;
  }
  function qaLaneAgo(ts) {
    return dur(Date.now() / 1000 - ts) + ' ago';
  }
  function qaLaneCheckpointTable(rows, results, view) {
    var box = qaPanel(), table = add(box, el('table', 'qa-table qc-table'));
    var hr = add(add(table, el('thead')), el('tr')), body = add(table, el('tbody'));
    ['Id', 'Passes when', 'Checkpoint', 'Result'].forEach(function (name) {
      add(hr, el('th', null, name)).setAttribute('scope', 'col');
    });
    rows.forEach(function (s) {
      var tr = add(body, el('tr', 'qa-row')), result = results[s.id], entry = view.entries[s.id];
      add(tr, el('th', 'qa-id', s.id)).setAttribute('scope', 'row');
      var what = add(tr, el('td', null, s.pass_test || ''));
      if (s.criterion) add(what, el('span', 'qa-ac', s.criterion));
      var cell = add(tr, el('td'));
      if (s.id === view.checking) {
        add(cell, el('span', 'muted', 'started ' + qaLaneAgo(view.last.ts)));
        var word = add(tr, el('td', 'qa-word accent'));
        add(word, el('span', 'ql-mark qc-mark'));
        add(word, document.createTextNode('checking'));
        return;
      }
      var tone = SCENARIO_TONES[result] || 'muted';
      add(tr, el('td', 'qa-word ' + tone, result ? QA_WORDS[result] || result : 'waiting'));
      if (!entry) return;
      if (entry.note) add(cell, el('p', 'qc-note', entry.note));
      if (entry.frame) add(cell, el('span', 'muted', 'screenshot · ' + qaLaneAgo(entry.ts)));
      if (s.id === view.selected && view.inline) add(add(cell, el('div', 'qc-inline')), view.inline);
      tr.setAttribute('data-tone', tone);
      tr.setAttribute('tabindex', '0');
      tr.setAttribute('aria-selected', String(s.id === view.selected));
      if (s.id === view.selected) tr.classList.add('qa-sel');
      tr.addEventListener('click', function () { view.pick(s.id); });
      tr.addEventListener('keydown', function (ev) {
        if (ev.key === 'Enter' || ev.key === ' ') { ev.preventDefault(); view.pick(s.id); }
      });
    });
    return box;
  }
  function qaLaneCheckpointShot(job, entry) {
    var shot = el('div', 'qc-shot');
    shot.setAttribute('data-tone', SCENARIO_TONES[entry.result] || 'muted');
    if (entry.frame) qaLaneImage(shot, job, entry.frame, entry.id + ' after it ran');
    else shot.textContent = 'No screenshot for this checkpoint';
    return shot;
  }
  function qaLaneCheckpointSide(entry, scenario, shot, words, run, lane) {
    var side = el('div', 'qa-left');
    if (entry) {
      var box = add(side, qaPanel()), title = add(box, el('h2', 'qa-h qc-title', entry.id + ' · after it ran'));
      add(title, el('span', 'muted', qaLaneAgo(entry.ts)));
      add(box, shot);
      [['should', scenario.pass_test || ''], ['video, trace, test output', 'when the lane reports']].forEach(function (kv) {
        var row = add(box, el('div', 'qa-lane'));
        add(row, el('span', null, kv[0]));
        add(row, el('span', 'qa-offer', kv[1]));
      });
    }
    if (words.length) {
      var said = add(side, qaPanel());
      add(said, el('h2', 'qa-h', 'In its own words'));
      var log = add(said, el('div', 'ql-words'));
      words.forEach(function (text) { add(log, el('p', 'rv-say', text)); });
    }
    if (lane.state === 'reported') {
      var end = add(side, qaPanel());
      add(end, el('p', 'qa-body', 'This lane has reported. '));
      add(end, link('qa-offer', run)).textContent = 'The full evidence is in the QA run ↗';
    }
    return side;
  }
  function qaLaneCheckpointOf(lane, record) {
    if (record.scenario) return qaLaneCheckpointId(record.scenario);
    var keys = lane.checkpoint_keys || {};
    return Object.prototype.hasOwnProperty.call(keys, record.id) ? keys[record.id] : null;
  }
  function qaLaneCheckpoints(host, job, run) {
    var lane, scenarios, results = Object.create(null), source = null;
    var entries = Object.create(null), shots = [], says = [];
    var order = [], picked = null, shot = null;
    function paint() {
      var frames = Object.create(null), notes = Object.create(null), words = [];
      shots.forEach(function (record) {
        var id = qaLaneCheckpointOf(lane, record);
        if (id) frames[id] = record;
      });
      says.forEach(function (record) {
        var id = qaLaneCheckpointOf(lane, record);
        if (id) notes[id] = record.text;
        else words.push(record.text);
      });
      order.forEach(function (entry) {
        entry.frame = frames[entry.id] || null;
        entry.note = notes[entry.id] || null;
      });
      var rows = qaLaneCheckpointRows(lane, scenarios), shown = Object.create(null);
      var reported = lane.kind === 'head' && lane.state === 'reported';
      rows.forEach(function (s) { shown[s.id] = results[s.id] || (reported && s.result) || undefined; });
      var last = order[order.length - 1], selected = entries[picked] || last;
      var waiting = rows.filter(function (s) { return !shown[s.id]; })[0];
      if (selected && (!shot || shot.entry !== selected || shot.frame !== selected.frame ||
                       shot.result !== selected.result)) {
        shot = {entry: selected, frame: selected.frame, result: selected.result, node: qaLaneCheckpointShot(job, selected)};
      }
      var phone = !!(QL_PHONE && QL_PHONE.matches);
      var view = {
        entries: entries, last: last, selected: selected && selected.id, inline: phone && shot ? shot.node : null,
        checking: last && qaLaneLive(lane) && waiting ? waiting.id : null,
        pick: function (id) { picked = id; paint(); }
      };
      var cols = el('div', 'ql-layout qc-layout');
      add(cols, qaLaneCheckpointTable(rows, shown, view));
      var side = qaLaneCheckpointSide(phone ? null : selected, rows.find(function (s) { return s.id === view.selected; }) || {},
        shot && shot.node, words, run, lane);
      if (side.children.length) add(cols, side);
      host.replaceChildren(qaLaneCheckpointHead(lane, rows, shown, view.checking), cols);
      PX.bind();
    }
    function repaint() {
      if (lane) paint();
    }
    function close() {
      if (source) source.close();
      source = null;
    }
    if (QL_PHONE) QL_PHONE.addEventListener('change', repaint);
    if (job) {
      var thread = liveThread();
      thread.on(function (type, row) {
        if (type === 'side' && row.kind === 'scenario' && row.phase === 'end' && row.result) {
          var id = qaLaneCheckpointId(row.id), entry = entries[id] || (entries[id] = {id: id});
          results[id] = entry.result = row.result;
          entry.ts = row.ts;
          if (order.indexOf(entry) < 0) order.push(entry);
        } else if (type === 'side' && row.kind === 'browser' && row.action === 'checkpoint') {
          shots.push(row);
        } else if (type === 'row' && row.type === 'say') {
          says.push(row.record);
        } else return;
        repaint();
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
      job: job, feed: 'checkpoints',
      close: function () {
        close();
        if (QL_PHONE) QL_PHONE.removeEventListener('change', repaint);
      },
      update: function (next, rows) {
        lane = next;
        scenarios = rows;
        paint();
      }
    };
  }
