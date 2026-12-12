  function rrSummary(ctx, job) {
    if (job.live) return job.row.telemetry;
    var id = fullJobId(job.row.job_parts) || job.row.job;
    return id && sdList((ctx.d.telemetry || {}).recent).find(function (t) { return t.job === id.slice(0, 8); });
  }
  function rrPlan(card, plan, ended, chapters) {
    var steps = sdList(plan);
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
  function rrThisRun(card, t, ended, agents) {
    var tiles = el('div', 'rr-tiles'), rows = el('dl', 'rr-rows'), facts = el('details', 'rr-facts');
    facts.open = !!(card.facts && card.facts.open);
    card.facts = facts;
    t = t || {};
    var tokensIn = t.tokens_known ? t.tokens_in : null;
    sdFill(card, 'This run' + (ended ? ' · final' : ''), tiles);
    rrTile(tiles, reading(t.cost_usd, dollars), 'cost');
    rrTile(tiles, reading(tokensIn, compact), tokensIn ? 'tokens in · ' +
      Math.floor((200 * t.tokens_cached + tokensIn) / (2 * tokensIn)) + '% cached' : 'tokens in');
    [['tool calls', reading(t.tool_calls_total, String)], ['files touched', reading(t.files_touched, String)],
     ['sub-agents', rrAgents(agents)]].forEach(function (row) {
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
