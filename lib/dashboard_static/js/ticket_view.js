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
  function tkJobPanels(ctx) {
    var found = ctx.found;
    if (found.kind === 'running' || found.kind === 'queued') return [liverun(found.row, found.kind === 'running')];
    var visits = storyOrder(ctx.m.visits), i = visits.length;
    while (i-- && !(visits[i].jobs || []).length) {}
    if (i < 0) return [];
    var box = el('div', 'tk-visit');
    storyHead(box, visits[i], i, ctx.m, false);
    return [box];
  }
  var TK_JOB = {
    mount: function (host) { this.host = host; },
    update: function (ctx) { this.host.replaceChildren.apply(this.host, tkJobPanels(ctx)); },
    unmount: function () { this.host.replaceChildren(); this.host = null; }
  };
  tkRegister('job', TK_JOB);
