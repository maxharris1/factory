  var DRAWER = {root: null, panel: null, head: null, close: null, job: null, inert: []};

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
    return b;
  }

  function drawerRow(d, job) {
    return ((d && d.running) || []).filter(function (r) { return fullJobId(r.job_parts) === job; })[0] || null;
  }

  function drawerStops() {
    return Array.prototype.filter.call(DRAWER.panel.querySelectorAll('button, a[href]'), function (n) {
      return !n.disabled && !n.hidden;
    });
  }

  function drawerKey(e) {
    if (!DRAWER.job) return;
    if (e.key === 'Escape') { drawerClose(); return; }
    if (e.key !== 'Tab') return;
    var stops = drawerStops(), at = stops.indexOf(document.activeElement);
    var next = e.shiftKey ? (at <= 0 ? stops.length - 1 : at - 1) : (at < 0 || at === stops.length - 1 ? 0 : at + 1);
    e.preventDefault();
    stops[next].focus();
  }

  function drawerShield(e) {
    if (!DRAWER.job) return;
    drawerKey(e);
    e.stopPropagation();
  }

  function drawerMount() {
    var root = add(document.body, el('div', 'sd'));
    root.setAttribute('id', 'session-drawer');
    root.hidden = true;
    root.addEventListener('keydown', drawerShield);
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
    DRAWER.panel = panel;
  }

  function drawerHead(row) {
    var title = el('h2', null, 'job ' + DRAWER.job.slice(0, 8));
    title.setAttribute('id', 'sd-title');
    title.title = DRAWER.job;
    var kids = [title];
    if (row) {
      kids.push(bot(row.recipient));
      var model = modelEffort(row.exposure), attention = (row.telemetry || {}).attention || {};
      if (model) kids.push(el('span', 'model', model));
      LANES.attention.forEach(function (entry) { if (attention[entry[0]] === true) kids.push(chip(entry[1], entry[2])); });
    }
    DRAWER.head.replaceChildren.apply(DRAWER.head, kids);
  }

  function drawerOpen(job) {
    if (!DRAWER.root) drawerMount();
    DRAWER.job = job;
    DRAWER.root.setAttribute('data-job', job);
    drawerHead(drawerRow(latest, job));
    DRAWER.inert = Array.prototype.filter.call(document.body.children, function (n) {
      return n !== DRAWER.root && !n.inert;
    });
    DRAWER.inert.forEach(function (n) { n.inert = true; });
    DRAWER.root.hidden = false;
    DRAWER.close.focus();
  }

  function drawerClose() {
    var job = DRAWER.job;
    if (!job) return;
    DRAWER.job = null;
    DRAWER.root.hidden = true;
    DRAWER.inert.forEach(function (n) { n.inert = false; });
    DRAWER.inert = [];
    var trigger = document.querySelector('[data-drawer-job="' + job + '"]');
    if (trigger) trigger.focus();
  }

  function drawerSync(d) {
    if (!DRAWER.job) return;
    var row = drawerRow(d, DRAWER.job);
    var ended = Array.prototype.some.call(DRAWER.head.children, function (n) { return n.classList.contains('sd-ended'); });
    if (row) drawerHead(row);
    else if (!ended) add(DRAWER.head, chip('ended', 'muted sd-ended'));
  }

  document.addEventListener('click', function (e) {
    var trigger = e.target.closest('button[data-drawer-job]');
    if (trigger) drawerOpen(trigger.getAttribute('data-drawer-job'));
  });
  window.addEventListener('keydown', function (e) {
    if (DRAWER.root && !DRAWER.root.contains(e.target)) drawerShield(e);
  }, true);
