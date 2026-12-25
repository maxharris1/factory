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
  function storyNext(m) {
    if (m.ended === 'shipped') return 'Nothing. It shipped.';
    if (m.ended === 'stopped') {
      var ways = m.ways_out.map(function (w) { return w.to; });
      return ways.length ? 'A person can move it to ' + anyOf(ways) + '.' : 'Nothing. No way out is on the chart.';
    }
    if (m.next.length) return 'It can go to ' + anyOf(m.next.map(function (n) { return n.to; })) + '.';
    return m.state ? 'Nothing. ' + m.state + ' is the end.' : 'Nothing. Its state is not recorded.';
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
  function storyComment(r, scope, address) {
    var refs = GH.on && ghRefs(r);
    if (!refs) return null;
    var key = (scope || 'story') + ':' + threadKey(r);
    var p = GH.panels[key] || (GH.panels[key] = storyCommentBuild());
    p.refs = refs;
    p.address = address;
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
      var body = p.text.value, refs = p.refs, n = refs.pr || refs.issue, address = p.address;
      if (!body.trim()) return;
      p.post.disabled = true;
      ghPost('/api/comment', {repo: refs.repo, kind: refs.pr ? 'pull' : 'issue', number: Number(n), body: body}, true)
        .then(function (res) {
          p.post.disabled = false;
          if (res.ok && p.text.value === body) p.text.value = '';
          if (inSignedOut(res)) {
            BAND_ENDED[address] = IN_ENDED;
            p.out.textContent = '';
            ghSet(false, {});
            return;
          }
          ghResult(p.out, res, 'posted');
        });
    }, 'st-post');
    p.out = add(row, el('span', 'gh-out'));
    return p;
  }
  var stopRequest = null;
  var venueRequests = {};
  function storyVenueCurrent(d, repo, ticketId) {
    var list = d && d.venue_editor && Array.isArray(d.venue_editor.ticket_overrides)
      ? d.venue_editor.ticket_overrides : [];
    var targetRepo = String(repo || '').toLowerCase();
    var targetId = String(ticketId || '');
    for (var i = 0; i < list.length; i++) {
      var item = list[i];
      if (item && String(item.repo || '').toLowerCase() === targetRepo && String(item.ticket_id || '') === targetId) {
        return item.override || 'auto';
      }
    }
    return 'auto';
  }
  function storyVenueError(code) {
    var words = (STORY.venue && STORY.venue.errors) || {};
    return (code && words[code]) || 'Could not update venue override.';
  }
  function storyVenue(found, d) {
    if (!d || !d.venue_editor || !found || !found.row) return null;
    var row = found.row;
    var repo = row.repo, ticketId = row.ticket_id;
    if (!repo || !ticketId) return null;
    var current = storyVenueCurrent(d, repo, ticketId);
    var canEdit = Boolean(GH.on && GH.login);
    var key = String(repo).toLowerCase() + '#' + String(ticketId);
    var session = storyHoldSession();
    var req = venueRequests[key];
    if (!canEdit || (req && req.session !== session)) {
      delete venueRequests[key];
      req = null;
    }
    if (!canEdit && current === 'auto') return null;
    if (req && req.id && req.phase === 'queued') {
      var audit = ((d.settings || {}).results || []).find(function (r) {
        return r && r.target === 'venue' && r.id === req.id;
      });
      if (audit && audit.result === 'applied') {
        if (current === req.override || (req.auditAt && d.generated_at_epoch > req.auditAt)) {
          req.phase = 'applied';
          req.message = STORY.venue.applied;
          req.tone = 'ok';
        } else if (!req.auditAt) {
          req.auditAt = d.generated_at_epoch;
        }
      } else if (audit) {
        req.phase = 'error';
        req.message = storyVenueError(audit.error || audit.result);
        req.tone = 'bad';
      }
    }
    var box = el('div', 'jd-gh st-venue');
    box.setAttribute('data-ticket-venue', current);
    span(box, 'st-venue-label', STORY.venue.label + ':');
    if (canEdit) {
      var grp = add(box, el('span', 'st-venue-opts'));
      grp.setAttribute('role', 'group');
      grp.setAttribute('aria-label', 'Execution venue override');
      var busy = Boolean(req && (req.phase === 'sending' || req.phase === 'queued'));
      STORY.venue.options.forEach(function (opt) {
        var btn = add(grp, el('button', 'st-venue-btn', STORY.venue.labels[opt] || opt));
        btn.setAttribute('type', 'button');
        btn.setAttribute('data-venue-opt', opt);
        var active = busy ? (req.override === opt) : (current === opt);
        btn.setAttribute('aria-pressed', active ? 'true' : 'false');
        btn.disabled = busy;
        btn.addEventListener('click', function () {
          if (btn.disabled || opt === current) return;
          var entry = venueRequests[key] = {
            session: session, phase: 'sending', override: opt, id: null, message: 'saving...', tone: '',
          };
          render(latest);
          ghPost('/api/settings', {
            target: 'venue', op: 'ticket-override', repo: repo, ticket_id: String(ticketId), override: opt,
          }, true).then(function (res) {
            if (venueRequests[key] !== entry || storyHoldSession() !== session) return;
            if (res.status === 202 && res.data && res.data.id) {
              entry.phase = 'queued';
              entry.id = res.data.id;
              entry.message = STORY.venue.queued;
              entry.tone = '';
            } else {
              entry.phase = 'error';
              entry.message = storyVenueError(res.error || 'network');
              entry.tone = 'bad';
            }
            render(latest);
          });
        });
      });
    } else {
      span(box, 'st-venue-val', STORY.venue.labels[current] || current);
    }
    if (canEdit && req && req.message) {
      var out = span(box, 'st-venue-out' + (req.tone ? ' ' + req.tone : ''), req.message);
      out.setAttribute('role', 'status');
    }
    return box;
  }
  var HOLDS = {};
  var HOLD_LINEAR = /^[A-Z][A-Z0-9]{0,9}-[1-9][0-9]{0,9}$/;
  var HOLD_DONE = {merged: 1, done: 1, abandoned: 1, refused: 1};
  var HOLD_HIDE = {closed: 1, 'not-pull-request': 1, 'linear-ticket': 1, 'not-github': 1, 'no-hold-rule': 1,
                   'not-in-snapshot': 1};
  var HOLD_SETTLE_MS = 60000;
  function storyHoldSession() { return (GH.login || '') + '|' + (GH.csrf || ''); }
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
    if (res.error === 'github' && data.github_status) {
      var line = words['github-status'].replace('{n}', String(data.github_status));
      var hint = typeof data.hint === 'string' ? data.hint : '';
      return hint ? line.replace('{hint}', hint) : line.replace(' ({hint})', '');
    }
    return words[res.error] || words.fallback;
  }
  function storyHoldEnded(res) {
    var data = res.data || {};
    return res.status === 401 || res.error === 'csrf' || (data.github_status === 401 && data.retry !== true);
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
    entry.ended = true;
    entry.phase = 'ready';
    ghSet(false, {});
  }
  function storyHoldEndedMessage(found, d) {
    var target = storyHoldTarget(found, d);
    if (!target) return '';
    var entry = HOLDS[target.ref.toLowerCase()];
    return entry && entry.ended && !entry.hidden ? (entry.message || '') : '';
  }
  function storyHoldStale(entry, target, d) {
    if (entry.signin || entry.phase === 'loading' || entry.phase === 'posting') return false;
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
      if (inGithubRefused(res)) {
        entry.phase = 'ready';
        entry.on = null;
        entry.signin = true;
        entry.message = STORY.hold.signInAgain;
        entry.tone = 'bad';
        if (latest) render(latest);
        return;
      }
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
        entry.message = inUnsure(res) ? STORY.hold.unsure : storyHoldMessage(res);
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
    if (entry.signin) rvAuth(add(box, el('div', 'rv-auth')), true);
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
  function journeySay(m) {
    var start = firstStart(m);
    if (!m.hops && start !== null && m.now - start < 60) return 'Just started.';
    var longest = -1, state, rounds = 0;
    m.visits.forEach(function (v) {
      if (v.state === 'fixing') rounds++;
      if (v.current && m.ended) return;
      var seconds = v.current && known(v.started_at) ? m.now - v.started_at : v.duration_seconds;
      if (known(seconds) && seconds > longest) { longest = seconds; state = v.state; }
    });
    var time = state ? 'Most of the time went to ' + state + '. ' : '';
    var revise = rounds === 1 ? ', 1 of them a revise round' : rounds ? ', ' + rounds + ' of them revise rounds' : '';
    return time + hopsText(m.hops) + (m.ended ? '' : ' so far') + revise + '.';
  }
  function journeyRun(c, found, sel) {
    var visits = c.m.visits, id = bandPicked(sel);
    if (c.s.picked && c.s.runKey === sel.key) return;
    c.s.runKey = sel.key;
    c.s.picked = false;
    if (!id && found.kind === 'running') id = fullJobId(found.row.job_parts);
    var visit = id ? visits.find(function (v) { return tkHas(v, id); })
      : storyOrder(visits).filter(function (v) { return tkHas(v, null); }).pop();
    if (visit) c.s.selected = c.m.selected = visit.index;
  }
  function wireBandJourney(c) {
    var click = wireJourney(c);
    function firstJob(v) { return (v.jobs || []).find(function (j) { return fullJobId(j.job_parts); }); }
    return function (ev) {
      click(ev);
      var button = ev.target.closest('button');
      if (c.scales.indexOf(button) >= 0) {
        BAND_SCALE = c.s.scale;
        bandSave('mc-journey-scale', BAND_SCALE);
      }
      var i = c.hitButtons.indexOf(button);
      if (i < 0) return;
      var visit = i === 0 ? storyOrder(c.m.visits).find(firstJob) : c.m.visits[i];
      var job = visit && firstJob(visit);
      if (job) {
        c.s.picked = false;
        location.hash = bandJobHref(c.key, fullJobId(job.job_parts));
      }
    };
  }
  function storyArticle(found, d) {
    var spec = DETAIL.kinds[found.kind], r = found.row;
    var c = detailContext(found.address, r, d, spec.started);
    c.still = spec.still;
    c.m.now = c.generated;
    var art = el('article', 'jobpage ticketpage st-page');
    art.setAttribute('data-ticket', found.address);
    var sel = tkSelection(found, c.m);
    journeyRun(c, found, sel);
    c.s.scale = c.m.all_durations_known && BAND_SCALE === 'scale' ? 'scale' : 'even';
    c.jp = journeyPanel(r, c.m, c.hitButtons, c.scales, c.s.scale);
    c.jp.sec.insertBefore(el('p', 'tb-say-journey', journeySay(c.m)), c.jp.box);
    var panels = [c.jp.sec, storyChecks(d, r), nextPanel(c.m, 'What can happen next', !c.m.next.length), storyContext(found)];
    add(art, ticketBand(found, c.m, d, sel, panels));
    return {art: art, m: c.m, sel: sel, click: wireBandJourney(c)};
  }
  function storyOrder(visits) {
    var last = -Infinity;
    return visits.map(function (v) {
      if (known(v.started_at)) last = v.started_at;
      return {v: v, at: last};
    }).sort(function (a, b) { return (a.at - b.at) || (a.v.index - b.v.index); })
      .map(function (o) { return o.v; });
  }
  function storyRead(ask) {
    if (!ask.key || ASKS[ask.key]) return;
    ASKS[ask.key] = {state: 'loading'};
    ghGet('/api/ask?repo=' + encodeURIComponent(ask.repo) + '&id=' + ask.id).then(function (res) {
      ASKS[ask.key] = res;
      if (latest) render(latest);
    });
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
  function storyHasJobs(found, m) {
    if (found.kind === 'running' || found.kind === 'queued') return true;
    return m.visits.some(function (v) { return (v.jobs || []).length; });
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
    art.insertBefore(built.art.children[0], host);
    STORY_CLICK = built.click;
    if (built.sel.kind === 'job' && built.sel.id === null && !storyHasJobs(found, built.m)) {
      tkViewSync(null);
      host.replaceChildren(el('p', 'empty', 'No runs yet'));
    } else {
      tkViewSync({d: d, found: found, m: built.m, selection: built.sel});
    }
  }
