  var SD_MARK = {done: '[x]', in_progress: '[>]', pending: '[ ]', cancelled: '[-]'};

  function sdFill(section, title, list) {
    section.hidden = false;
    section.replaceChildren(el('summary', 'sd-sum', title), list);
  }

  function rrSummary(ctx, job) {
    if (job.live) return job.row.telemetry;
    var id = fullJobId(job.row.job_parts) || job.row.job;
    return id && sdList((ctx.d.telemetry || {}).recent).find(function (t) { return t.job === id.slice(0, 8); });
  }
  function rrPlan(card, plan, ended, chapters) {
    var steps = sdList(plan);
    if (!steps.length && ended) {
      card.hidden = true;
      card.replaceChildren();
      return;
    }
    if (!steps.length) {
      sdFill(card, 'Plan', el('div', 'rr-note', 'No plan published'));
      return;
    }
    var done = steps.filter(function (p) { return p.status === 'done'; }).length;
    var bar = el('div', 'rr-bar'), list = el('ol');
    bar.setAttribute('aria-hidden', 'true');
    sdFill(card, 'Plan · ' + done + ' of ' + steps.length + ' done', bar);
    add(card, list);
    steps.forEach(function (p) {
      var status = sdOwn(SD_MARK, p.status) ? p.status : 'pending', mark = 'rv-mark rv-mark-' + status;
      var chapter = chapters[p.text], row = add(list, el('li'));
      var step = add(row, el(chapter ? 'button' : 'span', 'rr-step'));
      add(bar, el('span', mark));
      var square = add(step, el('span', mark));
      square.setAttribute('role', 'img');
      square.setAttribute('aria-label', status.replace('_', ' '));
      add(step, el(ended && status !== 'done' ? 'del' : 'span', null, p.text));
      if (chapter) {
        step.type = 'button';
        step.addEventListener('click', function () { chapter.scrollIntoView({block: 'center'}); });
      }
    });
    if (ended && done < steps.length) add(card, el('div', 'rr-note', 'plan dropped'));
  }
  var RR_QUIET = 120;
  var RR_EXCEPTIONS = [['tests_failing', 'tests failing'], ['stuck', 'stuck'], ['looping', 'looping']];
  var RR_ACTION = {build: 'Building', review: 'Reviewing', fix: 'Fixing', plan: 'Planning', clarify: 'Clarifying',
                   qa: 'Running QA', 'update-from-main': 'Updating from main'};
  function rrKnown(n) { return typeof n === 'number' && isFinite(n); }
  function rrVerdict(ctx, id) {
    if (!GH.login || !/^[0-9]+$/.test(String(id))) return null;
    var repo = ctx.found.row.repo, key = repo.toLowerCase() + '#' + id;
    storyRead({repo: repo, id: id, key: key});
    var res = ASKS[key];
    return res.ok && res.data.parsed;
  }
  function rrOutcome(title, view, secs) {
    var job = view.run, r = job.row, next = job.next, failure = reFailure(r);
    if (r.ended === 'cancelled' && GH.login && view.stoppedBy) {
      span(title, 'rr-fail', 'Stopped');
      span(title, null, ' by ' + view.stoppedBy);
    } else if (r.ended === 'failed' && (r.end_reason === 'timed-out' || r.end_reason === 'wall-clock')) {
      span(title, 'rr-fail', 'Timed out');
      if (rrKnown(secs)) span(title, null, ' after ' + dur(secs));
    } else if (failure) {
      var crash = r.ended === 'failed' && (!r.end_reason || r.end_reason === 'run-died');
      span(title, 'rr-fail', crash ? 'Crashed' : failure);
    } else if (r.action === 'review' && r.finished) {
      var result = rrVerdict(view.ctx, r.verdict);
      if (result && result.verdict === 'APPROVE') span(title, 'rr-approved', 'Approved');
      else if (result && result.verdict === 'REVISE') {
        span(title, 'rr-caution', 'Changes requested');
        var count = (result.findings || []).length;
        if (count) span(title, null, ', ' + rrCount(count, 'blocking finding', 'blocking findings'));
      } else title.textContent = 'Review complete';
    } else if (r.action === 'build' && next && next.state === 'review') {
      title.textContent = 'Built and handed to review';
    } else {
      title.textContent = next ? 'Handed off to ' + next.state : r.ended === 'done' ? 'Completed' : 'Run ended';
    }
  }
  function rrEndedAt(view) {
    var job = view.run, ctx = view.ctx;
    if (job.live) return view.streamEndedAt;
    var thread = sdList((ctx.d.relay || {}).threads).find(function (t) {
      return threadKey(t) === threadKey(ctx.found.row);
    });
    var handoff = thread && thread.handoffs.find(function (h) { return h.job === job.row.job; });
    if (handoff && rrKnown(handoff.age_seconds)) return ctx.m.now - handoff.age_seconds;
    return job.visitEnd;
  }
  function rrHead(view) {
    var job = view.run, t = view.summary || {}, ended = view.ended();
    var r = job.row, x = r.exposure || {}, attention = t.attention || {};
    var paused = !ended && attention.paused === true;
    var harness = [x.harness, t.harness, r.recipient].find(function (h) { return h && h !== 'unknown'; });
    var main = el('div', 'rr-head-main'), time = el('div', 'rr-head-time'), line = add(main, el('div', 'rr-head-line'));
    add(line, bot(harness));
    var round = /^(\d+)\/(\d+)$/.exec(r.round || '');
    add(line, el('span', 'rr-act', [r.action, round && 'round ' + round[1] + ' of ' + round[2]].filter(Boolean).join(' · ')));
    if (paused) span(line, 'sd-badge sd-badge-paused', 'PAUSED');
    else if (ended) span(line, 'sd-badge sd-badge-ended', 'REPLAY');
    else if (job.started) span(line, 'sd-badge sd-badge-live', 'LIVE');
    var isCloud = r.venue === 'cloud' && r.recipient !== 'qa';
    var where = r.device || (isCloud ? (r.cloud_runner ? '☁ cloud (' + r.cloud_runner + ')' : '☁ cloud') : '');
    add(line, el('span', 'rr-muted', [modelEffort(x), where].filter(Boolean).join(' · ')));
    var secs = rrKnown(r.elapsed_seconds) ? r.elapsed_seconds : t.elapsed_seconds;
    var quiet = rrKnown(attention.quiet_seconds) ? attention.quiet_seconds : t.last_activity_age_seconds;
    var now = add(main, el('div', 'rr-head-line rr-heading'));
    var title = add(now, el('h1', 'rr-now'));
    if (ended) rrOutcome(title, view, secs);
    else if (paused) {
      var age = rrKnown(t.last_activity_age_seconds) ? t.last_activity_age_seconds : quiet;
      if (rrKnown(view.pausedAt)) age = view.ctx.m.now - view.pausedAt;
      title.classList.add('rr-caution');
      title.textContent = 'Paused' + (rrKnown(age) ? ' ' + dur(age) + ' ago' : '') + ' · budget frozen';
    } else {
      var current = sdList(view.steps).find(function (p) { return p.status === 'in_progress'; });
      var flag = RR_EXCEPTIONS.find(function (e) { return attention[e[0]] === true; });
      var mark = flag && flag[0] !== 'tests_failing' ? 'rr-alert' : 'rv-mark-in_progress';
      now.insertBefore(el('span', 'rv-mark ' + mark), title).setAttribute('aria-hidden', 'true');
      title.textContent = current && current.text || t.live_activity || t.current_task || RR_ACTION[r.action] || r.action || 'Running';
      if (flag) add(now, el('span', 'rr-chip', flag[1]));
    }
    var budget = r.timeout_seconds, over = rrKnown(budget) && rrKnown(secs) && secs > budget ? ' rr-warn' : '';
    var spent = rrKnown(secs) ? dur(secs) : 'no reading';
    add(time, el('div', 'rr-elapsed' + over, (ended ? 'ran ' : '') + spent + (rrKnown(budget) ? ' of ' + dur(budget) : '')));
    if (rrKnown(budget) && rrKnown(secs)) {
      var meter = add(time, el('div', 'rr-meter' + over));
      meter.setAttribute('aria-hidden', 'true');
      add(meter, el('span')).style.width = Math.min(100, 100 * secs / budget) + '%';
    }
    if (ended) {
      var at = rrEndedAt(view);
      add(time, el('div', 'rr-last rr-ended', rrKnown(at) ? 'ended ' + etClock(at) : 'ended · time unknown'));
    } else {
      add(time, el('div', 'rr-last' + (quiet > RR_QUIET ? ' rr-warn' : ''),
                   'last event ' + (rrKnown(quiet) ? dur(quiet) + ' ago' : 'no reading')));
    }
    return [main, time];
  }
  function rrCount(n, one, many) { return n + ' ' + (n === 1 ? one : many); }
  function rrTests(card, t) {
    var runs = t && t.test_runs;
    card.hidden = !(runs > 0);
    if (card.hidden) return;
    var passed = t.tests_passed, failed = t.tests_failed, line = el('div', 'rr-tests');
    sdFill(card, 'Tests · ' + rrCount(runs, 'run', 'runs'), line);
    var bar = el('div', 'rr-bar rr-tests-bar');
    bar.setAttribute('aria-hidden', 'true');
    var ratio = known(passed) && known(failed) && passed + failed > 0;
    (ratio ? [[passed, 'rr-pass'], [failed, 'rr-fail']] : [[1, 'rr-none']]).forEach(function (part) {
      if (part[0]) add(bar, el('span', part[1])).style.flexGrow = String(part[0]);
    });
    card.insertBefore(bar, line);
    add(line, el('span', null, reading(passed, String) + ' passed · '));
    add(line, el('span', failed ? 'rr-fail' : null, reading(failed, String) + ' failed'));
  }
  function rrTile(parent, value, label) {
    var t = add(parent, el('div', 'rr-tile'));
    add(t, el('b', null, value));
    add(t, el('span', null, label));
  }
  function rrAgents(agents) {
    if (!Array.isArray(agents)) return 'no reading';
    var parts = ['running', 'finished', 'failed'].map(function (status) {
      var n = agents.filter(function (a) { return a && a.status === status; }).length;
      return n ? n + ' ' + status : null;
    }).filter(Boolean);
    return parts.length ? parts.join(' · ') : 'none';
  }
  function rrThisRun(card, t, ended, agents, job) {
    var tiles = el('div', 'rr-tiles'), rows = el('dl', 'rr-rows'), facts = el('details', 'rr-facts');
    facts.open = !!(card.facts && card.facts.open);
    card.facts = facts;
    t = t || {};
    var tokensIn = t.tokens_known ? t.tokens_in : null;
    sdFill(card, 'This run' + (ended ? ' · final' : ''), tiles);
    rrTile(tiles, reading(t.cost_usd, dollars), 'cost');
    rrTile(tiles, reading(tokensIn, compact), tokensIn ? 'tokens in · ' +
      Math.floor((200 * t.tokens_cached + tokensIn) / (2 * tokensIn)) + '% cached' : 'tokens in');
    var totals = [['tool calls', reading(t.tool_calls_total, String)], ['files touched', reading(t.files_touched, String)],
                  ['sub-agents', rrAgents(agents)]];
    if (ended) {
      var status = job.ended === 'done' ? 'ok' : job.ended;
      totals.push(['exit', job.end_reason || t.exit_reason || status || 'no reading']);
    }
    totals.forEach(function (row) {
      add(rows, el('dt', null, row[0]));
      add(rows, el('dd', null, row[1]));
    });
    add(card, rows);
    add(facts, el('summary', null, 'run facts'));
    [reading(t.tokens_known ? t.tokens_out : null, compact) + ' tokens out · ' +
       reading(t.commands, String) + ' commands',
     'job ' + reading(t.job, String) + ' · ' + reading(t.harness, String),
     (ended ? 'ran ' : 'elapsed ') + reading(t.elapsed_seconds, dur)].forEach(function (line) {
      add(facts, el('div', null, line));
    });
    add(card, facts);
  }
  // history.back() lands later; a sheet reopened before it lands pushes its entry from popstate (backing).
  var RR_SHEET = {dialog: null, key: null, lent: [], click: null, backing: false};
  function rrSheetDialog() {
    if (RR_SHEET.dialog) return RR_SHEET.dialog;
    var d = RR_SHEET.dialog = add(document.body, el('dialog', 'rr-sheet')), top = add(d, el('div', 'rr-sheet-top'));
    RR_SHEET.title = add(top, el('h2'));
    var close = add(top, el('button', 'rr-sheet-close', 'Close'));
    close.type = 'button';
    close.addEventListener('click', function () { rrSheetClose(false); });
    RR_SHEET.body = add(d, el('div', 'rr-sheet-body'));
    d.addEventListener('click', function (ev) {
      if (ev.target === d) rrSheetClose(false);
      else if (RR_SHEET.click) RR_SHEET.click(ev);
    });
    d.addEventListener('close', function () {
      if (!d.open && RR_SHEET.key !== null) rrSheetDone(false);
    });
    window.matchMedia('(max-width:480px)').addEventListener('change', function (ev) {
      if (!ev.matches) rrSheetClose(false);
    });
    window.addEventListener('popstate', function () {
      if (RR_SHEET.backing) {
        RR_SHEET.backing = false;
        if (d.open) history.pushState({sheet: RR_SHEET.key}, '');
      } else rrSheetClose(true);
    });
    return d;
  }
  function rrSheetLend(nodes) {
    RR_SHEET.lent.forEach(function (p) { p[0].replaceWith(p[1]); });
    RR_SHEET.lent = nodes.filter(function (n) { return n && n.parentNode; }).map(function (n) {
      var mark = document.createComment('');
      n.replaceWith(mark);
      add(RR_SHEET.body, n);
      return [mark, n];
    });
  }
  function rrSheet(key, title, nodes, click) {
    var d = rrSheetDialog();
    RR_SHEET.key = key;
    RR_SHEET.click = click || null;
    RR_SHEET.title.textContent = title;
    rrSheetLend(nodes);
    d.showModal();
    if (!RR_SHEET.backing) history.pushState({sheet: key}, '');
  }
  function rrSheetDone(popped) {
    rrSheetLend([]);
    RR_SHEET.key = null;
    if (popped) return;
    RR_SHEET.backing = true;
    history.back();
  }
  function rrSheetClose(popped) {
    if (!RR_SHEET.dialog.open) return;
    RR_SHEET.dialog.close();
    rrSheetDone(popped);
  }
  function rrSheetSwap(key, nodes) {
    if (RR_SHEET.key === key && RR_SHEET.dialog.open) rrSheetLend(nodes);
  }
  function rrSummaryRow(steps, t, open) {
    steps = sdList(steps);
    var row = el('button', 'rr-sum'), bar = add(row, el('span', 'rr-bar'));
    row.type = 'button';
    row.setAttribute('aria-haspopup', 'dialog');
    bar.setAttribute('aria-hidden', 'true');
    steps.forEach(function (p) { add(bar, el('span', 'rv-mark rv-mark-' + (sdOwn(SD_MARK, p.status) ? p.status : 'pending'))); });
    var at = steps.findIndex(function (p) { return p.status === 'in_progress'; });
    var done = steps.filter(function (p) { return p.status === 'done'; }).length;
    var step = steps.length ? 'Step ' + (at < 0 ? done : at + 1) + ' of ' + steps.length : '';
    var text = span(row, 'rr-sum-text', step);
    if (t.test_runs > 0) {
      var passed = reading(t.tests_passed, String), failed = reading(t.tests_failed, String);
      row.setAttribute('aria-description', passed + ' passed · ' + failed + ' failed');
      text.textContent += (step ? ' · ' : '') + 'tests ' + passed + ' · ';
      span(text, t.tests_failed ? 'rr-fail' : null, failed);
    }
    if (rrKnown(t.cost_usd)) span(text, null, (text.textContent ? ' · ' : '') + dollars(t.cost_usd));
    add(row, el('span', 'rr-sum-more', 'more'));
    row.addEventListener('click', open);
    return row;
  }
