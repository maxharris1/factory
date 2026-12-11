  function liveThread() {
    var ROW = {assistant: 'say', thinking: 'thinking', steer: 'steer', error: 'error'};
    var STATE = {plan: 'plan', subagent: 'agents'};
    var SIDE = {browser: 1, scenario: 1};
    var own = function (table, key) { return Object.prototype.hasOwnProperty.call(table, key); };
    var listeners = [], byCall = Object.create(null), byTitle = Object.create(null);
    var thread = {rows: [], highest: null, push: push, on: on};

    function on(fn) { listeners.push(fn); }

    function emit(type, payload, isNew) {
      listeners.forEach(function (fn) { fn(type, payload, isNew); });
    }

    function add(row) {
      thread.rows.push(row);
      emit('row', row, true);
    }

    function hasCall(r) { return r.call_id !== undefined && r.call_id !== null; }

    function start(r) {
      var row = {type: 'tool', seq: r.seq, call_id: hasCall(r) ? r.call_id : null, title: r.title, detail: r.detail,
                 status: r.status, start_ts: r.ts, end_ts: null, dur: null, output_preview: null};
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
      emit('row', row, false);
    }

    function interrupt() {
      var open = Object.keys(byCall).map(function (k) { return byCall[k]; });
      Object.keys(byTitle).forEach(function (k) { open = open.concat(byTitle[k]); });
      byCall = Object.create(null);
      byTitle = Object.create(null);
      open.sort(function (a, b) { return a.seq - b.seq; }).forEach(function (row) {
        row.status = 'interrupted';
        emit('row', row, false);
      });
    }

    function push(r) {
      if (!r) return false;
      if (r.kind === 'end') {
        interrupt();
        return true;
      }
      if (typeof r.seq !== 'number' || (thread.highest !== null && r.seq <= thread.highest)) return false;
      thread.highest = r.seq;
      if (r.kind === 'tool_start') start(r);
      else if (r.kind === 'tool_end') finish(r);
      else if (own(ROW, r.kind)) add({type: ROW[r.kind], seq: r.seq, record: r});
      else if (own(STATE, r.kind)) emit(STATE[r.kind], r);
      else if (own(SIDE, r.kind)) emit('side', r);
      else return false;
      return true;
    }

    return thread;
  }
