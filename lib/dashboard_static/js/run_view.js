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
  var RUN_VIEW = {
    mount: function (host) {
      var root = el('div', 'rv'), main = rvSlot(root, 'rv-main');
      this.host = host;
      this.opener = null;
      this.gate = null;
      this.nodes = {
        strip: rvSlot(main, 'rv-strip'),
        head: rvSlot(main, 'rv-head', 'run-head'),
        bar: rvSlot(main, 'rv-bar'),
        thread: rvSlot(main, 'rv-thread', 'run-thread'),
        composer: rvSlot(main, 'rv-composer', 'run-composer'),
        rail: rvSlot(rvSlot(root, 'rv-side'), 'rv-rail', 'run-rail')
      };
      this.nodes.thread.setAttribute('aria-label', 'Run thread');
      host.replaceChildren(root);
    },
    update: function (ctx) {
      var job = rvJob(ctx), n = this.nodes;
      n.strip.replaceChildren.apply(n.strip, job ? [rvStrip(job)] : []);
      var opener = job && job.started ? fullJobId(job.row.job_parts) : null;
      if (opener !== this.opener) {
        this.opener = opener;
        var open = opener && drawerTrigger(job.row, 'lr-open', 'Open live transcript');
        n.bar.replaceChildren.apply(n.bar, open ? [open] : []);
      }
      var state = rvGate(job), spec = state && SD_STATES[state];
      var gate = spec && spec.signin ? [state, GH.flow && GH.flow.code, GH.note].join('|') : state;
      if (gate === this.gate) return;
      this.gate = gate;
      n.thread.replaceChildren.apply(n.thread, spec ? [el('p', 'rv-notice', spec.notice)] : []);
      if (spec && spec.signin) ghAuth(add(n.thread, el('div', 'rv-auth')));
    },
    unmount: function () { this.host.replaceChildren(); this.host = null; this.nodes = null; }
  };
  tkRegister('job', RUN_VIEW);
