  var QA_REREAD_MS = 5000;
  var QA_WORDS = {verified: 'verified', failed: 'failed', 'needs-human': 'needs you', inconclusive: 'inconclusive'};
  var QA_ORDER = {failed: 1, 'needs-human': 2, inconclusive: 3, verified: 4};
  var QA_IDS = new Intl.Collator(undefined, {numeric: true});
  var QA_KINDS = {head: 'this change', 'base-check': 'before it', regression: 'regression'};
  var QA_VERDICTS = {PASS: 'ok', FAIL: 'bad', BLOCKED: 'muted'};
  var QA_DONE = ['reported', 'cancelled'];
  var QA_CANCELLED = {'job-failed': 'The QA job failed before it reported.',
                      'job-cancelled': 'The QA job was cancelled before it reported.'};
  var QA_RUNNERS = {'cursor-cloud': 'Cursor', 'claude-cloud': 'Claude',
                    'local-docker': 'Local Docker', 'gemini-trial': 'Gemini'};
  var QA_MOVE_REASONS = {'usage-limit': 'usage limit', unavailable: 'unavailable', busy: 'busy',
                         paused: 'paused', 'not-set-up': 'not set up', unknown: 'cause unavailable'};
  function qaRunnerName(name) { return QA_RUNNERS[name] || name || 'unknown runner'; }
  function qaMoveReason(reason) { return QA_MOVE_REASONS[reason] || 'cause unavailable'; }
  function qaRouteSummary(route, fallback) {
    var moves = route && Array.isArray(route.moves) ? route.moves : [];
    if (!moves.length) return fallback;
    var hops = [], seen = {};
    moves.forEach(function (m) {
      var key = [m.from || '', m.to || '', m.reason || ''].join('|');
      if (seen[key]) return;
      seen[key] = true;
      hops.push(m);
    });
    var parts = [qaRunnerName(route.primary || hops[0].from) + ' first'];
    hops.forEach(function (m, i) {
      parts.push(qaMoveReason(m.reason));
      if (m.to) parts.push(qaRunnerName(m.to) + (i === hops.length - 1 ? ' fallback' : ''));
    });
    return parts.join(' · ');
  }
  function qaRouteRefusal(route, run) {
    if (!route || route.start !== 'not-started') return null;
    var moves = Array.isArray(route.moves) ? route.moves : [];
    var last = moves.length ? moves[moves.length - 1].to : null;
    var who = qaRunnerName(route.serving || last || route.primary || (run && run.runner));
    var why = route.refusal === 'workspace' ? who + ' refused the workspace before accepting the run.'
      : route.refusal === 'setup' ? who + ' refused setup before accepting the run.'
      : who + ' could not accept the run.';
    var ran = typeof route.executed === 'number' ? route.executed : 0;
    return el('p', 'qa-route-note', why + ' No tests ran (' + qaCount(ran, 'scenario', 'scenarios') + ' executed).');
  }
  function qaCount(n, one, many) { return n + ' ' + (n === 1 ? one : many); }
  function qaWith(rows, result) { return rows.filter(function (s) { return s.result === result; }); }
  function qaPanel(cls) { return el('section', 'qa-panel' + (cls ? ' ' + cls : '')); }
  function qaUngraded(d) { return d.verdict === 'BLOCKED' || d.state === 'cancelled'; }
  function qaSentence(d) {
    var rows = d.scenarios || [], failed = qaWith(rows, 'failed'), eyes = qaWith(rows, 'needs-human');
    var unsure = qaWith(rows, 'inconclusive'), line = el('p', 'qa-says');
    if (d.state === 'cancelled') {
      line.textContent = QA_CANCELLED[d.reason] || 'This QA run was cancelled.';
      return line;
    }
    if (d.verdict === 'BLOCKED') {
      line.textContent = d.reason || 'QA could not finish this run.';
      return line;
    }
    if (rows.length && qaWith(rows, 'verified').length === rows.length) {
      var all = 'All ' + qaCount(rows.length, 'scenario', 'scenarios') + ' verified.';
      var off = (d.not_live || []).length;
      line.textContent = off ? all + ' ' + qaCount(off, 'criterion was', 'criteria were') + ' not run live.' : all;
      return line;
    }
    var parts = [];
    if (failed.length) {
      var without = failed.every(function (s) { return s.base_result === 'verified'; });
      parts.push([el('span', 'bad', qaCount(failed.length, 'scenario', 'scenarios') + ' failed'),
        without ? (failed.length === 1 ? ', and it passes' : ', and they pass') + ' without this change.' : '.']);
    }
    if (eyes.length) parts.push([el('span', 'warn', eyes.length + (eyes.length === 1 ? ' needs' : ' need') + ' your eyes.')]);
    if (unsure.length) parts.push([unsure.length + ' inconclusive.']);
    parts.forEach(function (part, i) {
      if (i) add(line, document.createTextNode(' '));
      part.forEach(function (bit) { add(line, typeof bit === 'string' ? document.createTextNode(bit) : bit); });
    });
    return line;
  }
  function qaHeader(view, run) {
    var detail = view.detail, d = detail || {state: run.state, verdict: run.result, scenarios: run.scenarios};
    var rows = d.scenarios || [], head = qaPanel('qa-head');
    var verdict = d.verdict || (d.state === 'cancelled' ? 'CANCELLED' : 'QA');
    var state = verdict === 'FAIL' ? 'attention' : verdict === 'PASS' ? 'link-live' : 'link-boot';
    add(head, PX.strip('qa-' + view.id, {state: state, effect: 'static', seed: 7,
                                          height: QL_PHONE && QL_PHONE.matches ? 12 : 14}));
    var top = add(head, el('div', 'qa-top'));
    add(top, el('span', 'chip qa-verdict ' + (QA_VERDICTS[d.verdict] || 'muted'), verdict));
    var passed = detail ? qaWith(rows, 'verified').length : run.passed, total = detail ? rows.length : run.total;
    if (!qaUngraded(d) && known(passed) && known(total)) {
      add(top, el('span', 'qa-count', passed + ' of ' + total + ' verified'));
    }
    var route = detail && detail.route;
    var facts = [qaRouteSummary(route, run.runner), run.scope,
                 qaCount(detail ? (d.lanes || []).length : run.lanes, 'lane', 'lanes')];
    if (typeof run.elapsed_seconds === 'number') facts.push(dur(run.elapsed_seconds));
    add(top, el('span', 'qa-facts', facts.filter(Boolean).join(' · ')));
    add(head, qaSentence(d));
    if (!detail) return head;
    var refusal = qaRouteRefusal(route, run);
    if (refusal) add(head, refusal);
    var sign = qaSignOff(view);
    if (sign) add(head, sign);
    if (d.state === 'reported') add(head, qaRuling(view, d));
    return head;
  }
  function qaFirst(rows) { return qaWith(rows, 'failed')[0] || qaWith(rows, 'needs-human')[0] || rows[0] || null; }
  function qaTable(view, rows, notLive, mode, proof) {
    var summary = mode === 'summary', waiting = mode === 'waiting';
    var table = el('table', 'qa-table'), hr = add(add(table, el('thead')), el('tr')), body = add(table, el('tbody'));
    var columns = summary ? ['Id', 'Verdict'] : ['Id', 'Scenario', 'Verdict'];
    columns.forEach(function (name) { add(hr, el('th', null, name)).setAttribute('scope', 'col'); });
    rows.slice().sort(function (a, b) {
      return (QA_ORDER[a.result] || 5) - (QA_ORDER[b.result] || 5) || QA_IDS.compare(a.id, b.id);
    }).forEach(function (s) {
      var tr = add(body, el('tr', 'qa-row')), tone = SCENARIO_TONES[s.result] || 'muted';
      add(tr, el('th', 'qa-id', s.id)).setAttribute('scope', 'row');
      if (!summary) {
        var what = add(tr, el('td', null, s.pass_test || ''));
        if (s.criterion) add(what, el('span', 'qa-ac', s.criterion));
      }
      var unrun = mode === 'blocked' && !QA_WORDS[s.result];
      var word = unrun ? 'not run' : QA_WORDS[s.result] || 'waiting';
      add(tr, el('td', 'qa-word ' + (waiting ? 'muted' : tone), waiting ? 'waiting' : word));
      if (waiting || summary || unrun) return;
      tr.setAttribute('data-tone', tone);
      tr.setAttribute('tabindex', '0');
      tr.setAttribute('aria-selected', String(s.id === view.selected));
      if (s.id === view.selected) tr.classList.add('qa-sel');
      var pick = function () {
        var was = proof && tr.getBoundingClientRect().top;
        view.selected = s.id;
        view.update(view.ctx);
        if (proof) window.scrollBy(0, view.host.querySelector('tr.qa-sel').getBoundingClientRect().top - was);
      };
      tr.addEventListener('click', pick);
      tr.addEventListener('keydown', function (ev) { if (ev.key === 'Enter' || ev.key === ' ') { ev.preventDefault(); pick(); } });
      if (!proof || s.id !== view.selected) return;
      var cell = add(add(body, el('tr', 'qa-open')), el('td'));
      cell.setAttribute('colspan', '3');
      add(cell, proof);
    });
    notLive.slice().sort(function (a, b) { return QA_IDS.compare(a.criterion, b.criterion); }).forEach(function (n) {
      var tr = add(body, el('tr', 'qa-row qa-off'));
      add(tr, el('th', 'qa-id', n.criterion)).setAttribute('scope', 'row');
      add(tr, el('td', null, n.reason || ''));
      add(tr, el('td', 'qa-word muted', 'not run live'));
    });
    return table;
  }
  function qaLaneOut(row, url) {
    var out = add(row, link('qa-offer', url));
    out.setAttribute('target', '_blank');
    out.setAttribute('rel', 'noopener noreferrer');
    out.textContent = 'cloud session ↗';
  }
  function qaLanes(view, lanes, doctor) {
    var box = qaPanel('qa-lanes');
    add(box, el('h2', 'qa-h', 'Lanes'));
    var moves = view.detail && view.detail.route && Array.isArray(view.detail.route.moves) ? view.detail.route.moves : [];
    lanes.forEach(function (lane) {
      var row = add(box, el('div', 'qa-lane'));
      var label = [lane.lane_no, QA_KINDS[lane.kind] || lane.kind, lane.state];
      moves.forEach(function (m) {
        if (m.lane_no === lane.lane_no && (m.from || m.to)) {
          label.push(qaRunnerName(m.from) + ' → ' + qaRunnerName(m.to) + ' · ' + qaMoveReason(m.reason));
        }
      });
      add(row, el('span', null, label.join(' · ')));
      if (doctor) {
        add(row, el('span', 'qa-offer muted', lane.doctor || lane.reason || ''));
      } else if (view.detail.verdict === 'BLOCKED' && lane.state !== 'reported') {
        add(row, el('span', 'qa-offer muted', lane.reason || lane.doctor || ''));
      } else if (lane.has_stream && lane.feed !== 'checkpoints') {
        var hash = '#t=' + encodeURIComponent(view.ctx.found.address) + '&qa=' + view.id + '&lane=' + lane.lane_no;
        var offers = add(row, el('span', 'qa-offers'));
        add(offers, link('qa-offer', hash)).textContent = 'replay';
        if (qpHttps(lane.agent_url)) qaLaneOut(offers, lane.agent_url);
      } else if (lane.agent_url) {
        qaLaneOut(row, lane.agent_url);
      } else {
        add(row, el('span', 'qa-offer muted', [lane.state, lane.reason].filter(Boolean).join(' · ')));
      }
    });
    return box;
  }
  function qaBaseReported(lanes, id) {
    return lanes.some(function (lane) {
      return lane.kind === 'base-check' && lane.state === 'reported' && (!lane.scenarios || lane.scenarios.includes(id));
    });
  }
  function qaReported(view, run) {
    var d = view.detail, rows = d.scenarios || [], lanes = d.lanes || [];
    var cols = el('div', 'qa-cols'), left = add(cols, el('div', 'qa-left'));
    var blocked = d.verdict === 'BLOCKED';
    var completed = blocked ? rows.filter(function (s) { return QA_WORDS[s.result]; }) : rows;
    if (d.state === 'cancelled' || (blocked && !completed.length)) {
      add(left, qaLanes(view, lanes, true));
      return [qaHeader(view, run), cols];
    }
    var selected = completed.find(function (s) { return s.id === view.selected; }) || qaFirst(completed);
    view.selected = selected && selected.id;
    if (blocked && selected.base_result && !qaBaseReported(lanes, selected.id)) {
      selected = Object.assign({}, selected, {base_result: null});
    }
    var proof = qaProofPanel(view, d, selected);
    var phone = !!(QL_PHONE && QL_PHONE.matches);
    add(add(left, qaPanel()), qaTable(view, rows, d.not_live || [], blocked ? 'blocked' : 'reported', phone && proof));
    add(left, qaLanes(view, lanes, false));
    if (!phone) add(cols, proof);
    return [qaHeader(view, run), cols];
  }
  function qaWaiting(d) {
    var lanes = d.lanes || [], box = el('div', 'qa-body'), going = lanes.filter(function (l) {
      return l.state === 'launching' || l.state === 'running';
    }).length;
    add(box, el('p', null, 'No verdicts yet. ' + going + ' of ' + lanes.length + ' lanes are still running.'));
    add(box, qaTable(null, d.scenarios || [], [], 'waiting'));
    return box;
  }
  var QA_EVIDENCE_NOTES = {
    none: 'No evidence files were saved for this run.',
    pruned: 'Evidence files for this run were pruned.',
    pending: 'Evidence files are still pending for this run.',
    unknown: 'Evidence availability is not reported in this snapshot.'
  };
  function qaEvidenceState(run) {
    var ev = run && run.evidence;
    if (ev === 'present') return 'present';
    if (ev === 'pruned') return 'pruned';
    if (ev === 'pending' || (ev === 'none' && (run.state === 'queued' || run.state === 'running'))) return 'pending';
    if (ev === 'none') return 'none';
    return 'unknown';
  }
  function qaSummary(box, run, opts) {
    var page = qaHref(run.run), rows = run.scenarios || [], ev = qaEvidenceState(run);
    var showMode = !opts || opts.modeNotice !== false;
    var allowEvidence = GH.sessionState === 'static' || (GH.sessionState === 'ok' && !!GH.login);
    if (rows.length) add(box, qaTable(null, rows, [], 'summary'));
    if (ev === 'present' && page) {
      if (allowEvidence) {
        var grid = el('div', 'qa-shots');
        (run.media || []).forEach(function (m) {
          if (m.kind !== 'image' || grid.children.length >= 12) return;
          var url = qpUrl(page + '/lane-' + m.lane + '/' + m.path_parts.join(''));
          if (url) add(grid, qpShot(url, m.scenario));
        });
        if (grid.children.length) add(box, grid);
        add(box, link('qa-page', page)).textContent = 'Open the evidence page';
      } else {
        add(box, el('div', 'qa-notice muted',
          GH.sessionState === 'error'
            ? 'Evidence files are held until your dashboard session is verified.'
            : 'Sign in to view evidence files for this run.'));
      }
    } else {
      add(box, el('div', 'qa-notice muted', QA_EVIDENCE_NOTES[ev === 'present' ? 'unknown' : ev]));
    }
    if (showMode && !GH.qaDetail) {
      var note = add(box, el('div', 'qa-notice muted'));
      if (GH.sessionState === 'ok') {
        add(note, el('b', null, 'Limited mode.'));
        add(note, document.createTextNode(' Summary only. QA detail is disabled on this dashboard session.'));
      } else {
        add(note, el('b', null, 'Summary only.'));
        add(note, document.createTextNode(' This copy of the dashboard does not serve the full detail.'));
      }
    }
  }
  function qaRunBody(view, run) {
    if (!GH.sessionKnown || view.status === 'loading') {
      var bars = el('div', 'qa-bars');
      bars.setAttribute('aria-hidden', 'true');
      [0, 1, 2].forEach(function () { add(bars, el('span', 'qa-bar')); });
      return bars;
    }
    if (view.status === 'ok') return qaWaiting(view.detail);
    var box = el('div', 'qa-body qa-fallback'), refusal = qaRefusal(view);
    if (refusal) add(box, refusal);
    if (GH.sessionState === 'error') {
      var err = add(box, el('div', 'qa-notice qa-prompt qa-error'));
      add(err, el('span', null, 'Could not check your dashboard session right now.'));
      ghButton(err, 'Try again', ghRetrySession, 'qa-act');
      qaSummary(box, run, {modeNotice: false});
    } else if (view.status === 'gone') {
      var gone = add(box, el('div', 'qa-notice qa-prompt'));
      add(gone, el('span', null, "This run's detail was not found."));
      ghButton(gone, 'Try again', function () { view.load(); }, 'qa-act');
      qaSummary(box, run, {modeNotice: false});
    } else if (view.status === 'error') {
      var error = add(box, el('div', 'qa-notice qa-prompt qa-error'));
      add(error, el('span', null, "Could not load this run's detail."));
      ghButton(error, 'Try again', function () { view.load(); }, 'qa-act');
    } else if (GH.sessionState === 'ok' && GH.qaDetail && !GH.login) {
      var signin = add(box, el('div', 'qa-notice qa-prompt'));
      add(signin, el('span', null, "Sign in to read this run's detail."));
      if (GH.flow) ghAuth(add(signin, el('div', 'rv-auth')));
      else {
        if (GH.note) add(signin, el('span', 'warn', GH.note));
        ghButton(signin, 'Sign in with GitHub', ghSignIn, 'qa-act');
      }
    } else {
      qaSummary(box, run);
    }
    return box;
  }
  function qaRunLane(view, run) {
    var d = view.detail, found = view.ctx.found, lanes = qaLatestLanes(d);
    var lane = qaLaneByNo(d, view.laneNo) || lanes.find(function (l) { return l.kind === 'head' && qaLaneLive(l); }) || lanes[0];
    view.laneNo = lane.lane_no;
    view.laneHost = view.laneHost || el('div', 'qa-run-lane');
    qaLaneSync(view.lane, view.laneHost, d, lane, {
      run: '#t=' + encodeURIComponent(found.address) + '&qa=' + view.id, canReplay: GH.replay, inRun: true,
      budget: function () { return found.kind === 'running' && found.row.action === 'qa' ? found.row.timeout_seconds : null; }
    });
    var top = [qaCrumbs(found.address, view.id, d.round, [], null), qaRunLine(found.row, run, RECORDS.epoch),
      qaLaneTabs(d, {id: view.id, lane: lane.lane_no}, found.address, function (no) {
        view.laneNo = no;
        view.update(view.ctx);
      })];
    if (view.laneHost.parentNode !== view.host) view.host.replaceChildren(view.laneHost);
    while (view.host.children[0] !== view.laneHost) view.host.removeChild(view.host.children[0]);
    top.forEach(function (node) { view.host.insertBefore(node, view.laneHost); });
  }
  var QA_RUN = {
    mount: function (host, sel) {
      this.host = host;
      this.id = sel.id;
      this.status = null;
      this.detail = null;
      this.selected = null;
      this.proofText = {};
      this.token = {};
      this.lane = {};
      this.laneNo = null;
      this.laneHost = null;
      this.repaint = function () { if (this.host && this.ctx) this.update(this.ctx); }.bind(this);
      if (QL_PHONE) QL_PHONE.addEventListener('change', this.repaint);
      qaActsMount(this);
    },
    update: function (ctx) {
      this.ctx = ctx;
      var run = tkRun(ctx.found, this.id), view = this;
      if (!run) return this.host.replaceChildren();
      if (!GH.sessionKnown) {
        this.wake = this.wake || function () { if (view.host) view.update(view.ctx); };
        if (GH.waiting.indexOf(this.wake) < 0) GH.waiting.push(this.wake);
      }
      if (!(GH.qaDetail && GH.login)) this.signedOut();
      else if (this.status === null || this.status === 'summary') return this.load();
      if (this.status === 'ok' && QA_DONE.indexOf(this.detail.state) < 0 && qaLatestLanes(this.detail).length) {
        qaRunLane(this, run);
        return PX.bind();
      }
      qaLaneReset(this.lane);
      var parts = this.status === 'ok' && QA_DONE.indexOf(this.detail.state) >= 0 ? qaReported(this, run) :
        [this.status === 'ok' ? qaRunLine(ctx.found.row, run, RECORDS.epoch) : qaHeader(this, run), qaRunBody(this, run)];
      if (this.detail) parts.unshift(qaCrumbs(ctx.found.address, this.id, this.detail.round, [], null));
      this.host.replaceChildren.apply(this.host, parts);
      PX.bind();
    },
    signedOut: function () {
      if (this.status !== 'summary') {
        this.token = {};
        this.proofText = {};
        qaDropped(this);
      }
      this.status = 'summary';
      this.detail = null;
    },
    load: function () {
      var view = this, runId = this.id, token = (this.token = {});
      this.refusal = null;
      if (!this.detail) this.status = 'loading';
      function active() { return view.detail && QA_DONE.indexOf(view.detail.state) < 0; }
      function reread() {
        setTimeout(function () {
          if (view.token === token && view.id === runId && view.host) view.load();
        }, QA_REREAD_MS);
      }
      ghGet('/api/qa/runs/' + runId).then(function (res) {
        if (view.token !== token || view.id !== runId || !view.host) return;
        if ((res.status === 0 || res.status >= 500) && active()) return reread();
        view.status = res.status === 200 ? 'ok' : res.status === 404 ? 'gone' : 'error';
        view.detail = res.status === 200 ? res.data : null;
        if (active()) reread();
        if (latest) render(latest);
        else view.update(view.ctx);
      });
      this.update(this.ctx);
    },
    unmount: function () {
      if (QL_PHONE) QL_PHONE.removeEventListener('change', this.repaint);
      var i = GH.waiting.indexOf(this.wake);
      if (i >= 0) GH.waiting.splice(i, 1);
      this.token = null;
      this.id = null;
      this.status = null;
      this.detail = null;
      this.refusal = null;
      this.proofText = {};
      qaLaneReset(this.lane);
      qaDropped(this);
      this.host.replaceChildren();
      this.host = null;
    }
  };
  tkRegister('qa', QA_RUN);
