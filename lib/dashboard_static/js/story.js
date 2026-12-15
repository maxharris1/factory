  var STORY = __STORY__;
  var ASKS = {};
  var STORY_CLICK = null;
  function storyAddress() {
    return new URLSearchParams(String(location.search || '')).get('ticket') || hashAddress();
  }
  function anyOf(names) {
    var seen = names.filter(function (n, i) { return names.indexOf(n) === i; });
    return seen.length > 1 ? seen.slice(0, -1).join(', ') + ' or ' + seen[seen.length - 1] : seen[0];
  }
  function storyWhere(kind, r, m) {
    var where = m.state ? ' in ' + m.state : '';
    if (kind === 'running') {
      var rnd = roundOf(r);
      return r.recipient + ' runs the ' + r.action + ' job' + where + (rnd ? ', round ' + rnd[0] + ' of ' + rnd[1] : '') +
        (r.device ? ', on ' + r.device : '') + '.';
    }
    if (kind === 'queued') return 'The ' + r.action + ' job waits for ' + r.recipient + where + '.';
    if (kind === 'shipped') return 'It shipped, ' + howOf(m)[0] + (known(m.end.at) ? ' ' + etDay(m.end.at) : '') + '.';
    if (kind === 'stopped') return 'It stopped as ' + m.end.state + (m.end.stopped_in ? ' in ' + m.end.stopped_in : '') + '.';
    return 'No job runs. ' + (m.state ? 'It waits in ' + m.state + '.' : 'Its state is not recorded.');
  }
  function storyHow(m) {
    var v = m.visits, n = v.length;
    if (!n) return 'No transitions are recorded.';
    if (n === 1) return 'It arrived in ' + v[0].state + '.';
    var last = v[n - 1], why = last.reason && !last.off_chart ? ' (' + last.reason + ')' : '';
    return 'It went from ' + v[n - 2].state + ' to ' + last.state + why + ', ' + hopsText(m.hops) + ' in all.';
  }
  function storyNext(m) {
    if (m.ended === 'shipped') return 'Nothing. It shipped.';
    if (m.ended === 'stopped') {
      var ways = m.ways_out.map(function (w) { return w.to; });
      return ways.length ? 'A person can move it to ' + anyOf(ways) + '.' : 'Nothing. No way out is on the chart.';
    }
    if (m.next.length) return 'It can go to ' + anyOf(m.next.map(function (n) { return n.to; })) + '.';
    return m.state ? 'Nothing. ' + m.state + ' is the end.' : 'Nothing. Its state is not recorded.';
  }
  function storySay(who, kind, r, m) {
    var say = add(who, el('div', 'st-say'));
    [['Where it is.', storyWhere(kind, r, m)], ['How it got here.', storyHow(m)],
     ['What comes next.', storyNext(m)]].forEach(function (line) {
      var p = add(say, el('p'));
      add(p, el('b', null, line[0]));
      p.appendChild(document.createTextNode(' ' + line[1]));
    });
  }
  function storyCiCard(d, r) {
    var key = ticketAddress(r).toLowerCase(), cards = d.ci_lane.cards, pr = String(r.pr || '');
    return cards[Object.keys(cards).filter(function (k) {
      return k.toLowerCase() === key && String(cards[k].pr || '') === pr;
    })[0]];
  }
  function storyChecks(d, r) {
    var pr = String(r.pr || '');
    function ours(x) { return String(x.pr || '') === pr; }
    var c = storyCiCard(d, r);
    var sec = jdPanel('st-checks', 'checks', r.pr ? 'Checks on PR #' + r.pr : 'Checks', c ? c.status : 'no CI');
    var repo = ciRepo(r);
    if (r.pr && repo) ciLink(sec.children[0], 'ci-a', repo, 'pull/' + r.pr + '/checks', 'checks ↗');
    if (!c) { add(sec, el('p', 'empty', 'no CI queued, running or failed in the last day')); return sec; }
    var bar = add(sec, el('div', 'cibar'));
    bar.setAttribute('aria-hidden', 'true');
    CI.segments.forEach(function (n) { if (c.progress[n]) add(bar, el('i', n)).setAttribute('style', 'flex:' + c.progress[n]); });
    var sum = add(sec, el('div', 'st-cisum'));
    add(sum, el('span', 'cibt', c.progress_text));
    if (known(c.age_seconds)) ticking(add(sum, el('span', 't')), c.age_seconds, CI.since[c.status], ' ago');
    ciPopRuns(d, ticketAddress(r))[0].filter(ours).forEach(function (run) { add(sec, ciPopRun(run)); });
    return sec;
  }
  function storyComment(r, scope) {
    var refs = GH.on && ghRefs(r);
    if (!refs) return null;
    var key = (scope || 'story') + ':' + threadKey(r);
    var p = GH.panels[key] || (GH.panels[key] = storyCommentBuild());
    p.refs = refs;
    p.say.textContent = refs.pr ? 'Comment on PR #' + refs.pr + '…' : 'Comment on issue #' + refs.issue + '…';
    ghAuth(p.auth);
    p.form.hidden = !GH.login;
    return p.root;
  }
  function storyCommentBuild() {
    var p = {root: el('details', 'jd-gh st-comment')};
    p.say = add(p.root, el('summary'));
    p.auth = add(p.root, el('div', 'gh-row'));
    p.form = add(p.root, el('div', 'gh-form'));
    p.text = add(p.form, el('textarea'));
    p.text.setAttribute('aria-label', 'Comment');
    var row = add(p.form, el('div', 'gh-row'));
    p.post = ghButton(row, 'Post', function () {
      var body = p.text.value, refs = p.refs, n = refs.pr || refs.issue;
      if (!body.trim()) return;
      p.post.disabled = true;
      ghPost('/api/comment', {repo: refs.repo, kind: refs.pr ? 'pull' : 'issue', number: Number(n), body: body}, true)
        .then(function (res) {
          p.post.disabled = false;
          if (res.ok && p.text.value === body) p.text.value = '';
          ghResult(p.out, res, 'posted');
        });
    }, 'st-post');
    p.out = add(row, el('span', 'gh-out'));
    return p;
  }
  var stopRequest = null;
  var HOLDS = {};
  var HOLD_LINEAR = /^[A-Z][A-Z0-9]{0,9}-[1-9][0-9]{0,9}$/;
  var HOLD_DONE = {merged: 1, done: 1, abandoned: 1, refused: 1};
  var HOLD_HIDE = {closed: 1, 'not-pull-request': 1, 'linear-ticket': 1, 'not-github': 1, 'no-hold-rule': 1,
                   'not-in-snapshot': 1};
  var HOLD_SETTLE_MS = 60000;
  function storyHoldSession() { return (GH.login || '') + '|' + (GH.csrf || ''); }
  function storyChild(parent, cls) {
    var kids = parent.children;
    for (var i = 0; i < kids.length; i++) if (kids[i].classList.contains(cls)) return kids[i];
    return null;
  }
  function storyAside(art) {
    var body = storyChild(storyChild(art, 'jd-hero'), 'body');
    var tiles = storyChild(body, 'jd-tiles');
    body.removeChild(tiles);
    var aside = add(body, el('div', 'st-aside'));
    add(aside, tiles);
    return aside;
  }
  function storyHoldTarget(found, d) {
    var ticket = found && found.ticket;
    if (!ticket || ticket.tracker !== 'github' || HOLD_LINEAR.test(String(ticket.ticket_id || ''))) return null;
    if (HOLD_DONE[ticket.state] || ticket.shipped_how === 'merged') return null;
    var refs = ghRefs(ticket);
    if (!refs || !refs.pr) return null;
    var repo = refs.repo.toLowerCase();
    var project = (d.projects || []).filter(function (p) {
      return String(p.repo || '').toLowerCase() === repo && p.tracker !== 'linear' && p.hold && p.hold.label;
    })[0];
    if (!project) return null;
    return {ref: refs.repo + '#' + refs.pr, basis: project.hold.label + '|' + (project.hold.label_hash || '')};
  }
  function storyHoldMessage(res) {
    var words = STORY.hold.refusal, data = res.data || {};
    if (res.error === 'github' && typeof data.github_status === 'number') {
      var line = words['github-status'].replace('{n}', String(data.github_status));
      var hint = typeof data.hint === 'string' ? data.hint : '';
      return hint ? line.replace('{hint}', hint) : line.replace(' ({hint})', '');
    }
    return words[res.error] || words.fallback;
  }
  function storyHoldEnded(res) {
    var data = res.data || {};
    return res.status === 401 || res.error === 'csrf' || data.github_status === 401;
  }
  function storyHoldHides(res) {
    if (res.ok || !HOLD_HIDE[res.error]) return false;
    return res.error === 'not-in-snapshot' || res.status === 409;
  }
  function storyHoldLocked(res) {
    return res.error === 'not-approver' || res.error === 'not-hold-approver' || res.error === 'not-found';
  }
  function storyHoldOk(op, res) {
    var data = res.data || {}, line = STORY.hold.ok[op] && STORY.hold.ok[op][data.result];
    return res.ok && line ? line : '';
  }
  function storyHoldFresh(entry, reqId, session) {
    return HOLDS[entry.key] === entry && entry.reqId === reqId && entry.session === session;
  }
  function storyHoldSignOut(entry, res) {
    entry.message = res.error === 'csrf' ? STORY.hold.refusal.csrf : storyHoldMessage(res);
    entry.tone = 'bad';
    entry.phase = 'ready';
    ghSet(false, {});
  }
  function storyHoldStale(entry, target, d) {
    if (entry.phase === 'loading' || entry.phase === 'posting') return false;
    if (entry.basis !== target.basis) return true;
    return entry.generated !== d.generated_at_epoch && Date.now() >= entry.settleUntil;
  }
  function storyHoldClose(entry, message) {
    entry.phase = 'closed';
    entry.hidden = true;
    entry.settleUntil = Date.now() + HOLD_SETTLE_MS;
    entry.message = message;
    entry.tone = message ? 'bad' : '';
    if (latest) render(latest);
  }
  function storyHoldCheck(entry, target, d) {
    var reqId = ++entry.reqId, session = entry.session;
    entry.phase = 'loading';
    entry.basis = target.basis;
    entry.generated = d.generated_at_epoch;
    ghPost('/api/label/state', {ref: target.ref}, true).then(function (res) {
      if (!storyHoldFresh(entry, reqId, session)) return;
      if (storyHoldEnded(res)) { storyHoldSignOut(entry, res); return; }
      if (storyHoldHides(res)) { storyHoldClose(entry, ''); return; }
      if (entry.hidden && !res.ok) { storyHoldClose(entry, entry.message); return; }
      entry.hidden = false;
      entry.phase = 'ready';
      entry.locked = storyHoldLocked(res);
      var on = res.ok ? res.data.on === true : null;
      if (!res.ok) {
        entry.message = storyHoldMessage(res);
        entry.tone = 'bad';
        entry.refused = false;
      } else if (!entry.refused && (entry.tone === 'bad' || entry.on !== on)) {
        entry.message = '';
        entry.tone = '';
      }
      entry.on = on;
      if (latest) render(latest);
    });
  }
  function storyHoldSend(entry, target) {
    if (entry.phase !== 'ready' || entry.locked || entry.on === null) return;
    var op = entry.on ? 'release' : 'hold', reqId = ++entry.reqId, session = entry.session;
    entry.phase = 'posting';
    entry.message = '';
    entry.tone = '';
    entry.refused = false;
    if (latest) render(latest);
    ghPost('/api/label', {op: op, ref: target.ref}, true).then(function (res) {
      if (!storyHoldFresh(entry, reqId, session)) return;
      if (storyHoldEnded(res)) { storyHoldSignOut(entry, res); return; }
      if (storyHoldHides(res)) { storyHoldClose(entry, storyHoldMessage(res)); return; }
      var okLine = storyHoldOk(op, res);
      entry.phase = 'ready';
      if (okLine) {
        entry.on = op === 'hold';
        entry.settleUntil = Date.now() + HOLD_SETTLE_MS;
        entry.message = okLine;
        entry.tone = 'ok';
      } else {
        entry.message = storyHoldMessage(res);
        entry.tone = 'bad';
        entry.refused = true;
      }
      if (latest) render(latest);
    });
  }
  function storyHoldButton(box, text, disabled, onClick) {
    var btn = add(box, el('button', 'st-hold', text));
    btn.setAttribute('type', 'button');
    if (disabled) {
      btn.disabled = true;
      btn.setAttribute('disabled', 'disabled');
      return btn;
    }
    btn.addEventListener('click', onClick);
    return btn;
  }
  function storyHoldStatus(box, text, tone) {
    if (!text) return;
    var out = add(box, el('span', tone ? 'st-hold-out ' + tone : 'st-hold-out', text));
    out.setAttribute('role', 'status');
  }
  function storyHoldSignedOut(entry) {
    var box = el('div', 'st-actions');
    storyHoldButton(box, STORY.hold.hold, true);
    add(box, el('span', 'st-hold-note', STORY.hold.signIn));
    if (entry && entry.message) storyHoldStatus(box, entry.message, 'bad');
    return box;
  }
  function storyHoldBox(entry, target) {
    var words = STORY.hold, box = el('div', 'st-actions');
    var disabled = entry.phase !== 'ready' || entry.locked || entry.on === null;
    storyHoldButton(box, entry.on ? words.release : words.hold, disabled, function () { storyHoldSend(entry, target); });
    if (entry.phase === 'loading' && entry.on === null && !entry.message) storyHoldStatus(box, words.checking, '');
    else if (entry.phase === 'posting') storyHoldStatus(box, words.saving, '');
    else storyHoldStatus(box, entry.message, entry.tone);
    return box;
  }
  function storyHold(found, d) {
    var target = storyHoldTarget(found, d);
    if (!target) return null;
    var key = target.ref.toLowerCase(), entry = HOLDS[key];
    if (!GH.login) return entry && entry.hidden ? null : storyHoldSignedOut(entry);
    var session = storyHoldSession();
    if (!entry || entry.session !== session) {
      entry = HOLDS[key] = {key: key, session: session, phase: 'ready', on: null, message: '', tone: '',
                            locked: false, hidden: false, refused: false, reqId: 0, basis: null, generated: null, settleUntil: 0};
    }
    if (storyHoldStale(entry, target, d)) storyHoldCheck(entry, target, d);
    if (!entry.hidden) return storyHoldBox(entry, target);
    if (!entry.message) return null;
    var gone = el('div', 'st-hold-gone');
    storyHoldStatus(gone, entry.message, entry.tone);
    return gone;
  }
  function storyStop(who, found, d) {
    if (!GH.login) { stopRequest = null; return; }
    var row = found.row;
    var live = found.kind === 'running' || found.kind === 'queued';
    var job = live && row.stoppable === true ? fullJobId(row.job_parts) : null;
    var ticket = found.ticket, parked = ticket && ticket.wait && ticket.wait.detail === STORY.stoppedReason;
    var req = stopRequest;
    if (req) {
      var sameJob = job ? req.job === job : (!live || parked) && req.phase !== 'confirm';
      if (!sameJob || req.address !== found.address) req = stopRequest = null;
    }
    if (!job && !parked && !req) return;

    var box = add(who, el('div', 'jd-gh st-stop'));
    if (req && req.id && req.phase === 'queued') {
      var audit = ((d.settings || {}).results || []).find(function (r) {
        return r.target === 'job' && r.id === req.id;
      });
      if (audit && audit.result === 'applied') {
        req.phase = 'applied';
        req.previous = audit.previous;
      } else if (audit) {
        req.phase = 'error';
        req.error = audit.error || audit.result;
      }
    }
    if (job && (!req || req.phase === 'error' && req.error !== 'too-late')) {
      ghButton(box, 'Stop this job', function () {
        stopRequest = {address: found.address, job: job, phase: 'confirm'};
        render(latest);
      });
    }
    if (req && req.phase === 'confirm') {
      span(box, null, 'Stop this job?');
      ghButton(box, 'Confirm', function () {
        if (req !== stopRequest || req.phase !== 'confirm') return;
        req.phase = 'sending';
        render(latest);
        ghPost('/api/settings', {target: 'job', op: 'stop', job_id: req.job}, true).then(function (res) {
          req.phase = res.status === 202 ? 'queued' : 'error';
          req.id = res.data.id;
          req.error = res.error;
          render(latest);
        });
      });
      ghButton(box, 'Cancel', function () { stopRequest = null; render(latest); });
      return;
    }
    var state = req && req.phase;
    if (state === 'error') state = req.error === 'too-late' ? 'too late' : 'error: ' + req.error;
    else if (parked && !job) {
      if (state === 'applied') stopRequest = null;
      state = ticket.job_stopping ? 'stopping' : 'stopped';
    } else if (state === 'applied') state = req.previous === 'queued' ? 'stopped' : 'stopping';
    if (state) {
      var out = span(box, null, state);
      out.setAttribute('role', 'status');
      out.setAttribute('aria-label', 'Job stop');
    }
  }
  function storyArticle(found, d) {
    var spec = DETAIL.kinds[found.kind], r = found.row, line = spec.line || 'state';
    var c = detailContext(found.address, r, d, spec.started);
    c.still = spec.still;
    c.m.now = c.generated;
    var art = el('article', 'jobpage ticketpage st-page');
    art.setAttribute('data-ticket', found.address);
    c.jp = journeyPanel(r, c.m, c.hitButtons, c.scales, c.s.scale);
    var sel = tkSelection(found, c.m);
    var panels = [c.jp.sec, storyChecks(d, r), nextPanel(c.m, 'What can happen next', !c.m.next.length), storyContext(found)];
    add(art, ticketBand(found, c.m, d, sel, panels));
    var nav = add(art, el('nav', 'jd-crumb'));
    nav.setAttribute('aria-label', 'Breadcrumb');
    add(nav, link(null, 'tickets.html')).textContent = 'Tickets';
    span(nav, null, '/').setAttribute('aria-hidden', 'true');
    span(nav, 'here', tileLabel(r));
    var clock = LINES[line].crumb(c.m);
    if (clock !== null) span(nav, 'job', clock);
    addGh(nav, r);
    var who = null, tags = heroTags(found, spec);
    add(art, hero(c, heroStrip('story-hero', c, spec), tileLabel(r), function (title) { who = title.parentNode; tags(title); },
                  STORY.tiles[found.kind], line));
    var aside = storyAside(art);
    storySay(who, found.kind, r, c.m);
    storyStop(who, found, d);
    var comment = storyComment(r);
    if (comment) add(who, comment);
    var hold = storyHold(found, d);
    if (hold) add(aside, hold);
    var cols = add(art, el('div', 'st-cols'));
    add(add(cols, el('div', 'st-main')), storyPanel(found, c.m));
    return {art: art, m: c.m, sel: sel, click: wireJourney(c)};
  }
  function storyOrder(visits) {
    var last = -Infinity;
    return visits.map(function (v) {
      if (known(v.started_at)) last = v.started_at;
      return {v: v, at: last};
    }).sort(function (a, b) { return (a.at - b.at) || (a.v.index - b.v.index); })
      .map(function (o) { return o.v; });
  }
  function reviewJob(v) {
    var jobs = (v.jobs || []).filter(function (j) { return j.action === 'review'; });
    var read = jobs.filter(function (j) { return known(j.verdict); });
    return (read.length ? read : jobs).slice(-1)[0] || null;
  }
  function storyExposure(key) {
    var f = DETAIL.exposure.filter(function (x) { return x[0] === key; })[0];
    return function (r) { return r.exposure && known(r.exposure[key]) ? exposureText(r.exposure, f) : null; };
  }
  var STORY_FACTS = [
    ['job', function (r) { return r.job; }],
    ['model', storyExposure('model')],
    ['effort', storyExposure('effort')],
    ['host', storyExposure('host')],
    ['tokens', function (r, started) {
      if (!started) return 'not started';
      var t = r.telemetry;
      if (!t || t.tokens_known === false || typeof t.tokens_in !== 'number' || typeof t.tokens_out !== 'number') return null;
      return compact(t.tokens_in) + ' in · ' + compact(t.tokens_out) + ' out';
    }],
    ['factory revision', storyExposure('factory_revision')]
  ];
  function storyFacts(li, r, started) {
    var dl = add(li, el('dl', 'st-facts'));
    STORY_FACTS.forEach(function (f) {
      var v = f[1](r, started);
      add(dl, el('dt', null, f[0]));
      add(dl, el('dd', null, known(v) && v !== '' ? v : 'unknown'));
    });
  }
  function storyHead(parent, v, i, m, now) {
    var head = span(parent, 'st-head');
    span(head, 'st-num', pad(i + 1));
    span(head, 'st-state', v.state + (now ? ' · now' : ''));
    span(head, 'st-who', v.who).setAttribute('style', '--m:' + whoTint(v.who));
    var d = span(head, 'st-dur');
    if (now) nowDur(m, d);
    else if (v.current && m.ended === 'shipped') d.textContent = shippedDur(v);
    else d.textContent = dur(v.duration_seconds);
    var job = reviewJob(v), round = job && job.exposure ? job.exposure.round : 'unknown';
    var note = reasonOf(v) + (known(round) && round !== 'unknown' ? ', round ' + round : '');
    if (note) span(parent, 'st-note', note);
  }
  function storyHref(refs, id, res) {
    var url = res && res.ok ? String(res.data.url || '') : '';
    if (/^https:\/\/github\.com\//.test(url)) return url;
    if (!refs) return null;
    var base = 'https://github.com/' + refs.repo;
    if (id) return base + '/issues/' + (refs.pr || refs.issue) + '#issuecomment-' + id;
    return refs.pr ? base + '/pull/' + refs.pr : base + '/issues/' + refs.issue;
  }
  function storyUnread(res) {
    var words = STORY.unread;
    if (res.error === 'github' && typeof res.data.github_status === 'number') {
      return words['github-status'].replace('{n}', String(res.data.github_status));
    }
    return words[res.error] || res.error;
  }
  function verdictText(box, res) {
    var p = res.data.parsed || {};
    if (p.kind === 'verdict') add(box, el('p', 'st-word', 'Verdict: ' + p.verdict));
    add(box, el('pre', 'st-text', String(res.data.text || '')));
    if (p.kind !== 'verdict') { add(box, el('p', 'st-unread', 'No verdict was posted in this comment.')); return; }
    var findings = p.findings || [];
    if (!findings.length) { add(box, el('p', 'st-none', 'No blocking findings.')); return; }
    var ol = add(box, el('ol', 'st-findings'));
    findings.forEach(function (f) {
      var li = add(ol, el('li'));
      add(li, el('b', null, f.id));
      li.appendChild(document.createTextNode(' ' + f.text));
    });
  }
  function fillVerdict(body, ask) {
    body.replaceChildren();
    var res = ask.key ? ASKS[ask.key] : {ok: false, error: 'no-id', data: {}};
    if (!res) return;
    if (res.state === 'loading') add(body, el('p', 'st-wait', 'Reading the verdict…'));
    else if (res.ok) verdictText(body, res);
    else add(body, el('p', 'st-unread', 'The verdict could not be read: ' + storyUnread(res) + '.'));
    var href = storyHref(ask.refs, ask.id, res);
    if (!href || res.state === 'loading') return;
    var a = add(add(body, el('p', 'st-link')), link(null, href));
    a.setAttribute('rel', 'noopener noreferrer');
    a.setAttribute('target', '_blank');
    a.textContent = ask.id ? 'The comment on GitHub' : 'The ' + (ask.refs.pr ? 'PR' : 'issue') + ' on GitHub';
  }
  function storyRead(ask) {
    if (!ask.key || ASKS[ask.key]) return;
    ASKS[ask.key] = {state: 'loading'};
    ghGet('/api/ask?repo=' + encodeURIComponent(ask.repo) + '&id=' + ask.id).then(function (res) {
      ASKS[ask.key] = res;
      if (latest) render(latest);
    });
  }
  function storyVerdict(li, found, v, i, m, now) {
    var job = reviewJob(v), id = job && /^[0-9]+$/.test(String(job.verdict)) ? String(job.verdict) : null;
    var repo = String(found.row.repo || '');
    var ask = {repo: repo, id: id, refs: ghRefs(found.row), key: id ? repo.toLowerCase() + '#' + id : null};
    var box = add(li, el('details', 'st-verdict'));
    keepOpen(box, 'st-verdict:' + found.address + ':' + v.index);
    storyHead(add(box, el('summary')), v, i, m, now);
    var body = add(box, el('div', 'st-body'));
    if (box.open) storyRead(ask);
    fillVerdict(body, ask);
    box.addEventListener('toggle', function () {
      if (!box.open) return;
      storyRead(ask);
      fillVerdict(body, ask);
    });
  }
  function storyInFlight(found, m, visits) {
    var rec = RECORDS.tickets && RECORDS.tickets[found.row.record || found.address];
    if (m.ended || rec && DETAIL.recordFlags.some(function (f) { return rec[f]; })) return false;
    return !visits[visits.length - 1].stop;
  }
  function storyPanel(found, m) {
    var n = m.visits.length;
    var sec = jdPanel('st-story', 'story', 'Story', n + (n === 1 ? ' visit' : ' visits') + ' · oldest first');
    if (!n) { add(sec, el('p', 'empty', 'no visits recorded')); return sec; }
    var ol = add(sec, el('ol', 'st-rows'));
    var live = found.kind === 'running' || found.kind === 'queued';
    var visits = storyOrder(m.visits), flight = storyInFlight(found, m, visits);
    visits.forEach(function (v, i) {
      var now = flight && i === n - 1, review = v.state === 'review' || !!reviewJob(v);
      var li = add(ol, el('li', ['st-row', now ? 'now' : '', review ? 'review' : ''].filter(Boolean).join(' ')));
      li.setAttribute('data-visit', String(v.index));
      if (review) storyVerdict(li, found, v, i, m, now);
      else storyHead(li, v, i, m, now);
      if (now && live) storyFacts(li, found.row, DETAIL.kinds[found.kind].started);
    });
    return sec;
  }
  function plural(n, one) { return n + ' ' + one + (n === 1 ? '' : 's'); }
  function ctxLocator(ref) {
    if (!ref || typeof ref !== 'object') return String(ref);
    if (ref.kind === 'claim') return 'claim ' + ref.id_hash + (known(ref.version) ? ' v' + ref.version : '');
    var path = String(ref.path || '');
    return ref.repo + (path && path.charAt(0) !== '/' ? '/' : '') + path;
  }
  function ctxSource(f) {
    var p = f.provenance;
    if (!p) return 'unavailable for ' + ctxLocator(f.ref);
    if (p.kind === 'guidance') return p.repo + '@' + (p.sha || []).join('').slice(0, 12) + ':' + p.path + '#L' + p.line;
    var s = p.source || {};
    return s.kind + ' ' + ctxLocator(s.ref) + (s.recorded_at ? ', recorded ' + s.recorded_at : '') +
      ' · ' + p.authority + ' ' + p.scope + ' claim ' + p.claim_key;
  }
  function ctxFact(ul, f) {
    var li = add(ul, el('li'));
    add(li, el('p', 'st-ctx-snip', f.snippet));
    var dl = add(li, el('dl', 'st-facts'));
    var status = f.status + (f.superseded_by ? ', superseded by ' + ctxLocator(f.superseded_by) : '');
    [['source', ctxSource(f)], ['reason', STORY.context.reasons[f.reason] || f.reason], ['status', status]]
      .forEach(function (row) {
        add(dl, el('dt', null, row[0]));
        add(dl, el('dd', null, row[1]));
      });
  }
  function ctxJobBody(body, job) {
    var words = STORY.context;
    if (job.state === 'unavailable') { add(body, el('p', 'st-unread', words.jobUnavailable[job.reason] || job.reason)); return; }
    if (job.state !== 'available') { add(body, el('p', 'st-none', words.none)); return; }
    if (job.fallback) add(body, el('p', null, 'Retrieval fell back to trusted sources: ' + job.fallback + '.'));
    var ul = add(body, el('ul', 'st-ctx-facts'));
    job.facts.forEach(function (f) { ctxFact(ul, f); });
    var left = [];
    if (job.more) left.push(job.more + ' more not shown');
    if (job.omitted) left.push(job.omitted + ' omitted for budget');
    if (job.withheld) left.push(job.withheld + ' withheld');
    if (job.foreign) left.push(job.foreign + ' from another project left out');
    if (left.length) add(body, el('p', 'st-ctx-left', left.join(' · ') + '.'));
  }
  function ctxJobNote(job) {
    if (job.state === 'unavailable') return 'unavailable';
    if (job.state !== 'available') return 'none supplied';
    return plural(job.facts.length + (job.more || 0), 'fact');
  }
  function ctxOf(found) {
    var tickets = RECORDS.tickets, rec = tickets && tickets[found.row.record || found.address];
    var k = rec && rec.knowledge;
    return {loaded: !!tickets, more: k && k.more, jobs: k && Array.isArray(k.jobs) ? k.jobs : null};
  }
  function ctxCount(c) {
    if (!c.loaded) return 'loading';
    if (!c.jobs) return 'unavailable';
    return plural(c.jobs.length, 'job') + (c.more ? ' · ' + c.more + ' older not shown' : '');
  }
  function storyContext(found) {
    var words = STORY.context, c = ctxOf(found);
    var sec = jdPanel('st-context', 'context', words.title, ctxCount(c));
    if (!c.loaded) { add(sec, el('p', 'empty', words.loading)); return sec; }
    if (!c.jobs) { add(sec, el('p', 'empty', words.unavailable)); return sec; }
    if (!c.jobs.length) { add(sec, el('p', 'empty', words.noJobs)); return sec; }
    var ol = add(sec, el('ol', 'st-rows'));
    c.jobs.forEach(function (job) {
      var box = add(add(ol, el('li', 'st-row')), el('details', 'st-ctx'));
      keepOpen(box, 'st-ctx:' + found.address + ':' + job.job);
      var head = span(add(box, el('summary')), 'st-head');
      span(head, 'st-state', job.action + ' job ' + job.job);
      span(head, 'st-dur', ctxJobNote(job));
      ctxJobBody(add(box, el('div', 'st-body')), job);
    });
    return sec;
  }
  function renderStory(d) {
    var view = byId('storyview');
    if (!view) return;
    if (!GH.started) { GH.started = true; ghStart(); }
    var address = storyAddress();
    loadRecords(d, address);
    tickers.push({run: function () { loadRecords(latest, storyAddress()); }});
    var found = address === null ? null : resolveTicket(d, address, RECORDS.tickets);
    if (found) storyPlace(view, found, d);
    else {
      tkViewSync(null);
      view.replaceChildren(noTicket(d, address, RECORDS.tickets, 'tickets.html', 'Tickets page'));
    }
  }
  // A browser blurs a detached node and resets its scroll, so the article is patched around #tk-view.
  function storyPlace(view, found, d) {
    var built = storyArticle(found, d), host = tkHost(), art = host.parentNode;
    if (!art || art.parentNode !== view) {
      art = el('article');
      art.addEventListener('click', function (ev) { STORY_CLICK(ev); });
      add(art, host);
      view.replaceChildren(art);
    } else {
      [].slice.call(art.children).forEach(function (n) { if (n !== host) art.removeChild(n); });
    }
    art.className = built.art.className;
    art.setAttribute('data-ticket', found.address);
    var kids = [].slice.call(built.art.children);
    art.insertBefore(kids[0], host);
    kids.slice(1).forEach(function (n) { add(art, n); });
    STORY_CLICK = built.click;
    tkViewSync({d: d, found: found, m: built.m, selection: built.sel});
  }
