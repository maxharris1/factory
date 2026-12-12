  function qaRunBody(view, run) {
    if (!GH.sessionKnown || view.status === 'loading') {
      var bars = el('div', 'qa-bars');
      bars.setAttribute('aria-hidden', 'true');
      [0, 1, 2].forEach(function () { add(bars, el('span', 'qa-bar')); });
      return bars;
    }
    var box = el('div', 'qa-body');
    if (view.status === 'error') {
      add(box, el('p', null, "Could not load this run's detail."));
      add(box, el('button', 'qa-retry', 'Try again')).addEventListener('click', function () { view.load(); });
    } else if (view.status === 'ok') {
      var rows = view.detail.scenarios || [];
      var verified = rows.filter(function (s) { return s.result === 'verified'; }).length;
      add(box, el('p', null, verified + ' of ' + rows.length + ' verified'));
    } else {
      add(box, el('p', 'qa-summary', 'Summary only.'));
      add(box, el('p', null, "This dashboard does not serve QA run detail; the run's static page has its files."));
      add(add(box, el('p')), link('qa-page', qaHref(run.run))).textContent = 'Open the run page';
    }
    return box;
  }
  var QA_RUN = {
    mount: function (host, sel) {
      this.host = host;
      this.id = sel.id;
      this.status = null;
      this.detail = null;
      this.token = {};
    },
    update: function (ctx) {
      this.ctx = ctx;
      var run = tkRun(ctx.found, this.id), view = this;
      if (!run) return this.host.replaceChildren();
      if (!GH.sessionKnown && GH.waiting.indexOf(this.wake) < 0) {
        this.wake = this.wake || function () { if (view.host) view.update(view.ctx); };
        GH.waiting.push(this.wake);
      }
      if (!(GH.qaDetail && GH.login)) this.status = 'summary';
      else if (this.status === null || this.status === 'summary') return this.load();
      this.host.replaceChildren(qaRunLine(ctx.found.row, run, RECORDS.epoch), qaRunBody(this, run));
    },
    load: function () {
      var view = this, token = this.token;
      this.status = 'loading';
      ghGet('/api/qa/runs/' + this.id).then(function (res) {
        if (view.token !== token) return;
        view.status = res.status === 200 ? 'ok' : res.status === 404 ? 'gone' : 'error';
        view.detail = res.status === 200 ? res.data : null;
        view.update(view.ctx);
      });
      this.update(this.ctx);
    },
    unmount: function () {
      this.token = null;
      this.host.replaceChildren();
      this.host = null;
    }
  };
  tkRegister('qa', QA_RUN);
