  var TK = {host: null, key: null, view: null};
  var TK_VIEWS = {};
  function tkRegister(kind, renderer) { TK_VIEWS[kind] = renderer; }
  function tkHost() {
    if (!TK.host) {
      TK.host = el('section', 'tk-view');
      TK.host.setAttribute('id', 'tk-view');
    }
    return TK.host;
  }
  function tkViewSync(ctx) {
    var sel = ctx ? ctx.selection : null, key = sel ? sel.key : null;
    if (key !== TK.key) {
      if (TK.view) TK.view.unmount();
      TK.key = key;
      TK.view = sel && TK_VIEWS[sel.kind] || null;
      if (TK.view) TK.view.mount(tkHost(), sel);
    }
    if (TK.view) TK.view.update(ctx);
  }
  function tkHas(v, id) {
    return (v.jobs || []).some(function (j) { return id === null || fullJobId(j.job_parts) === id; });
  }
  function tkRun(found, id) {
    return (found.qa || []).filter(function (r) { return fullJobId(r.run) === id; })[0] || null;
  }
  function tkSelection(found, m) {
    var at = ':' + found.address, job = hashParam('job'), qa = hashParam('qa'), lane = hashParam('lane');
    if (job && storyOrder(m.visits).some(function (v) { return tkHas(v, job); })) {
      return {kind: 'job', id: job, key: 'job:' + job + at};
    }
    var run = qa && tkRun(found, qa);
    if (!run) return {kind: 'job', id: null, key: 'job' + at};
    var n = /^[0-9]+$/.test(lane || '') ? Number(lane) : 0;
    if (n >= 1 && n <= run.lanes) return {kind: 'lane', id: qa, lane: n, key: 'lane:' + qa + ':' + n + at};
    return {kind: 'qa', id: qa, key: 'qa:' + qa + at};
  }
  var TK_QA = {
    mount: function (host) { this.host = host; },
    update: function (ctx) {
      var sel = ctx.selection, run = tkRun(ctx.found, sel.id);
      if (!run) return this.host.replaceChildren();
      var line = qaRunLine(ctx.found.row, run, RECORDS.epoch);
      if (sel.kind === 'lane') add(line, el('span', 'tk-tag', 'lane ' + sel.lane + ' of ' + run.lanes));
      this.host.replaceChildren(line);
    },
    unmount: function () { this.host.replaceChildren(); this.host = null; }
  };
  tkRegister('qa', TK_QA);
  tkRegister('lane', TK_QA);
