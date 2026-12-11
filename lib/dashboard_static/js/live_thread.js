  function liveThread() {
    var ROW = {assistant: 'say', thinking: 'thinking', steer: 'steer', error: 'error'};
    var CLOSES_BURST = {assistant: 1, steer: 1, error: 1};
    var SIDE = {browser: 1, scenario: 1};
    var own = function (table, key) { return Object.prototype.hasOwnProperty.call(table, key); };
    var listeners = [], byCall = Object.create(null), byTitle = Object.create(null), bursts = Object.create(null);
    var burst = null, chapter = null, streamed = {plan: false, agents: false};
    var thread = {rows: [], highest: null, plan: null, agents: null, push: push, on: on, seed: seed};

    function on(fn) { listeners.push(fn); }

    function emit(type, payload, isNew) {
      listeners.forEach(function (fn) { fn(type, payload, isNew); });
    }

    function add(row) {
      thread.rows.push(row);
      emit('row', row, true);
    }

    function hasCall(r) { return r.call_id !== undefined && r.call_id !== null; }

    function tally(b) {
      var first = null, last = null;
      b.count = b.tools.length;
      b.kinds = {};
      b.failed = b.tools.filter(function (t) { return t.status === 'error'; });
      b.errors = b.failed.length;
      b.tools.forEach(function (t) {
        b.kinds[t.title] = (b.kinds[t.title] || 0) + 1;
        if (first === null || t.start_ts < first) first = t.start_ts;
        if (t.end_ts !== null && (last === null || t.end_ts > last)) last = t.end_ts;
      });
      b.dur = last === null ? null : last - first;
    }

    function start(r) {
      var row = {type: 'tool', seq: r.seq, call_id: hasCall(r) ? r.call_id : null, title: r.title, detail: r.detail,
                 status: r.status, start_ts: r.ts, end_ts: null, dur: null, output_preview: null, burst: null};
      var isNew = !burst;
      if (isNew) {
        burst = {type: 'burst', seq: r.seq, tools: [], count: 0, kinds: {}, errors: 0, dur: null, failed: []};
        bursts[r.seq] = burst;
      }
      row.burst = burst.seq;
      burst.tools.push(row);
      tally(burst);
      if (isNew) add(burst);
      else emit('row', burst, false);
      if (hasCall(r)) byCall[r.call_id] = row;
      else (byTitle[r.title] = byTitle[r.title] || []).push(row);
      add(row);
    }

    function finish(r) {
      var row;
      if (hasCall(r)) {
        row = byCall[r.call_id];
        delete byCall[r.call_id];
      } else {
        row = (byTitle[r.title] || []).shift();
      }
      if (!row) return;
      row.status = r.status;
      row.end_ts = r.ts;
      row.dur = r.ts - row.start_ts;
      row.output_preview = r.output_preview;
      tally(bursts[row.burst]);
      emit('row', bursts[row.burst], false);
      emit('row', row, false);
    }

    function interrupt() {
      var open = Object.keys(byCall).map(function (k) { return byCall[k]; });
      Object.keys(byTitle).forEach(function (k) { open = open.concat(byTitle[k]); });
      byCall = Object.create(null);
      byTitle = Object.create(null);
      burst = null;
      open.sort(function (a, b) { return a.seq - b.seq; });
      open.forEach(function (row) { row.status = 'interrupted'; });
      open.map(function (row) { return row.burst; })
        .filter(function (seq, i, all) { return all.indexOf(seq) === i; })
        .forEach(function (seq) { emit('row', bursts[seq], false); });
      open.forEach(function (row) { emit('row', row, false); });
    }

    function currentStep(plan) {
      var steps = Array.isArray(plan) ? plan : [];
      var find = function (status) { return steps.filter(function (p) { return p.status === status; })[0]; };
      return {steps: steps, step: find('in_progress') || find('pending') || null};
    }

    function chapters(r) {
      var cur = currentStep(r.plan), prior = chapter;
      if (prior && (!cur.step || cur.step.text !== prior.title)) {
        var moved = cur.steps.filter(function (p) { return p.text === prior.title; })[0];
        prior.state = moved ? moved.status : 'done';
        prior.dur = r.ts - prior.start_ts;
        chapter = null;
        emit('row', prior, false);
      }
      if (!cur.step) return;
      if (chapter) {
        if (chapter.state !== cur.step.status) {
          chapter.state = cur.step.status;
          emit('row', chapter, false);
        }
        return;
      }
      burst = null;
      chapter = {type: 'chapter', seq: r.seq, title: cur.step.text, state: cur.step.status, start_ts: r.ts, dur: null};
      add(chapter);
    }

    function state(key, r, seeded) {
      if (seeded && streamed[key]) return;
      if (!seeded) streamed[key] = true;
      thread[key] = r;
      emit(key, r);
    }

    function seed(telemetry) {
      if (telemetry.plan) state('plan', {kind: 'plan', plan: telemetry.plan, seeded: true}, true);
      if (telemetry.subagents) state('agents', {kind: 'subagent', subagents: telemetry.subagents, seeded: true}, true);
    }

    function push(r) {
      if (!r) return false;
      if (r.kind === 'end') {
        interrupt();
        chapter = null;
        return true;
      }
      if (typeof r.seq !== 'number' || (thread.highest !== null && r.seq <= thread.highest)) return false;
      var next = (thread.highest || 0) + 1;
      thread.highest = r.seq;
      if (r.seq > next) {
        burst = null;
        add({type: 'gap', seq: next, text: 'earlier events rotated'});
      }
      if (own(CLOSES_BURST, r.kind)) burst = null;
      if (r.kind === 'tool_start') start(r);
      else if (r.kind === 'tool_end') finish(r);
      else if (own(ROW, r.kind)) add({type: ROW[r.kind], seq: r.seq, record: r});
      else if (r.kind === 'plan') {
        state('plan', r);
        chapters(r);
      } else if (r.kind === 'subagent') state('agents', r);
      else if (own(SIDE, r.kind)) emit('side', r);
      else return false;
      return true;
    }

    return thread;
  }
