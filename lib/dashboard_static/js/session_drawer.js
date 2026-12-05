  var DRAWER = {root: null, head: null, close: null, job: null};

  function fullJobId(parts) {
    return Array.isArray(parts) && parts.length === 2 &&
      parts.every(function (p) { return typeof p === 'string' && /^[a-f0-9]{16}$/.test(p); }) ? parts.join('') : null;
  }

  function drawerTrigger(row, cls) {
    var job = fullJobId(row.job_parts);
    if (!job) return null;
    var b = el('button', cls, 'Live');
    b.setAttribute('type', 'button');
    b.setAttribute('data-drawer-job', job);
    b.setAttribute('aria-haspopup', 'dialog');
    b.setAttribute('aria-label', 'Open the live session of job ' + job.slice(0, 8));
    b.addEventListener('click', function () { drawerOpen(row); });
    return b;
  }

  function drawerMount() {
    var root = add(document.body, el('div', 'sd'));
    root.setAttribute('id', 'session-drawer');
    root.hidden = true;
    add(root, el('div', 'sd-backdrop')).addEventListener('click', drawerClose);
    var panel = add(root, el('aside', 'sd-panel'));
    panel.setAttribute('role', 'dialog');
    panel.setAttribute('aria-modal', 'true');
    panel.setAttribute('aria-labelledby', 'sd-title');
    DRAWER.head = add(panel, el('header', 'sd-head'));
    DRAWER.close = add(panel, el('button', 'sd-close', 'Close'));
    DRAWER.close.setAttribute('type', 'button');
    DRAWER.close.addEventListener('click', drawerClose);
    add(panel, el('div', 'sd-body'));
    DRAWER.root = root;
    document.addEventListener('keydown', function (e) { if (e.key === 'Escape' && DRAWER.job) drawerClose(); });
  }

  function drawerHead(row) {
    var title = el('h2', null, 'job ' + DRAWER.job.slice(0, 8));
    title.setAttribute('id', 'sd-title');
    title.title = DRAWER.job;
    var kids = [title, bot(row.recipient)];
    var model = modelEffort(row.exposure), attention = (row.telemetry || {}).attention || {};
    if (model) kids.push(el('span', 'model', model));
    LANES.attention.forEach(function (entry) { if (attention[entry[0]] === true) kids.push(chip(entry[1], entry[2])); });
    DRAWER.head.replaceChildren.apply(DRAWER.head, kids);
  }

  function drawerOpen(row) {
    if (!DRAWER.root) drawerMount();
    DRAWER.job = fullJobId(row.job_parts);
    DRAWER.root.setAttribute('data-job', DRAWER.job);
    drawerHead(row);
    DRAWER.root.hidden = false;
    DRAWER.close.focus();
  }

  function drawerClose() {
    var job = DRAWER.job;
    if (!job) return;
    DRAWER.job = null;
    DRAWER.root.hidden = true;
    var trigger = document.querySelector('[data-drawer-job="' + job + '"]');
    if (trigger) trigger.focus();
  }

  function drawerSync(d) {
    if (!DRAWER.job) return;
    var row = (d.running || []).filter(function (r) { return fullJobId(r.job_parts) === DRAWER.job; })[0];
    var ended = Array.prototype.some.call(DRAWER.head.children, function (n) { return n.classList.contains('sd-ended'); });
    if (row) drawerHead(row);
    else if (!ended) add(DRAWER.head, chip('ended', 'muted sd-ended'));
  }
