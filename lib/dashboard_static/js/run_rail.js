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
  var RR_QUIET = 120;
  var RR_EXCEPTIONS = [['tests_failing', 'tests failing'], ['stuck', 'stuck'], ['looping', 'looping']];
  function rrKnown(n) { return typeof n === 'number' && isFinite(n); }
  function rrHead(job, t, steps, ended, badge) {
    var r = job.row, x = r.exposure || {}, attention = t.attention || {};
    var harness = [x.harness, t.harness, r.recipient].find(function (h) { return h && h !== 'unknown'; });
    var main = el('div', 'rr-head-main'), time = el('div', 'rr-head-time'), line = add(main, el('div', 'rr-head-line'));
    add(line, bot(harness));
    var round = /^(\d+)\/(\d+)$/.exec(r.round || '');
    add(line, el('span', null, [r.action, round && 'round ' + round[1] + ' of ' + round[2]].filter(Boolean).join(' · ')));
    if (badge) add(line, badge);
    add(line, el('span', 'rr-muted', [modelEffort(x), r.device].filter(Boolean).join(' · ')));
    if (!ended) {
      var current = sdList(steps).find(function (p) { return p.status === 'in_progress'; });
      var now = add(main, el('div', 'rr-head-line'));
      add(now, el('span', 'rr-now', current ? current.text : t.live_activity || t.current_task || ''));
      var flag = RR_EXCEPTIONS.find(function (e) { return attention[e[0]] === true; });
      if (flag) add(now, el('span', 'rr-chip', flag[1]));
    }
    var secs = job.live && rrKnown(r.elapsed_seconds) ? r.elapsed_seconds : t.elapsed_seconds;
    var budget = r.timeout_seconds, over = rrKnown(budget) && rrKnown(secs) && secs > budget ? ' rr-warn' : '';
    var spent = rrKnown(secs) ? dur(secs) : 'no reading';
    add(time, el('div', 'rr-elapsed' + over, (ended ? 'ran ' : '') + spent + (rrKnown(budget) ? ' of ' + dur(budget) : '')));
    if (rrKnown(budget) && rrKnown(secs)) {
      var meter = add(time, el('div', 'rr-meter' + over));
      meter.setAttribute('aria-hidden', 'true');
      add(meter, el('span')).style.width = Math.min(100, 100 * secs / budget) + '%';
    }
    if (!ended) {
      var quiet = rrKnown(attention.quiet_seconds) ? attention.quiet_seconds : t.last_activity_age_seconds;
      add(time, el('div', 'rr-last' + (quiet > RR_QUIET ? ' rr-warn' : ''),
                   'last event ' + (rrKnown(quiet) ? dur(quiet) + ' ago' : 'no reading')));
    }
    return [main, time];
  }
