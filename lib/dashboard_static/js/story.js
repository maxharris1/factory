  var STORY = __STORY__;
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
    var comment = storyComment(r);
    if (comment) add(who, comment);
    var cols = add(art, el('div', 'st-cols'));
    c.jp = journeyPanel(r, c.m, c.hitButtons, c.scales, c.s.scale);
    add(add(cols, el('div', 'st-main')), c.jp.sec);
    var side = add(cols, el('div', 'st-side'));
    if (found.kind === 'running' || found.kind === 'queued') add(side, liverun(r, found.kind === 'running'));
    add(side, storyChecks(d, r));
    add(side, nextPanel(c.m, 'What can happen next', !c.m.next.length));
    wireJourney(art, c);
    return art;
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
