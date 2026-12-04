  var STORY = __STORY__;
  var ASKS = {};
  function storyAddress() {
    return new URLSearchParams(String(location.search || '')).get('ticket') || null;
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
  function storyChecks(d, r) {
    var key = ticketAddress(r).toLowerCase(), cards = d.ci_lane.cards, pr = String(r.pr || '');
    function ours(x) { return String(x.pr || '') === pr; }
    var c = cards[Object.keys(cards).filter(function (k) { return k.toLowerCase() === key && ours(cards[k]); })[0]];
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
  function storyComment(r) {
    var refs = GH.on && ghRefs(r);
    if (!refs) return null;
    var key = 'story:' + threadKey(r);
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
  function storyStop(who, found, d) {
    if (!GH.login) { stopRequest = null; return; }
    var row = found.row, parts = row.job_parts;
    var live = found.kind === 'running' || found.kind === 'queued';
    var job = live && row.stoppable === true && Array.isArray(parts) && parts.length === 2 &&
      parts.every(function (p) { return typeof p === 'string' && /^[a-f0-9]{16}$/.test(p); }) ? parts.join('') : null;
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
    storySay(who, found.kind, r, c.m);
    storyStop(who, found, d);
    var comment = storyComment(r);
    if (comment) add(who, comment);
    var cols = add(art, el('div', 'st-cols'));
    c.jp = journeyPanel(r, c.m, c.hitButtons, c.scales, c.s.scale);
    var main = add(cols, el('div', 'st-main'));
    add(main, c.jp.sec);
    add(main, storyPanel(found, c.m));
    var side = add(cols, el('div', 'st-side'));
    if (found.kind === 'running' || found.kind === 'queued') add(side, liverun(r, found.kind === 'running'));
    add(side, storyChecks(d, r));
    add(side, nextPanel(c.m, 'What can happen next', !c.m.next.length));
    wireJourney(art, c);
    return art;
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
  function renderStory(d) {
    var view = byId('storyview');
    if (!view) return;
    if (!GH.started) { GH.started = true; ghStart(); }
    var address = storyAddress();
    loadRecords(d, address);
    tickers.push({run: function () { loadRecords(latest, storyAddress()); }});
    var found = address === null ? null : resolveTicket(d, address, RECORDS.tickets);
    view.replaceChildren(found ? storyArticle(found, d) : noTicket(d, address, RECORDS.tickets, 'tickets.html', 'Tickets page'));
  }
