  var SD_NO_STREAM = 'No live transcript recorded for this run';
  var SD_STATES = {
    waiting: {gate: true, notice: 'Loading this run.'},
    readonly: {gate: true, notice: 'Read-only view. The live transcript needs a signed-in session.'},
    signin: {gate: true, notice: 'Read-only view. Sign in with GitHub to watch the live transcript.', signin: true},
    empty: {gate: true, notice: SD_NO_STREAM},
    cloud: {gate: true, notice: 'Cloud session running \u2014 open external link to watch live'},
    live: {transcript: true},
    ended: {},
    gone: {notice: SD_NO_STREAM}
  };
  var SD_STEER_STATUS = {queued: ['queued', 'warn'], delivered: ['delivered', 'ok'], applied: ['delivered', 'ok'],
                         rejected: ['rejected', 'bad'], failed: ['failed', 'bad']};

  function sdOwn(table, key) { return Object.prototype.hasOwnProperty.call(table, key); }

  function sdList(v) { return (Array.isArray(v) ? v : []).map(function (x) { return x || {}; }); }

  function sdSecs(t) {
    t = Math.max(0, t);
    return t < 10 ? t.toFixed(1) + 's' : dur(t);
  }

  function sdSection(cls) {
    var section = el('details', 'sd-section ' + cls);
    section.open = true;
    section.hidden = true;
    return section;
  }

  function replayable(j) {
    return !!j && j.finished === true && j.has_stream === true;
  }

  function sdButton(row, cls, label, onClick) {
    var button = add(row, el('button', cls, label));
    button.setAttribute('type', 'button');
    button.addEventListener('click', onClick);
    return button;
  }

  function rvJob(ctx) {
    var found = ctx.found, id = ctx.selection.id, r = found.row;
    if ((found.kind === 'running' || found.kind === 'queued') && (id === null || id === fullJobId(r.job_parts))) {
      return {row: r, live: true, started: found.kind === 'running'};
    }
    var visits = storyOrder(ctx.m.visits), i = visits.length;
    while (i-- && !tkHas(visits[i], id)) {}
    if (i < 0) return null;
    var jobs = visits[i].jobs.filter(function (j) { return id === null || fullJobId(j.job_parts) === id; });
    var row = jobs[jobs.length - 1], visit = visits[i], last = visit.jobs.slice(-1)[0] === row;
    var timed = last && !visit.current && known(visit.started_at) && known(visit.duration_seconds);
    return {row: row, live: false, started: false, next: last ? visits[i + 1] : null,
            visitEnd: timed ? visit.started_at + visit.duration_seconds : null};
  }
  function rvStrip(job) {
    var r = job.row;
    if (job.live) return PX.jobStrip(r, 12);
    return PX.strip('run-' + fullJobId(r.job_parts), {effect: 'off', tint: 'bot', bot: r.recipient, still: true, done: true,
                                                     cell: 4, height: 12});
  }
  function rvSlot(parent, cls, id) {
    var node = add(parent, el('div', cls));
    if (id) node.setAttribute('id', id);
    return node;
  }
  function rvGate(job) {
    if (!GH.on || !GH.login) return GH.on ? 'signin' : 'readonly';
    if (!job || !GH.replay) return 'empty';
    var r = job.row;
    return (job.live ? (r.telemetry || {}).has_stream === true : replayable(r)) ? null : 'empty';
  }
  var RV_DROPPED = 'Stream dropped. Reconnecting from event ';
  var RV_VERBS = {Read: 'Reading', Edit: 'Editing', Write: 'Editing', command: 'Running'};
  var RV_MARKER_PAST = {pause: 'paused', resume: 'resumed', stop: 'stopped'};
  function rvRunningWords(t) {
    if (!t) return 'Working';
    var verb = sdOwn(RV_VERBS, t.title) ? RV_VERBS[t.title] : t.title;
    var what = t.detail && verb && t.detail.indexOf(verb + ' ') === 0
      ? t.detail
      : [verb, t.detail].filter(Boolean).join(' ');
    return [what, sdSecs(Date.now() / 1000 - t.start_ts)].filter(Boolean).join(' · ');
  }
  function rvSquare() {
    var sq = el('span', 'rv-square');
    sq.setAttribute('aria-hidden', 'true');
    for (var i = 0; i < 4; i++) add(sq, el('span'));
    return sq;
  }
  function rvClock(ts) {
    var at = new Date(ts * 1000);
    return [at.getHours(), at.getMinutes(), at.getSeconds()].map(pad).join(':');
  }
  function rvFold(node, view, row, open, kids) {
    var head = add(node, el('button', 'rv-fold'));
    head.type = 'button';
    head.setAttribute('aria-expanded', String(open));
    kids.concat([el('span', 'rv-fold-word', open ? 'hide' : 'show')]).forEach(function (k) { add(head, k); });
    head.addEventListener('click', function () {
      view.open[row.seq] = !open;
      view.paint(row);
    });
  }
  function rvTool(list, t) {
    var line = add(list, el('div', 'rv-tool'));
    add(line, el('span', 'rv-tool-time', rvClock(t.start_ts)));
    add(line, el('span', 'rv-tool-title', t.title));
    add(line, el('span', 'rv-tool-detail', t.detail));
    add(line, el('span', 'rv-tool-status' + (t.status === 'error' ? ' rv-bad' : ''), t.status));
    add(line, el('span', 'rv-tool-dur', t.dur === null ? '' : sdSecs(t.dur)));
  }
  var RV_RENDER = {
    say: function (node, row) { node.textContent = row.record.text; },
    gap: function (node, row) { node.textContent = row.text; },
    error: function (node, row) { node.textContent = row.record.title; },
    burst: function (node, b, view) {
      var open = sdOwn(view.open, b.seq) ? view.open[b.seq] : view.all;
      var kinds = Object.keys(b.kinds).map(function (k) { return k + ' ' + b.kinds[k]; });
      var head = [el('b', null, b.count + (b.count === 1 ? ' action' : ' actions')), el('span', null, kinds.join(' · '))];
      if (b.errors) head.push(el('span', 'rv-bad', b.errors + (b.errors === 1 ? ' error' : ' errors')));
      if (b.dur !== null) head.push(el('span', 'rv-burst-dur', sdSecs(b.dur)));
      rvFold(node, view, b, open, head);
      if (open) b.tools.forEach(rvTool.bind(null, add(node, el('div', 'rv-tools'))));
      b.failed.forEach(function (t) {
        if (t.end_ts === null) return;
        var box = add(node, el('div', 'rv-fail'));
        add(box, el('span', 'rv-bad', [t.title, t.detail, 'error', sdSecs(t.dur)].filter(Boolean).join(' · ')));
        if (t.output_preview) add(box, el('pre', null, t.output_preview));
      });
    },
    thinking: function (node, row, view) {
      var r = row.record, open = view.open[row.seq] === true, ms = r.duration_ms;
      rvFold(node, view, row, open, [el('span', null, typeof ms === 'number' ? 'thought for ' + dur(ms / 1000) : 'thought')]);
      if (open && r.text) add(node, el('p', 'rv-thought', r.text));
    },
    steer: function (node, row) {
      var r = row.record;
      if (sdOwn(RV_MARKER_PAST, r.op)) {
        var done = r.status === 'delivered' || r.status === 'applied';
        var bad = r.status === 'rejected' || r.status === 'failed';
        var verb = done ? RV_MARKER_PAST[r.op] + ' the run' : 'asked to ' + r.op + ' · ' + r.status;
        add(node, el('div', 'rv-marker rv-marker-' + r.op + (bad ? ' rv-bad' : ''),
                     [r.actor, verb].filter(Boolean).join(' ')));
        return;
      }
      var status = sdOwn(SD_STEER_STATUS, r.status) ? SD_STEER_STATUS[r.status] : [r.status, 'muted'];
      if (r.status === 'queued') status = ['queued', 'muted'];
      var box = add(node, el('div', 'rv-steer-box rv-steer-' + status[1])), head = add(box, el('p', 'rv-steer-head'));
      add(head, el('b', null, r.actor));
      add(head, chip(status[0], status[1]));
      if (r.pinned_to_pr === true && !ghOut(head, r.pin_url, 'pinned to PR')) add(head, el('span', null, 'pinned to PR'));
      if (r.reason) add(box, el('div', 'rv-bad', r.reason));
      if (typeof r.text === 'string' && r.text) add(box, el('p', 'rv-steer-text', r.text));
    },
    chapter: function (node, c) {
      add(node, el('span', 'rv-mark rv-mark-' + c.state)).setAttribute('aria-hidden', 'true');
      add(node, el('span', null, c.title));
      add(node, el('span', 'rv-chapter-dur', c.dur === null ? '' : dur(c.dur)));
    }
  };
  function rvAtBottom(node) { return node.scrollHeight - node.scrollTop - node.clientHeight < 8; }
  var RUN_VIEW = {
    mount: function (host) {
      var view = this, root = el('div', 'rv'), main = rvSlot(root, 'rv-main');
      this.host = host;
      this.job = null;
      this.run = null;
      this.ctx = null;
      this.end = null;
      this.state = null;
      this.view = null;
      this.source = null;
      this.bySeq = null;
      this.nodes = {
        strip: rvSlot(main, 'rv-strip'),
        head: rvSlot(main, 'rv-head', 'run-head'),
        thread: rvSlot(main, 'rv-thread', 'run-thread'),
        pill: add(main, el('button', 'rv-pill')),
        composer: rvSlot(main, 'rv-composer', 'run-composer'),
        rail: rvSlot(rvSlot(root, 'rv-side'), 'rv-rail', 'run-rail'),
        plan: sdSection('rr-plan'),
        tests: sdSection('rr-tests'),
        run: sdSection('rr-run'),
        list: null,
        all: null,
        running: null,
        drop: null
      };
      this.nodes.thread.setAttribute('aria-label', 'Run thread');
      this.nodes.thread.addEventListener('scroll', function () { view.follow(rvAtBottom(view.nodes.thread)); });
      this.nodes.pill.type = 'button';
      this.nodes.pill.hidden = true;
      this.nodes.pill.addEventListener('click', function () { view.toEnd(); });
      host.replaceChildren(root);
    },
    update: function (ctx) {
      var job = rvJob(ctx), n = this.nodes, id = job ? fullJobId(job.row.job_parts) : null;
      this.ctx = ctx;
      n.strip.replaceChildren.apply(n.strip, job ? [rvStrip(job)] : []);
      if (id !== this.job) {
        this.dispose();
        this.job = id;
        this.state = null;
        this.view = null;
        this.agentList = undefined;
        this.pausedAt = null;
        this.stoppedBy = null;
        this.streamEndedAt = null;
      }
      var gate = rvGate(job), summary = job && rrSummary(ctx, job);
      this.run = job;
      this.summary = summary;
      this.finished = job && (job.row.finished || (summary && summary.finished));
      var signedOut = gate === 'readonly' || gate === 'signin';
      if (signedOut) this.dispose();
      if (this.source) this.live();
      if (signedOut || !this.state || SD_STATES[this.state].gate) {
        this.chapters = Object.create(null);
        this.steps = summary && summary.plan;
        if (gate) this.show(gate);
        else this.connect(job);
        this.paintPlan();
      }
      this.paintHead();
      rvSyncSteer(this, job);
      reEnd(this, ctx, job);
      this.paintRun();
    },
    paintPlan: function () {
      rrPlan(this.nodes.plan, this.steps, this.ended(), this.chapters);
      this.paintHead();
    },
    paintHead: function () {
      var n = this.nodes, box = this.controls && this.controls.box;
      var kids = this.run ? rrHead(this) : [];
      if (this.run) kids.push(rrSummaryRow(this.steps, this.summary || {}, function () { rrSheet('rail', 'This run', [n.rail]); }));
      if (box && box.parentNode === n.head) {
        while (n.head.children.length && n.head.children[0] !== box) n.head.removeChild(n.head.children[0]);
        kids.forEach(function (k) { n.head.insertBefore(k, box); });
      } else {
        if (box) kids.push(box);
        n.head.replaceChildren.apply(n.head, kids);
      }
    },
    paintRun: function () {
      var t = this.summary, live = !this.finished && this.agentList !== undefined;
      var agents = live ? this.agentList : t && t.subagents;
      rrTests(this.nodes.tests, t);
      rrThisRun(this.nodes.run, t, this.ended(), agents, this.run && this.run.row);
    },
    ended: function () { return !!(this.finished || this.state === 'ended'); },
    show: function (state) {
      var spec = SD_STATES[state], n = this.nodes;
      var view = spec.signin ? [state, GH.flow && GH.flow.code, GH.note].join('|') : state;
      if (view === this.view) return;
      this.view = view;
      this.state = state;
      if (spec.gate) n.rail.replaceChildren(n.plan, n.tests, n.run);
      if (state === 'ended') {
        this.streamEndedAt = Date.now() / 1000;
        this.paintPlan();
        this.paintRun();
      } else this.paintHead();
      if (spec.notice) {
        this.follow(true);
        n.thread.replaceChildren(el('p', 'rv-notice', spec.notice));
        if (spec.signin) ghAuth(add(n.thread, el('div', 'rv-auth')));
      }
      if (this.ctx) reEnd(this, this.ctx, this.run);
    },
    paint: function (row) {
      var node = this.bySeq[row.seq];
      node.replaceChildren();
      RV_RENDER[row.type](node, row, this);
    },
    row: function (row, isNew) {
      if (row.type === 'tool') {
        if (row.status === 'running' && row.end_ts === null) this.running[row.seq] = row;
        else delete this.running[row.seq];
        this.live();
      }
      if (!sdOwn(RV_RENDER, row.type)) return;
      if (isNew) {
        if (row.type === 'steer' && ['applied', 'delivered'].indexOf(row.record.status) >= 0) {
          var r = row.record;
          if (r.op === 'pause') this.pausedAt = r.ts;
          if (r.op === 'resume') this.pausedAt = null;
          if (r.op === 'stop') this.stoppedBy = r.actor;
        }
        var queued = row.type === 'steer' && rvSettle(this.pending, row.record);
        var node = this.bySeq[row.seq] = queued || add(this.nodes.list, el('li', 'rv-' + row.type));
        node.setAttribute('data-seq', String(row.seq));
        if (row.type === 'chapter') this.chapters[row.title] = node;
      }
      if (row.type === 'burst') this.bursts[row.seq] = row;
      this.paint(row);
      this.changed = true;
    },
    agents: function (r) {
      var view = this, seen = Object.create(null);
      sdList(r.subagents).concat(sdList(r.updates)).sort(function (a, b) {
        return typeof a.id === 'number' && typeof b.id === 'number' ? a.id - b.id : 0;
      }).forEach(function (a) {
        var label = a.description ? a.kind + ': ' + a.description : a.kind, base = label + '\n' + a.started_at;
        var key = typeof a.id === 'number' ? 'id ' + a.id : base + '\n' + (seen[base] = (seen[base] || 0) + 1);
        var node = view.agentRows[key];
        var ran = typeof a.started_at === 'number' && typeof a.finished_at === 'number';
        var status = a.status !== 'running' && ran ? a.status + ' · ' + sdSecs(a.finished_at - a.started_at) : a.status;
        if (!node) node = view.agentRows[key] = add(view.nodes.list, el('li', 'rv-agent'));
        else if (node.status === status) return;
        node.status = status;
        node.replaceChildren(el('span', 'rv-agent-tag', 'sub-agent'), el('span', null, label),
                             el('span', 'rv-agent-status', status));
        view.changed = true;
      });
    },
    live: function () {
      var n = this.nodes, seqs = Object.keys(this.running).map(Number);
      var t = seqs.length ? this.running[Math.max.apply(null, seqs)] : null;
      n.running.hidden = !this.source || !n.drop.hidden || this.ended();
      if (n.running.hidden) return;
      n.running.replaceChildren(rvSquare(), el('b', null, rvRunningWords(t)), el('span', 'rv-follow', 'following live'));
    },
    showAll: function (all) {
      var view = this;
      this.all = all;
      this.nodes.all.textContent = all ? 'fold all actions' : 'show all actions';
      this.nodes.all.setAttribute('aria-pressed', String(all));
      Object.keys(this.bursts).forEach(function (seq) {
        delete view.open[seq];
        view.paint(view.bursts[seq]);
      });
    },
    follow: function (on) {
      this.following = on;
      if (!on) return;
      this.unseen = 0;
      this.nodes.pill.hidden = true;
    },
    toEnd: function () {
      var t = this.nodes.thread;
      t.scrollTop = t.scrollHeight;
      this.follow(true);
    },
    arrived: function () {
      if (this.following) {
        this.toEnd();
        return;
      }
      this.unseen += 1;
      this.nodes.pill.textContent = this.unseen + ' new · jump to live';
      this.nodes.pill.hidden = false;
    },
    connect: function (job) {
      var view = this, n = this.nodes, thread = liveThread();
      this.dispose();
      var source = new EventSource('/api/jobs/' + encodeURIComponent(this.job) + '/stream');
      var mine = function () { return view.source === source; };
      this.source = source;
      this.pending = [];
      this.bySeq = Object.create(null);
      this.bursts = Object.create(null);
      this.running = Object.create(null);
      this.agentRows = Object.create(null);
      this.open = Object.create(null);
      n.all = el('button', 'rv-all');
      n.all.type = 'button';
      n.all.addEventListener('click', function () { view.showAll(!view.all); });
      this.showAll(false);
      n.list = el('ol', 'rv-rows');
      n.running = el('div', 'rv-running');
      n.running.hidden = true;
      n.drop = el('p', 'rv-drop');
      n.drop.hidden = true;
      n.thread.replaceChildren(n.all, n.list, n.running, n.drop);
      n.rail.replaceChildren(n.plan, n.tests, n.run);
      this.follow(true);
      thread.on(function (type, payload, isNew) {
        if (type === 'row') view.row(payload, isNew);
        else if (type === 'agents') {
          view.agentList = payload.subagents;
          view.paintRun();
          if (!payload.seeded) view.agents(payload);
        }
      });
      thread.seed(job.row.telemetry || {});
      this.show('live');
      this.live();
      source.onopen = function () {
        if (!mine()) return;
        n.drop.hidden = true;
        view.live();
      };
      source.onmessage = function (e) {
        var record;
        if (!mine()) return;
        try { record = JSON.parse(e.data); } catch (err) { return; }
        view.changed = false;
        if (thread.push(record) && record.kind === 'plan') {
          view.steps = record.plan;
          view.paintPlan();
        }
        if (view.changed) view.arrived();
      };
      source.addEventListener('end', function () {
        if (!mine()) return;
        thread.push({kind: 'end'});
        view.dispose();
        view.show('ended');
      });
      source.onerror = function () {
        if (!mine()) return;
        if (source.readyState === EventSource.CLOSED) {
          view.dispose();
          view.show(thread.highest === null ? 'gone' : 'ended');
        } else if (thread.highest !== null) {
          n.drop.textContent = RV_DROPPED + thread.highest + '…';
          n.drop.hidden = false;
          view.live();
        }
      };
    },
    dispose: function () {
      rvClearSteer(this);
      if (!this.source) return;
      this.pending = null;
      this.source.close();
      this.source = null;
      this.nodes.drop.hidden = true;
      this.nodes.running.hidden = true;
    },
    unmount: function () {
      this.dispose();
      this.host.replaceChildren();
      this.host = null;
      this.nodes = null;
    }
  };
  tkRegister('job', RUN_VIEW);
