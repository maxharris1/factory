  function rvJob(ctx) {
    var found = ctx.found, id = ctx.selection.id, r = found.row;
    if ((found.kind === 'running' || found.kind === 'queued') && (id === null || id === fullJobId(r.job_parts))) {
      return {row: r, live: true, started: found.kind === 'running'};
    }
    var visits = storyOrder(ctx.m.visits), i = visits.length;
    while (i-- && !tkHas(visits[i], id)) {}
    if (i < 0) return null;
    var jobs = visits[i].jobs.filter(function (j) { return id === null || fullJobId(j.job_parts) === id; });
    return {row: jobs[jobs.length - 1], live: false, started: false};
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
  var RV_RENDER = {
    say: function (node, row) { node.textContent = row.record.text; },
    gap: function (node, row) { node.textContent = row.text; },
    burst: function (node, b) {
      var kinds = Object.keys(b.kinds).map(function (k) { return k + ' ' + b.kinds[k]; });
      add(node, el('b', null, b.count + (b.count === 1 ? ' action' : ' actions')));
      add(node, el('span', null, kinds.join(' · ')));
      if (b.errors) add(node, el('span', 'rv-burst-error', b.errors + (b.errors === 1 ? ' error' : ' errors')));
      if (b.dur !== null) add(node, el('span', 'rv-burst-dur', sdSecs(b.dur)));
    }
  };
  var RUN_VIEW = {
    mount: function (host) {
      var root = el('div', 'rv'), main = rvSlot(root, 'rv-main');
      this.host = host;
      this.opener = null;
      this.job = null;
      this.state = null;
      this.view = null;
      this.source = null;
      this.bySeq = null;
      this.nodes = {
        strip: rvSlot(main, 'rv-strip'),
        head: rvSlot(main, 'rv-head', 'run-head'),
        bar: rvSlot(main, 'rv-bar'),
        thread: rvSlot(main, 'rv-thread', 'run-thread'),
        composer: rvSlot(main, 'rv-composer', 'run-composer'),
        rail: rvSlot(rvSlot(root, 'rv-side'), 'rv-rail', 'run-rail'),
        badge: el('span', 'sd-badge'),
        list: null,
        drop: null
      };
      this.nodes.thread.setAttribute('aria-label', 'Run thread');
      host.replaceChildren(root);
    },
    update: function (ctx) {
      var job = rvJob(ctx), n = this.nodes, id = job ? fullJobId(job.row.job_parts) : null;
      n.strip.replaceChildren.apply(n.strip, job ? [rvStrip(job)] : []);
      var opener = job && job.started ? id : null;
      if (opener !== this.opener) {
        this.opener = opener;
        var open = opener && drawerTrigger(job.row, 'lr-open', 'Open live transcript');
        n.bar.replaceChildren.apply(n.bar, open ? [open] : []);
      }
      if (id !== this.job) {
        this.dispose();
        this.job = id;
        this.state = null;
        this.view = null;
      }
      var gate = rvGate(job);
      if (gate === 'readonly' || gate === 'signin') this.dispose();
      else if (this.state && !SD_STATES[this.state].gate) return;
      if (gate) this.show(gate);
      else this.connect(job);
    },
    show: function (state) {
      var spec = SD_STATES[state], n = this.nodes;
      var view = spec.signin ? [state, GH.flow && GH.flow.code, GH.note].join('|') : state;
      if (view === this.view) return;
      this.view = view;
      this.state = state;
      n.badge.textContent = spec.badge || '';
      n.badge.className = 'sd-badge sd-badge-' + state;
      n.head.replaceChildren.apply(n.head, spec.badge ? [n.badge] : []);
      if (spec.gate) n.rail.replaceChildren();
      if (!spec.notice) return;
      n.thread.replaceChildren(el('p', 'rv-notice', spec.notice));
      if (spec.signin) ghAuth(add(n.thread, el('div', 'rv-auth')));
    },
    row: function (row, isNew) {
      if (!sdOwn(RV_RENDER, row.type)) return;
      var node = this.bySeq[row.seq];
      if (isNew) {
        node = this.bySeq[row.seq] = add(this.nodes.list, el('li', 'rv-' + row.type));
        node.setAttribute('data-seq', String(row.seq));
      } else {
        node.replaceChildren();
      }
      RV_RENDER[row.type](node, row);
    },
    connect: function (job) {
      var view = this, n = this.nodes, thread = liveThread();
      var side = {plan: sdSection('sd-plan'), agents: sdSection('sd-agents')};
      this.dispose();
      var source = new EventSource('/api/jobs/' + encodeURIComponent(this.job) + '/stream');
      var mine = function () { return view.source === source; };
      this.source = source;
      this.bySeq = Object.create(null);
      n.list = el('ol', 'rv-rows');
      n.drop = el('p', 'rv-drop');
      n.drop.hidden = true;
      n.thread.replaceChildren(n.list, n.drop);
      n.rail.replaceChildren(side.plan, side.agents);
      thread.on(function (type, payload, isNew) {
        if (type === 'row') view.row(payload, isNew);
        else if (type === 'plan' || type === 'agents') SD_RENDER[type](side, payload);
      });
      thread.seed(job.row.telemetry || {});
      this.show('live');
      source.onopen = function () { if (mine()) n.drop.hidden = true; };
      source.onmessage = function (e) {
        var record;
        if (!mine()) return;
        try { record = JSON.parse(e.data); } catch (err) { return; }
        thread.push(record);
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
        }
      };
    },
    dispose: function () {
      if (!this.source) return;
      this.source.close();
      this.source = null;
      this.nodes.drop.hidden = true;
    },
    unmount: function () {
      this.dispose();
      this.host.replaceChildren();
      this.host = null;
      this.nodes = null;
    }
  };
  tkRegister('job', RUN_VIEW);
