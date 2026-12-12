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
