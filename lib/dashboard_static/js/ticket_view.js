  var TK = {host: null, key: null, view: null, watching: null};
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
    TK.watching = sel && sel.watch ? sel.id : null;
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
  function tkCurrentQa(found) {
    var key = threadKey(found.row || found);
    return ((latest.qa || {}).runs || []).filter(function (r) { return threadKey(r) === key; });
  }
  function tkRun(found, id) {
    function matches(r) { return fullJobId(r.run) === id; }
    return (found.qa || []).find(matches) || tkCurrentQa(found).find(matches) || null;
  }
  function tkActiveQa(found) {
    var key = threadKey(found.row);
    function otherJob(j) { return j.action !== 'qa' && threadKey(j) === key; }
    if (latest.running.some(otherJob) || latest.queued.some(otherJob)) return null;
    var runs = tkCurrentQa(found), report = null;
    for (var i = runs.length - 1; i >= 0; i--) {
      var r = runs[i];
      if (r.arm !== 'primary') continue;
      if (r.state === 'running' || r.state === 'queued') return fullJobId(r.run);
      if (r.state === 'reported' && fullJobId(r.run) === TK.watching) report = TK.watching;
    }
    return report;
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
    if (!run) {
      var active = !job && !qa && !lane && tkActiveQa(found);
      if (active) return {kind: 'qa', id: active, watch: true, key: 'qa:' + active + at};
      return {kind: 'job', id: null, key: 'job' + at};
    }
    var n = /^[0-9]+$/.test(lane || '') ? Number(lane) : 0, nos = Array.isArray(run.lane_nos) ? run.lane_nos : [];
    if (n >= 1 && nos.indexOf(n) >= 0 && /^[a-f0-9]{32}$/.test(job || '')) {
      return {kind: 'job', id: job, laneOf: run, key: 'job:' + job + at};
    }
    if (n >= 1 && nos.indexOf(n) >= 0) return {kind: 'lane', id: qa, lane: n, key: 'lane:' + qa + ':' + n + at};
    return {kind: 'qa', id: qa, key: 'qa:' + qa + at};
  }
