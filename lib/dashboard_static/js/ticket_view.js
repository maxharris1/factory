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
  function tkJob(m, id) {
    var jobs = [].concat.apply([], storyOrder(m.visits).map(function (v) { return v.jobs || []; }));
    return jobs.filter(function (j) { return fullJobId(j.job_parts) === id; })[0] || null;
  }
  function tkSelection(found, m) {
    var at = ':' + found.address, job = hashParam('job'), qa = hashParam('qa'), lane = hashParam('lane');
    var picked = job && tkJob(m, job), ran = picked && picked.qa && fullJobId(picked.qa.run);
    if (ran && tkRun(found, ran)) return {kind: 'qa', id: ran, job: job, key: 'qa:' + ran + at};
    if (picked) return {kind: 'job', id: job, key: 'job:' + job + at};
    var run = qa && tkRun(found, qa);
    if (!run) return {kind: 'job', id: null, key: 'job' + at};
    var n = /^[0-9]+$/.test(lane || '') ? Number(lane) : 0, nos = Array.isArray(run.lane_nos) ? run.lane_nos : [];
    if (n >= 1 && nos.indexOf(n) >= 0) return {kind: 'lane', id: qa, lane: n, key: 'lane:' + qa + ':' + n + at};
    return {kind: 'qa', id: qa, key: 'qa:' + qa + at};
  }
  var TK_QA = {
    mount: function (host) { this.host = host; },
    update: function (ctx) {
      var sel = ctx.selection, run = tkRun(ctx.found, sel.id);
      if (!run) return this.host.replaceChildren();
      var line = qaRunLine(ctx.found.row, run, RECORDS.epoch);
      if (sel.kind === 'lane') add(line, el('span', 'tk-tag', 'lane ' + sel.lane + ' of ' + run.lane_nos.length));
      this.host.replaceChildren(line);
    },
    unmount: function () { this.host.replaceChildren(); this.host = null; }
  };
  tkRegister('lane', TK_QA);
