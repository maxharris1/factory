  var DRAWER = {root: null, panel: null, head: null, badge: null, body: null, close: null, jump: null, job: null, inert: [],
                session: null, steer: null, qa: null};
  var SD_NO_STREAM = 'No live transcript recorded for this run';
  var SD_STATES = {
    waiting: {gate: true, notice: 'Loading this run.'},
    readonly: {gate: true, notice: 'Read-only view. The live transcript needs a signed-in session.'},
    signin: {gate: true, notice: 'Read-only view. Sign in with GitHub to watch the live transcript.', signin: true},
    empty: {gate: true, notice: SD_NO_STREAM},
    cloud: {gate: true, notice: 'Cloud session running \u2014 open external link to watch live'},
    live: {badge: 'LIVE', transcript: true},
    ended: {badge: 'REPLAY'},
    gone: {notice: SD_NO_STREAM}
  };
  var SD_TONE = {running: 'warn', ok: 'ok', error: 'bad', finished: 'ok', failed: 'bad'};
  var SD_QA_ACTIVE = {launching: 1, running: 1};
  var SD_HTTPS = /^https:\/\/[A-Za-z0-9._~-]+(:[0-9]+)?([\/?#][A-Za-z0-9._~:\/?#&=+-]*)?$/;
  var SD_QA_TONE = {launching: 'accent', running: 'accent', reported: 'ok', dropped: 'bad', gap: 'warn',
                    cancelled: 'muted', 'timed-out': 'bad'};
  var SD_STEER_STATUS = {queued: ['queued', 'warn'], delivered: ['delivered', 'ok'], applied: ['delivered', 'ok'],
                         rejected: ['rejected', 'bad'], failed: ['failed', 'bad']};
  var SD_MARK = {done: '[x]', in_progress: '[>]', pending: '[ ]', cancelled: '[-]'};
  var SD_RENDER = {
    side: function (s, r) { if (r.kind === 'browser') sdBrowserShow(s, r); },
    say: function (s, row) { sdItem(s, row, 'say', row.record.text); },
    error: function (s, row) { sdItem(s, row, 'error', row.record.title); },
    tool: function (s, row, isNew) {
      if (isNew) {
        s.cards[row.seq] = sdCard(s, row);
        return;
      }
      var card = s.cards[row.seq];
      sdCardStatus(card, row.status);
      if (row.end_ts === null) return;
      card.dur.textContent = sdSecs(row.dur);
      add(card.box, el('pre', 'sd-preview', row.output_preview));
    },
    plan: function (s, r) {
      var steps = sdList(r.plan), list = el('ol');
      steps.forEach(function (p) {
        var status = sdOwn(SD_MARK, p.status) ? p.status : 'pending', row = add(list, el('li', 'sd-plan-' + status));
        add(row, el('span', 'sd-mark', SD_MARK[status])).setAttribute('aria-hidden', 'true');
        add(row, el('span', null, p.text));
      });
      var done = steps.filter(function (p) { return p.status === 'done'; }).length;
      sdFill(s.plan, 'Plan · ' + done + ' of ' + steps.length + ' done', list);
    },
    agents: function (s, r) {
      var agents = sdList(r.subagents), list = el('ul');
      agents.forEach(function (a) {
        var row = add(list, el('li', 'sd-agent' + (sdOwn(SD_TONE, a.status) ? ' sd-agent-' + a.status : '')));
        add(row, el('span', 'sd-agent-kind', a.kind));
        add(row, el('span', 'sd-agent-desc', a.description));
        add(row, sdStatus(el('span'), a.status));
      });
      var running = agents.filter(function (a) { return a.status === 'running'; }).length;
      sdFill(s.agents, 'Sub-agents · ' + agents.length + ' spawned · ' + running + ' running', list);
    },
    steer: function (s, row) {
      var r = row.record, item = sdItem(s, row, 'steer-event'), head = add(item, el('div', 'sd-steer-head'));
      var status = sdOwn(SD_STEER_STATUS, r.status) ? SD_STEER_STATUS[r.status] : [r.status, 'muted'];
      add(head, el('span', 'sd-steer-actor', r.actor));
      add(head, el('span', 'sd-steer-op', r.op));
      add(head, chip(status[0], 'sd-status ' + status[1]));
      if (r.pinned_to_pr === true) add(head, chip('pinned to PR', 'muted sd-pin'));
      if (typeof r.text === 'string' && r.text) add(item, el('div', 'sd-steer-text', r.text));
    }
  };

  function sdOwn(table, key) { return Object.prototype.hasOwnProperty.call(table, key); }

  function sdList(v) { return (Array.isArray(v) ? v : []).map(function (x) { return x || {}; }); }

  function sdSecs(t) {
    t = Math.max(0, t);
    return t < 10 ? t.toFixed(1) + 's' : dur(t);
  }

  function sdStatus(node, status) {
    var text = status === undefined || status === null ? '' : String(status);
    node.textContent = text;
    node.className = 'chip sd-status ' + (sdOwn(SD_TONE, text) ? SD_TONE[text] : 'muted');
    return node;
  }

  function sdItem(s, r, variant, text) {
    var item = add(s.list, el('li', 'sd-frame sd-' + variant, text));
    item.setAttribute('data-seq', String(r.seq));
    return item;
  }

  function sdCard(s, r) {
    var item = sdItem(s, r, 'tool'), box = add(item, el('details')), head = add(box, el('summary'));
    add(head, el('span', 'sd-tool-title', r.title));
    var card = {item: item, box: box, status: add(head, el('span')), dur: add(head, el('span', 'sd-dur'))};
    sdCardStatus(card, r.status);
    return card;
  }

  function sdCardStatus(card, status) {
    sdStatus(card.status, status);
    card.item.className = 'sd-frame sd-tool' + (status === 'error' ? ' sd-tool-error' : '');
  }

  function sdSection(cls) {
    var section = el('details', 'sd-section ' + cls);
    section.open = true;
    section.hidden = true;
    return section;
  }

  function sdBrowser(s) {
    var section = sdSection('sd-browser');
    add(section, el('summary', 'sd-sum', 'Browser'));
    var stage = add(section, el('div', 'sd-browser-stage')), bar = add(stage, el('div', 'sd-browser-bar'));
    var view = {section: section, stage: stage, bar: bar, img: null, shots: [], at: -1, live: true,
      url: add(bar, el('span', 'sd-browser-url')), action: add(bar, el('span', 'sd-browser-action')),
      ts: add(bar, el('span', 'sd-browser-ts')),
      expired: add(stage, el('p', 'sd-browser-expired', 'Frame expired'))};
    view.mode = sdButton(bar, 'sd-browser-mode', 'LIVE', function () {
      if (DRAWER.session === s) sdBrowserSeek(s, view.live ? view.at : view.shots.length - 1, !view.live);
    });
    view.mode.setAttribute('aria-pressed', 'false');
    view.expired.hidden = true;
    var timeline = add(section, el('div', 'sd-browser-timeline'));
    timeline.hidden = true;
    view.timeline = timeline;
    view.prev = sdButton(timeline, 'sd-browser-prev', '\u25c0 key', function () { sdBrowserJump(s, -1); });
    view.prev.setAttribute('aria-label', 'Previous key moment');
    view.prev.disabled = true;
    var track = add(timeline, el('div', 'sd-browser-track'));
    var scrub = add(track, el('input', 'sd-browser-scrub'));
    scrub.setAttribute('type', 'range');
    scrub.setAttribute('min', '0');
    scrub.setAttribute('max', '0');
    scrub.setAttribute('aria-label', 'Browser timeline');
    scrub.value = '0';
    scrub.disabled = true;
    scrub.addEventListener('input', function () {
      if (DRAWER.session !== s || !view.shots.length) return;
      var idx = parseInt(scrub.value, 10);
      if (!isNaN(idx)) sdBrowserSeek(s, Math.max(0, Math.min(view.shots.length - 1, idx)), false);
    });
    view.scrub = scrub;
    view.ticks = add(track, el('div', 'sd-browser-ticks'));
    view.ticks.setAttribute('aria-hidden', 'true');
    view.next = sdButton(timeline, 'sd-browser-next', 'key \u25b6', function () { sdBrowserJump(s, 1); });
    view.next.setAttribute('aria-label', 'Next key moment');
    view.next.disabled = true;
    return view;
  }

  function sdBrowserTickKind(action) {
    if (typeof action !== 'string') return '';
    if (/^error\b/i.test(action)) return 'error';
    if (/^click\b/i.test(action)) return 'click';
    if (/^navigat/i.test(action)) return 'navigation';
    return '';
  }

  function sdBrowserKey(view, dir) {
    for (var i = view.at + dir; i >= 0 && i < view.shots.length; i += dir) {
      if (view.shots[i].key_moment) return i;
    }
    return -1;
  }

  function sdBrowserTicks(view) {
    var n = view.shots.length, nodes = [];
    view.shots.forEach(function (shot, i) {
      if (!shot.key_moment) return;
      var kind = sdBrowserTickKind(shot.action);
      var tick = el('span', 'sd-browser-tick' + (kind ? ' sd-browser-tick-' + kind : ''));
      tick.setAttribute('data-index', String(i));
      if (kind) tick.setAttribute('data-kind', kind);
      if (shot.action) tick.title = shot.action;
      var pct = n > 1 ? Math.round(i / (n - 1) * 10000) / 100 : 0;
      tick.style.left = pct + '%';
      nodes.push(tick);
    });
    view.ticks.replaceChildren.apply(view.ticks, nodes);
  }

  function sdBrowserControls(view) {
    var n = view.shots.length;
    view.timeline.hidden = n === 0;
    view.scrub.setAttribute('max', String(Math.max(0, n - 1)));
    view.scrub.value = String(Math.max(0, view.at));
    view.scrub.disabled = n <= 1;
    view.prev.disabled = sdBrowserKey(view, -1) < 0;
    view.next.disabled = sdBrowserKey(view, 1) < 0;
    view.mode.textContent = view.live ? 'LIVE' : 'Scrubbing';
    view.mode.setAttribute('aria-pressed', String(!view.live));
  }

  function sdBrowserFrame(s) {
    var view = s.browser, r = view.shots[view.at], img = el('img', 'sd-browser-img'), at = new Date(r.ts * 1000);
    img.setAttribute('alt', 'Browser frame');
    img.setAttribute('src', '/api/jobs/' + encodeURIComponent(s.job) + '/browser/frames/' +
      encodeURIComponent(String(r.frame_id)) + '.jpg');
    img.addEventListener('error', function () {
      if (DRAWER.session !== s || view.img !== img) return;
      img.hidden = true;
      view.expired.hidden = false;
    });
    view.stage.replaceChildren(img, view.bar, view.expired);
    view.img = img;
    view.expired.hidden = true;
    view.url.textContent = r.url;
    view.action.textContent = r.action;
    view.ts.textContent = isNaN(at) ? '' : [at.getHours(), at.getMinutes(), at.getSeconds()].map(pad).join(':');
  }

  function sdBrowserSeek(s, idx, live) {
    var view = s.browser;
    view.live = live;
    if (idx >= 0 && idx < view.shots.length && idx !== view.at) {
      view.at = idx;
      sdBrowserFrame(s);
    }
    sdBrowserControls(view);
  }

  function sdBrowserJump(s, dir) {
    if (DRAWER.session !== s) return;
    var target = sdBrowserKey(s.browser, dir);
    if (target >= 0) sdBrowserSeek(s, target, false);
  }

  function sdBrowserShow(s, r) {
    var view = s.browser;
    view.section.hidden = false;
    view.shots.push({frame_id: r.frame_id, url: r.url, action: r.action, ts: r.ts, key_moment: r.key_moment === true});
    sdBrowserTicks(view);
    if (view.live || view.at < 0) {
      view.at = view.live ? view.shots.length - 1 : 0;
      sdBrowserFrame(s);
    }
    sdBrowserControls(view);
  }

  function sdBrowserFlag(s) {
    var row = drawerRow(latest, s.job);
    if (s.browser && row && (row.telemetry || {}).has_browser === true) s.browser.section.hidden = false;
  }

  function sdHttpsUrl(v) {
    if (typeof v !== 'string' || v.length > 512 || !SD_HTTPS.test(v)) return null;
    var u;
    try { u = new URL(v); } catch (err) { return null; }
    return u.protocol === 'https:' && u.hostname && !u.username && !u.password ? v : null;
  }

  function sdCloudOnly(lane) {
    return sdOwn(SD_QA_ACTIVE, lane.state) && lane.has_stream !== true && !!sdHttpsUrl(lane.agent_url);
  }

  var CK_QA_PATH = /^\/qa\/runs\/[A-Za-z0-9._-]{1,64}(?:\/lane-[1-9][0-9]*\/[^\s"'<>]+)?$/;

  function ckSafeQaUrl(url) {
    if (typeof url !== 'string' || url.indexOf('..') >= 0 || url.indexOf('//') >= 0) return null;
    return CK_QA_PATH.test(url) ? url : null;
  }

  function ckRunUrl(vqa) {
    if (!vqa || typeof vqa !== 'object') return null;
    var direct = ckSafeQaUrl(vqa.run_url);
    if (direct) return direct;
    if (Array.isArray(vqa.run) && vqa.run.length) return ckSafeQaUrl('/qa/runs/' + vqa.run.join(''));
    return null;
  }

  function ckMediaUrl(vqa, m) {
    if (!m || typeof m !== 'object') return null;
    var direct = ckSafeQaUrl(m.url);
    if (direct) return direct;
    var runUrl = ckRunUrl(vqa);
    if (!runUrl || typeof m.lane !== 'number' || m.lane < 1 || !Array.isArray(m.path_parts) || !m.path_parts.length) return null;
    return ckSafeQaUrl(runUrl + '/lane-' + m.lane + '/' + m.path_parts.join(''));
  }

  function ckMediaGallery(parent, vqa) {
    if (!vqa || typeof vqa !== 'object') return;
    var items = Array.isArray(vqa.media) ? vqa.media : [];
    if (!items.length) {
      var runUrl = ckRunUrl(vqa);
      var empty = add(parent, el('p', 'empty', 'Visual QA evidence '));
      if (runUrl) {
        var a = add(empty, link(null, runUrl));
        a.setAttribute('target', '_blank');
        a.setAttribute('rel', 'noopener noreferrer');
        a.textContent = 'open QA run';
      } else {
        empty.appendChild(document.createTextNode('pending upload'));
      }
      return;
    }
    var grid = add(parent, el('div', 'ck-gallery'));
    items.forEach(function (m) {
      var url = ckMediaUrl(vqa, m);
      if (!url) return;
      var label = String(m.scenario || (Array.isArray(m.path_parts) ? m.path_parts.join('') : m.path) || 'evidence');
      var fig = add(grid, el('figure', 'ck-media'));
      if (m.kind === 'video') {
        var vid = add(fig, el('video'));
        vid.setAttribute('controls', '');
        vid.setAttribute('preload', 'metadata');
        vid.setAttribute('src', url);
      } else {
        var img = add(fig, el('img'));
        img.setAttribute('src', url);
        img.setAttribute('alt', label);
        img.setAttribute('loading', 'lazy');
      }
      var cap = add(fig, el('figcaption'));
      var a = add(cap, link(null, url));
      a.setAttribute('target', '_blank');
      a.setAttribute('rel', 'noopener noreferrer');
      a.textContent = label;
      if (m.result) add(cap, chip(String(m.result), m.result === 'verified' ? 'ok' : m.result === 'failed' ? 'bad' : 'muted'));
    });
  }

  function sdQaMedia(d, lane) {
    var key = Array.isArray(lane.run) ? lane.run.join('') : '';
    if (!key) return null;
    var runs = (((d && d.qa) || {}).runs || []).slice(), records = RECORDS.tickets || {};
    Object.keys(records).forEach(function (k) {
      ((records[k] && records[k].visits) || []).forEach(function (v) {
        (v.jobs || []).forEach(function (j) { if (j && j.qa) runs.push(j.qa); });
      });
    });
    for (var i = 0; i < runs.length; i++) {
      var r = runs[i] || {};
      if (r.evidence !== 'present' || !Array.isArray(r.run) || r.run.join('') !== key) continue;
      var vqa = {run: r.run, media: Array.isArray(r.media) ? r.media : []};
      vqa.media = vqa.media.filter(function (m) { return ckMediaUrl(vqa, m); });
      if (vqa.media.length) return vqa;
    }
    return null;
  }

  function drawerQaExtras(lane, d) {
    var qa = DRAWER.qa, s = DRAWER.session, href = lane ? sdHttpsUrl(lane.agent_url) : null;
    var vqa = lane ? sdQaMedia(d, lane) : null;
    qa.link.hidden = !href;
    if (href) {
      qa.link.setAttribute('href', href);
      qa.link.textContent = 'Open cloud session (' + lane.runner + ') \u2197';
    } else {
      qa.link.removeAttribute('href');
    }
    var key = vqa ? vqa.media.map(function (m) { return ckMediaUrl(vqa, m); }).join('\n') : '';
    if (key !== s.evidenceKey) {
      s.evidenceKey = key;
      qa.evidence.replaceChildren();
      if (vqa) {
        add(qa.evidence, el('summary', 'sd-sum', 'QA Evidence \u00b7 ' + vqa.media.length));
        ckMediaGallery(qa.evidence, vqa);
      }
    }
    qa.evidence.hidden = !vqa;
    qa.box.hidden = !href && !vqa;
  }

  function sdFill(section, title, list) {
    section.hidden = false;
    section.replaceChildren(el('summary', 'sd-sum', title), list);
  }

  function fullJobId(parts) {
    return Array.isArray(parts) && parts.length === 2 &&
      parts.every(function (p) { return typeof p === 'string' && /^[a-f0-9]{16}$/.test(p); }) ? parts.join('') : null;
  }

  function qaLaneTone(lane) {
    return lane && sdOwn(SD_QA_TONE, lane.state) ? SD_QA_TONE[lane.state] : 'muted';
  }

  function drawerButtonId(job, cls, text, label) {
    if (!job) return null;
    var b = el('button', cls, text);
    b.setAttribute('type', 'button');
    b.setAttribute('data-drawer-job', job);
    b.setAttribute('aria-haspopup', 'dialog');
    b.setAttribute('aria-label', (label || 'Open the live session of job') + ' ' + job.slice(0, 8));
    return b;
  }

  function drawerTrigger(row, cls, text, label) {
    return drawerButtonId(fullJobId(row.job_parts), cls, text, label);
  }

  function qaDrawerTrigger(lane, text) {
    var job = fullJobId(lane && lane.lane);
    if (!job) return null;
    var btnText = text !== undefined && text !== null ? text : (sdOwn(SD_QA_ACTIVE, lane.state) ? 'Live' : 'Session');
    return drawerButtonId(job, 'qa-drawer', btnText, 'Open QA lane ' + lane.lane_no + ' (' + lane.runner + ')');
  }

  function replayable(j) {
    return !!j && j.finished === true && j.has_stream === true;
  }

  function replayTrigger(j) {
    return replayable(j) ? drawerTrigger(j, 'replay', 'Replay', 'Replay the session of job') : null;
  }

  function drawerQaLane(d, job) {
    return (((d && d.qa) || {}).lanes || []).filter(function (l) {
      return fullJobId(l && l.lane) === job;
    })[0] || null;
  }

  function drawerRow(d, job) {
    return ((d && d.running) || []).filter(function (r) { return fullJobId(r.job_parts) === job; })[0] || null;
  }

  function drawerVisitJob(d, job) {
    var flows = ((d && d.running) || []).concat((d && d.queued) || []).map(function (r) { return r.flow; });
    var records = RECORDS.tickets || {};
    Object.keys(records).forEach(function (k) { flows.push(records[k]); });
    var found = null;
    flows.forEach(function (f) {
      ((f && f.visits) || []).forEach(function (v) {
        (v.jobs || []).forEach(function (j) { if (!found && fullJobId(j.job_parts) === job) found = j; });
      });
    });
    return found;
  }

  function sdShown(n) {
    for (var kid = null; n && n !== DRAWER.panel; kid = n, n = n.parentNode) {
      if (n.hidden || (/^details$/i.test(n.tagName) && !n.open && !/^summary$/i.test(kid.tagName))) return false;
    }
    return true;
  }

  function drawerStops() {
    return Array.prototype.filter.call(DRAWER.panel.querySelectorAll('button, a[href], input, textarea'), function (n) {
      return !n.disabled && sdShown(n);
    });
  }

  function drawerKey(e) {
    if (!DRAWER.job) return;
    if (e.key === 'Escape') {
      if (DRAWER.session.steer.mode === 'confirm') drawerSteerMode('idle', true);
      else drawerClose();
      return;
    }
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
    var qa = add(panel, el('div', 'sd-qa'));
    qa.hidden = true;
    var link = add(qa, el('a', 'sd-cloud-link'));
    link.setAttribute('target', '_blank');
    link.setAttribute('rel', 'noopener noreferrer');
    var evidence = add(qa, el('details', 'sd-section sd-evidence'));
    evidence.open = true;
    DRAWER.qa = {box: qa, link: link, evidence: evidence};
    var view = add(panel, el('div', 'sd-view'));
    DRAWER.body = add(view, el('div', 'sd-body'));
    DRAWER.body.addEventListener('scroll', function () {
      if (DRAWER.session) drawerFollow(DRAWER.session, drawerAtBottom());
    });
    DRAWER.jump = add(view, el('button', 'sd-jump', 'Jump to live'));
    DRAWER.jump.setAttribute('type', 'button');
    DRAWER.jump.hidden = true;
    DRAWER.jump.addEventListener('click', function () {
      if (!DRAWER.session) return;
      drawerFollow(DRAWER.session, true);
      DRAWER.body.scrollTop = DRAWER.body.scrollHeight;
    });
    drawerSteerMount(panel);
    DRAWER.badge = el('span', 'sd-badge');
    DRAWER.root = root;
    DRAWER.panel = panel;
  }

  function drawerSteerMount(panel) {
    var bar = add(panel, el('div', 'sd-steer'));
    bar.hidden = true;
    var role = add(bar, el('span', 'sd-steer-role', 'Steering reviewer'));
    role.hidden = true;
    var text = add(bar, el('textarea', 'sd-steer-input'));
    text.setAttribute('aria-label', 'Message to the running job');
    text.setAttribute('rows', '3');
    var row = add(bar, el('div', 'sd-steer-row'));
    var send = sdButton(row, 'sd-steer-send', 'Send nudge', drawerNudge);
    send.setAttribute('data-op', 'nudge');
    var pinLabel = add(row, el('label', 'sd-steer-pin'));
    var pin = add(pinLabel, el('input'));
    pin.setAttribute('type', 'checkbox');
    add(pinLabel, el('span', null, 'Pin to PR'));
    var toggle = sdButton(row, 'sd-steer-toggle', 'Pause', function () {
      drawerSteerOp(toggle.getAttribute('data-op'), toggle);
    });
    var stop = sdButton(row, 'sd-steer-stop', 'Stop', function () { drawerSteerMode('confirm', true); });
    var confirm = sdButton(row, 'sd-steer-confirm', 'Confirm stop', function () {
      drawerSteerMode('idle', true);
      drawerSteerOp('stop', confirm);
    });
    var cancel = sdButton(row, 'sd-steer-cancel', 'Cancel', function () { drawerSteerMode('idle', true); });
    var out = add(row, el('span', 'sd-steer-out'));
    out.setAttribute('role', 'status');
    DRAWER.steer = {bar: bar, role: role, text: text, send: send, pin: pin, toggle: toggle, stop: stop,
      confirm: confirm, cancel: cancel, out: out};
  }

  function sdButton(row, cls, label, onClick) {
    var button = add(row, el('button', cls, label));
    button.setAttribute('type', 'button');
    button.addEventListener('click', onClick);
    return button;
  }

  function drawerSteerMode(mode, focus) {
    var steer = DRAWER.steer, confirming = mode === 'confirm';
    DRAWER.session.steer.mode = mode;
    steer.stop.hidden = confirming;
    steer.confirm.hidden = !confirming;
    steer.cancel.hidden = !confirming;
    if (focus) (confirming ? steer.cancel : steer.stop).focus();
  }

  function drawerSteerable() {
    if (drawerQaLane(latest, DRAWER.job)) return false;
    var row = drawerRow(latest, DRAWER.job), state = DRAWER.session.state;
    return !!row && row.stoppable === true && !!GH.login && GH.steer === true && state !== 'ended' && state !== 'gone';
  }

  function drawerSteer() {
    var steer = DRAWER.steer, steerable = drawerSteerable();
    steer.bar.hidden = !steerable;
    if (!steerable) { drawerSteerMode('idle', false); return; }
    var row = drawerRow(latest, DRAWER.job), paused = ((row.telemetry || {}).attention || {}).paused === true;
    steer.role.hidden = row.action !== 'review';
    var github = !!ghRefs(row);
    steer.pin.disabled = !github;
    if (!github) steer.pin.checked = false;
    steer.pin.parentNode.title = github ? '' : 'This ticket has no GitHub issue or PR';
    steer.toggle.textContent = paused ? 'Resume' : 'Pause';
    steer.toggle.setAttribute('data-op', paused ? 'resume' : 'pause');
    steer.toggle.setAttribute('aria-pressed', String(paused));
  }

  function drawerSteerOut(text, tone) {
    DRAWER.steer.out.textContent = text;
    DRAWER.steer.out.className = 'sd-steer-out' + (tone ? ' ' + tone : '');
  }

  function drawerSteerPost(payload, button) {
    var job = DRAWER.job;
    button.disabled = true;
    drawerSteerOut('sending…', null);
    return ghPost('/api/jobs/' + encodeURIComponent(job) + '/steer', payload, true).then(function (res) {
      if (DRAWER.job !== job) return null;
      button.disabled = false;
      if (!res.ok) drawerSteerOut('error: ' + res.error, 'bad');
      return res;
    });
  }

  function drawerPinOut(res) {
    var out = DRAWER.steer.out, d = res.data;
    if (d.pinned === true) {
      add(out, document.createTextNode(' · '));
      if (!ghOut(out, d.pin_url, 'pinned')) add(out, document.createTextNode('pinned'));
    } else if (typeof d.pin_error === 'string') {
      add(out, document.createTextNode(' · pin failed: ' + d.pin_error +
        (typeof d.github_status === 'number' ? ' (github ' + d.github_status + ')' : '')));
      out.className = 'sd-steer-out bad';
    }
    if (d.github_status === 401) ghSession(function (data) { ghSet(data.signed_in, data); });
  }

  function drawerNudge() {
    var steer = DRAWER.steer, text = steer.text.value;
    if (!text.trim()) { drawerSteerOut('error: write a message first', 'bad'); return; }
    var payload = {op: 'nudge', text: text};
    if (steer.pin.checked) payload.pin_to_pr = true;
    drawerSteerPost(payload, steer.send).then(function (res) {
      if (!res || !res.ok) return;
      steer.text.value = '';
      drawerSteerOut('queued', 'ok');
      drawerPinOut(res);
    });
  }

  function drawerSteerOp(op, button) {
    drawerSteerPost({op: op}, button).then(function (res) {
      if (res && res.ok) drawerSteerOut(op + ' queued', 'ok');
    });
  }

  function drawerAtBottom() {
    var b = DRAWER.body;
    return b.scrollHeight - b.scrollTop - b.clientHeight < 8;
  }

  function drawerFollow(s, follow) {
    s.follow = follow;
    DRAWER.jump.hidden = follow;
  }

  function drawerQaHead(lane) {
    var title = el('h2', null, 'QA lane ' + lane.lane_no);
    title.setAttribute('id', 'sd-title');
    title.title = DRAWER.job;
    var kids = [title, DRAWER.badge];
    if (lane.repo && lane.ticket_id) kids.push(el('span', 'sd-qa-ticket', short(lane.repo) + '#' + lane.ticket_id));
    if (lane.runner) kids.push(el('span', 'sd-qa-runner', lane.runner));
    if (lane.state) kids.push(chip(lane.state, qaLaneTone(lane)));
    DRAWER.head.replaceChildren.apply(DRAWER.head, kids);
  }

  function drawerHead(row) {
    var title = el('h2', null, 'job ' + DRAWER.job.slice(0, 8));
    title.setAttribute('id', 'sd-title');
    title.title = DRAWER.job;
    var kids = [title, DRAWER.badge];
    if (row) {
      kids.push(bot(row.recipient));
      var model = modelEffort(row.exposure), attention = (row.telemetry || {}).attention || {};
      if (model) kids.push(el('span', 'model', model));
      if (attention.paused === true) kids.push(el('span', 'sd-badge sd-badge-paused', 'PAUSED'));
      LANES.attention.forEach(function (entry) {
        if (entry[0] !== 'paused' && attention[entry[0]] === true) kids.push(chip(entry[1], entry[2]));
      });
    }
    DRAWER.head.replaceChildren.apply(DRAWER.head, kids);
  }

  function drawerState(s, state) {
    var spec = SD_STATES[state];
    var view = spec.signin ? [state, GH.flow && GH.flow.code, GH.note].join('|') : state;
    if (view === s.view) return;
    s.view = view;
    s.state = state;
    DRAWER.badge.textContent = spec.badge || '';
    DRAWER.badge.hidden = !spec.badge;
    DRAWER.badge.className = 'sd-badge' + (spec.badge ? ' sd-badge-' + state : '');
    if (spec.notice || spec.transcript) drawerFollow(s, true);
    if (spec.notice) {
      DRAWER.body.replaceChildren(el('p', 'sd-notice', spec.notice));
      if (spec.signin) ghAuth(add(DRAWER.body, el('div', 'sd-auth')));
    } else if (spec.transcript) {
      s.browser = sdBrowser(s);
      s.plan = sdSection('sd-plan');
      s.agents = sdSection('sd-agents');
      s.list = el('ol', 'sd-frames');
      s.cards = Object.create(null);
      DRAWER.body.replaceChildren(s.browser.section, s.plan, s.agents, s.list);
    }
    sdBrowserFlag(s);
    drawerSteer();
  }

  function drawerDispose() {
    var s = DRAWER.session;
    if (!s || !s.source) return;
    s.source.close();
    s.source = null;
  }

  function drawerFrame(s, e) {
    var record;
    try { record = JSON.parse(e.data); } catch (err) { return; }
    if (s.thread.push(record) && s.follow) DRAWER.body.scrollTop = DRAWER.body.scrollHeight;
  }

  function drawerConnect(s) {
    var source = new EventSource('/api/jobs/' + encodeURIComponent(s.job) + '/stream');
    s.source = source;
    s.thread = liveThread();
    s.thread.on(function (type, payload, isNew) {
      var view = type === 'row' ? payload.type : type;
      if (sdOwn(SD_RENDER, view)) SD_RENDER[view](s, payload, isNew);
    });
    drawerState(s, 'live');
    var mine = function () { return DRAWER.session === s && s.source === source; };
    source.onmessage = function (e) { if (mine()) drawerFrame(s, e); };
    source.addEventListener('end', function () {
      if (!mine()) return;
      s.thread.push({kind: 'end'});
      drawerDispose();
      drawerState(s, 'ended');
    });
    source.onerror = function () {
      if (!mine() || source.readyState !== EventSource.CLOSED) return;
      drawerDispose();
      drawerState(s, s.thread.highest === null ? 'gone' : 'ended');
    };
  }

  function drawerGate(d) {
    var lane = drawerQaLane(d, DRAWER.job);
    if (lane && sdCloudOnly(lane)) return 'cloud';
    if (!GH.on || !GH.login) return GH.on ? 'signin' : 'readonly';
    if (!d) return 'waiting';
    if (lane) return lane.has_stream === true ? null : 'empty';
    var row = drawerRow(d, DRAWER.job);
    if (row && row.telemetry && row.telemetry.has_stream === true) return null;
    return replayable(drawerVisitJob(d, DRAWER.job)) ? null : 'empty';
  }

  function drawerEvaluate(d) {
    var s = DRAWER.session, gate = drawerGate(d);
    if (gate === 'readonly' || gate === 'signin') drawerDispose();
    else if (!SD_STATES[s.state].gate) return;
    if (gate) drawerState(s, gate);
    else drawerConnect(s);
  }

  function drawerOpen(job) {
    if (!DRAWER.root) drawerMount();
    var switching = !!DRAWER.job;
    drawerDispose();
    if (DRAWER.job !== job) {
      DRAWER.steer.text.value = '';
      DRAWER.steer.pin.checked = false;
      [DRAWER.steer.send, DRAWER.steer.toggle, DRAWER.steer.confirm].forEach(function (b) { b.disabled = false; });
      drawerSteerOut('', null);
    }
    DRAWER.job = job;
    DRAWER.session = {job: job, source: null, state: 'waiting', view: null, thread: null, list: null, follow: true,
      steer: {mode: 'idle'}, evidenceKey: ''};
    drawerSteerMode('idle', false);
    DRAWER.root.setAttribute('data-job', job);
    var lane = drawerQaLane(latest, job);
    if (lane) drawerQaHead(lane);
    else drawerHead(drawerRow(latest, job));
    drawerQaExtras(lane, latest);
    drawerEvaluate(latest);
    if (!switching) {
      DRAWER.inert = Array.prototype.filter.call(document.body.children, function (n) {
        return n !== DRAWER.root && !n.inert;
      });
      DRAWER.inert.forEach(function (n) { n.inert = true; });
      DRAWER.root.hidden = false;
    }
    DRAWER.close.focus();
  }

  function drawerClose() {
    var job = DRAWER.job;
    if (!job) return;
    drawerDispose();
    DRAWER.session = null;
    DRAWER.job = null;
    DRAWER.root.hidden = true;
    DRAWER.inert.forEach(function (n) { n.inert = false; });
    DRAWER.inert = [];
    var trigger = document.querySelector('[data-drawer-job="' + job + '"]');
    if (trigger) trigger.focus();
  }

  function drawerSync(d) {
    if (!DRAWER.job) return;
    var lane = drawerQaLane(d, DRAWER.job);
    var row = lane ? null : drawerRow(d, DRAWER.job);
    var ended = Array.prototype.some.call(DRAWER.head.children, function (n) { return n.classList.contains('sd-ended'); });
    if (lane) drawerQaHead(lane);
    else if (row) drawerHead(row);
    else if (!ended) add(DRAWER.head, chip('ended', 'muted sd-ended'));
    drawerQaExtras(lane, d);
    drawerEvaluate(d);
    sdBrowserFlag(DRAWER.session);
    drawerSteer();
  }

  document.addEventListener('click', function (e) {
    var trigger = e.target.closest('button[data-drawer-job]');
    if (trigger) drawerOpen(trigger.getAttribute('data-drawer-job'));
  });
  window.addEventListener('keydown', function (e) {
    if (DRAWER.root && !DRAWER.root.contains(e.target)) drawerShield(e);
  }, true);
