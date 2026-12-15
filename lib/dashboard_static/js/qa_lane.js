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

  var QL_PHONE = window.matchMedia ? window.matchMedia('(max-width:480px)') : null;
  var QL_STRIPS = {running: ['scan', '#a9b1d6'], launching: ['spin3', '#7dcfff'], reported: ['static', '#9ece6a'],
                   dropped: ['static', '#f7768e'], 'timed-out': ['static', '#f7768e'], gap: ['static', '#ff9e64']};
  var QL_STATE_TONES = {running: 'ok', launching: 'ok', reported: 'muted', cancelled: 'muted'};
  function qaLaneStrip(lane) {
    var look = sdOwn(QL_STRIPS, lane.state) ? QL_STRIPS[lane.state] : ['static', '#8b93b8'];
    var still = !qaLaneLive(lane), box = el('div', 'ql-strip');
    box.setAttribute('aria-hidden', 'true');
    add(box, PX.strip('qa-lane-' + lane.lane_no, {effect: look[0], tint: look[1], still: still,
                                                  done: lane.state === 'reported', seed: 4, height: 14}));
    return box;
  }
  function qaLaneResult(s, kind, results) {
    return results[s.id] || (kind === 'head' ? s.result : s.base_result);
  }
  function qaLaneMark(s, v) {
    var phase = v.phases[s.id], result = qaLaneResult(s, v.lane.kind, v.results);
    if (phase === 'start') return ['running', 'accent'];
    if (result) return [QA_WORDS[result] || result, SCENARIO_TONES[result] || 'muted'];
    return phase === 'end' ? ['done', 'ok'] : ['waiting', 'ql-wait'];
  }
  function qaLaneDone(v) {
    return v.rows.filter(function (s) { return ['running', 'waiting'].indexOf(qaLaneMark(s, v)[0]) < 0; }).length;
  }
  function qaLaneHeader(v) {
    var lane = v.lane, live = qaLaneLive(lane), head = qaPanel('ql-head ql-head-replay');
    add(head, qaLaneStrip(lane));
    var body = add(head, el('div', 'ql-head-body')), main = add(body, el('div', 'ql-head-main'));
    var top = add(main, el('div', 'ql-top'));
    add(top, chip('qa'));
    if (lane.commit_short) add(top, el('span', 'ql-commit', lane.kind + ' ' + lane.commit_short));
    add(top, el('span', 'ql-state ' + (QL_STATE_TONES[lane.state] || qaLaneTone(lane)), (lane.state || '').toUpperCase()));
    var elapsed = typeof lane.elapsed_seconds === 'number' ? dur(lane.elapsed_seconds) : null;
    var facts = [lane.runner, elapsed && elapsed + ' in'].filter(Boolean);
    if (facts.length) add(top, el('span', null, facts.join(' · ')));
    var current = v.rows.find(function (s) { return s.id === v.current; });
    var title = add(main, el('h2', 'ql-heading'));
    if (current) {
      add(title, el('span', 'ql-scen-id', current.id));
      add(title, el('span', null, current.pass_test || current.criterion || current.id));
    } else add(title, el('span', null, live ? 'Starting the lane' : 'No scenario ran in this lane'));
    if (v.browserError) add(title, chip('browser error', 'bad'));
    var right = add(body, el('div', 'ql-head-right')), times = add(right, el('div', 'ql-times'));
    if (elapsed) {
      var spent = add(times, el('span'));
      add(spent, el('b', null, elapsed));
      add(spent, document.createTextNode(v.budget ? ' of ' + dur(v.budget) : live ? ' in' : ''));
    }
    if (live && v.lastTs !== null) {
      var last = add(times, el('span', null, 'last event '));
      add(last, el('b', null, dur(Math.max(0, Math.round(Date.now() / 1000 - v.lastTs))) + ' ago'));
    }
    if (v.rows.length) {
      var bar = add(right, el('div', 'ql-bar'));
      bar.setAttribute('aria-hidden', 'true');
      v.rows.forEach(function (s) { add(bar, el('span', qaLaneMark(s, v)[1])); });
    }
    if (live && v.rows.length) {
      var at = current ? v.rows.indexOf(current) + 1 : Math.min(qaLaneDone(v) + 1, v.rows.length);
      add(right, el('span', null, 'scenario ' + at + ' of ' + v.rows.length + ' · verdicts arrive when it reports'));
    }
    return head;
  }
  function qaLanePanelHead(panel, text) {
    var h = add(panel, el('h2', 'qa-h ql-panel-h')), label = add(h, el('span'));
    add(label, el('span', 'ql-sq')).setAttribute('aria-hidden', 'true');
    add(label, document.createTextNode(text));
    return h;
  }
  function qaLanePlan(v, browser) {
    var list = el('ol', 'ql-plan');
    v.rows.forEach(function (s) {
      var row = add(list, el('li')), mark = qaLaneMark(s, v);
      var dot = add(row, el('span', 'ql-mark ' + mark[1]));
      dot.setAttribute('role', 'img');
      dot.setAttribute('aria-label', mark[0]);
      dot.title = mark[0];
      if (v.phases[s.id] === 'start') row.setAttribute('aria-current', 'step');
      if (browser && browser.marks.has(s.id)) ghButton(row, s.id, function () { browser.jump(s.id); }, 'qa-id ql-jump');
      else add(row, el('span', 'qa-id', s.id));
      add(row, el('span', null, s.pass_test));
    });
    return list;
  }
  function qaLaneUnavailable(lane) {
    var box = qaPanel();
    add(box, el('p', 'rv-notice', ['No stream for lane ' + lane.lane_no, lane.state, lane.reason].filter(Boolean).join(' · ')));
    var url = qpHttps(lane.agent_url);
    if (url) add(box, qaLaneSession('qa-offer', url));
    return box;
  }
  function qaLaneSession(cls, url) {
    var out = link(cls, url);
    out.setAttribute('target', '_blank');
    out.setAttribute('rel', 'noopener noreferrer');
    out.textContent = 'Open cloud session ↗';
    return out;
  }
  function qaLaneImage(box, job, frame, alt) {
    var img = el('img');
    img.setAttribute('alt', alt);
    img.addEventListener('error', function () {
      if (img.parentNode === box) box.textContent = 'frame expired';
    });
    box.replaceChildren(img);
    img.src = '/api/jobs/' + job + '/browser/frames/' + encodeURIComponent(frame.frame_id) + '.jpg';
  }
  function qaLaneBrowser(job, panel) {
    var view = {shots: [], at: -1, live: true}, thumbs = [], marks = new Map();
    var tones = {navigation: 'ok', click: 'accent', error: 'bad', scenario: 'warn'};
    var screen = add(panel, el('div', 'ql-screen'));
    var bar = add(screen, el('div', 'ql-address')), stage = add(screen, el('div', 'ql-stage'));
    var controls = add(screen, el('div', 'ql-controls'));
    var prev = ghButton(controls, '◀ key', function () { seek(sdBrowserKey(view, -1), false); }, 'ql-btn');
    var track = add(controls, el('div', 'ql-track')), scrub = add(track, el('input'));
    scrub.setAttribute('type', 'range');
    scrub.setAttribute('min', '0');
    scrub.setAttribute('aria-label', 'Browser timeline');
    scrub.addEventListener('input', function () { seek(Number(scrub.value), false); });
    var ticks = add(track, el('div', 'ql-ticks'));
    ticks.setAttribute('aria-hidden', 'true');
    var next = ghButton(controls, 'key ▶', function () { seek(sdBrowserKey(view, 1), false); }, 'ql-btn');
    var legend = add(panel, el('div', 'ql-legend'));
    Object.keys(tones).forEach(function (kind) {
      var item = add(legend, el('span'));
      add(item, el('span', tones[kind], '■ '));
      add(item, el('span', null, kind === 'navigation' ? 'page load' : kind));
    });
    var mode = ghButton(legend, 'LIVE', function () {
      seek(view.live ? view.at : view.shots.length - 1, !view.live);
    }, 'ql-btn');
    var strip = add(panel, el('div', 'ql-shots')), stripEnd = true;
    strip.addEventListener('scroll', function () {
      stripEnd = strip.scrollWidth - strip.scrollLeft - strip.clientWidth < 2;
    });
    if (typeof ResizeObserver === 'function') new ResizeObserver(keepShot).observe(strip);

    function keepShot() {
      if (stripEnd) strip.scrollLeft = strip.scrollWidth;
      var thumb = thumbs[view.at];
      if (!thumb) return;
      var box = strip.getBoundingClientRect(), shot = thumb.getBoundingClientRect();
      if (shot.left < box.left) strip.scrollLeft -= box.left - shot.left;
      else if (shot.right > box.right) strip.scrollLeft += shot.right - box.right;
    }

    function seek(index, live) {
      var frame = view.shots[index];
      if (index !== view.at) {
        if (thumbs[view.at]) thumbs[view.at].removeAttribute('aria-current');
        view.at = index;
        if (thumbs[index]) thumbs[index].setAttribute('aria-current', 'true');
        var kind = sdBrowserTickKind(frame.action);
        bar.replaceChildren(el('span', 'ql-url', frame.url), el('span', tones[kind], frame.action),
          el('span', 'muted', rvClock(frame.ts)));
        if (kind === 'error' && frame.detail) add(bar, el('span', 'ql-detail bad', frame.detail));
        qaLaneImage(stage, job, frame, 'Browser frame');
      }
      view.live = live;
      scrub.value = String(index);
      prev.disabled = sdBrowserKey(view, -1) < 0;
      next.disabled = sdBrowserKey(view, 1) < 0;
      mode.textContent = live ? 'LIVE' : 'Scrubbing';
      mode.setAttribute('aria-pressed', String(!live));
      if (live && thumbs[index]) strip.scrollLeft = strip.scrollWidth;
    }
    function tick(index, kind, label) {
      var mark = add(ticks, el('span', tones[kind] || 'muted'));
      mark.style.setProperty('--index', index);
      mark.title = label;
      if (kind === 'scenario') mark.classList.add('ql-scenario');
    }
    function show(frame, scenario) {
      var index = view.shots.push(frame) - 1;
      scrub.setAttribute('max', String(index));
      scrub.disabled = index === 0;
      ticks.style.setProperty('--last', Math.max(index, 1));
      if (scenario) {
        tick(index, 'scenario', scenario);
        if (!marks.has(scenario)) marks.set(scenario, index);
      }
      if (frame.key_moment) {
        var kind = sdBrowserTickKind(frame.action);
        tick(index, kind, frame.action);
        var thumb = ghButton(strip, '', function () { seek(index, false); }, 'ql-shot');
        thumbs[index] = thumb;
        qaLaneImage(add(thumb, el('span', 'ql-preview')), job, frame, '');
        add(thumb, el('span', null, rvClock(frame.ts) + ' '));
        add(thumb, el('span', tones[kind], frame.action));
      }
      seek(view.live ? index : view.at, view.live);
    }
    return {show: show, marks: marks, jump: function (id) { seek(marks.get(id), false); }};
  }
  function qaLaneWordsEnd(log, area) {
    if (area === log) return log.scrollHeight - log.scrollTop - log.clientHeight;
    return log.getBoundingClientRect().bottom - area.getBoundingClientRect().bottom;
  }
  function qaLaneReplay(host, job, transcript, budget) {
    var thread = liveThread(), browser, marker, tools = Object.create(null);
    var v = {lane: null, rows: [], current: null, phases: Object.create(null), results: Object.create(null),
             browserError: false, lastTs: null, budget: null};
    var head = el('div'), cols = el('div', 'ql-layout ql-replay'), side = add(cols, el('div', 'qa-left'));
    var words = add(side, qaPanel()), plan = add(side, qaPanel());
    add(qaLanePanelHead(words, 'In its own words'), link('ql-transcript', transcript)).textContent = 'full transcript';
    var log = add(words, el('div', 'ql-words')), now = add(words, el('div', 'ql-now'));
    var planSub = add(qaLanePanelHead(plan, 'Plan'), el('span', 'ql-sub'));
    var steps = add(plan, el('div')), follow = true;

    function wordsArea() {
      return QL_PHONE && QL_PHONE.matches ? cols : log;
    }
    function atWordsEnd(node) {
      if (wordsArea() === node) follow = qaLaneWordsEnd(log, node) < 8;
    }
    function followWords() {
      var area = wordsArea();
      if (follow) area.scrollTop += Math.max(0, qaLaneWordsEnd(log, area));
    }
    [log, cols].forEach(function (node) {
      node.addEventListener('scroll', function () { atWordsEnd(node); });
    });
    if (QL_PHONE) QL_PHONE.addEventListener('change', followWords);

    function paint() {
      v.budget = budget();
      head.replaceChildren(qaLaneHeader(v));
      planSub.textContent = qaLaneDone(v) + ' of ' + v.rows.length + ' done';
      steps.replaceChildren(qaLanePlan(v, browser));
      paintNow();
      PX.bind();
    }
    function paintNow() {
      now.replaceChildren();
      now.hidden = !source || !qaLaneLive(v.lane);
      if (now.hidden) return;
      var open = Object.keys(tools).map(function (seq) { return tools[seq]; }).pop();
      add(now, el('span', 'ql-now-sq')).setAttribute('aria-hidden', 'true');
      var doing = open ? open.title : v.phases[v.current] === 'start' ? v.current : null;
      add(now, el('b', null, doing ? doing + ' · running' : 'starting the lane'));
      if (open && open.detail) add(now, el('span', null, open.detail));
    }
    function close() {
      if (source) source.close();
      source = null;
      paintNow();
    }
    host.replaceChildren(head, cols);
    thread.on(function (type, row) {
      if (type === 'side' && row.kind === 'scenario') {
        v.current = row.id;
        v.phases[row.id] = row.phase;
        if (row.phase === 'end' && row.result) v.results[row.id] = row.result;
        marker = row.phase === 'start' ? row.id : null;
        paint();
      } else if (type === 'side' && row.kind === 'browser') {
        if (!browser) browser = qaLaneBrowser(job, cols.insertBefore(qaPanel('ql-browser'), side));
        browser.show(row, marker);
        var error = sdBrowserTickKind(row.action) === 'error', marked = marker;
        marker = null;
        if (v.browserError !== error || marked) {
          v.browserError = error;
          paint();
        }
      } else if (type === 'row' && row.type === 'say') {
        atWordsEnd(wordsArea());
        add(log, el('p', 'rv-say', row.record.text));
        followWords();
      } else if (type === 'row' && row.type === 'tool') {
        if (row.status === 'running' && row.end_ts === null) tools[row.seq] = row;
        else delete tools[row.seq];
        paintNow();
      }
    });
    var source = new EventSource('/api/jobs/' + job + '/stream');
    source.onmessage = function (event) {
      if (!source) return;
      var record;
      try { record = JSON.parse(event.data); } catch (err) { return; }
      if (typeof record.ts === 'number' && isFinite(record.ts) && !(record.ts <= v.lastTs)) v.lastTs = record.ts;
      thread.push(record);
    };
    source.addEventListener('end', close);
    source.onerror = function () {
      if (!source || source.readyState !== EventSource.CLOSED) return;
      close();
      if (thread.highest === null) log.textContent = SD_NO_STREAM;
    };
    return {
      job: job, feed: 'replay',
      close: function () {
        close();
        if (QL_PHONE) QL_PHONE.removeEventListener('change', followWords);
      },
      update: function (next, rows) {
        v.lane = next;
        v.rows = qaLaneCheckpointRows(next, rows);
        paint();
      }
    };
  }
  function qaLaneTabs(detail, sel, address) {
    var row = el('nav', 'ql-lanes'), run = '#t=' + encodeURIComponent(address) + '&qa=' + sel.id;
    row.setAttribute('aria-label', 'Lanes in this QA run');
    add(row, link('ql-verdicts', run)).textContent = 'qa ' + detail.round + ' verdicts';
    (detail.lanes || []).forEach(function (lane) {
      var tab = add(row, link('ql-tab', run + '&lane=' + lane.lane_no));
      if (lane.lane_no === sel.lane) {
        tab.setAttribute('aria-current', 'page');
        var tone = qaLaneLive(lane) || lane.state === 'reported' ? 'ok' : qaLaneTone(lane);
        add(tab, el('span', 'ql-dot ' + tone)).setAttribute('aria-hidden', 'true');
      }
      add(tab, document.createTextNode(['lane ' + lane.lane_no, QA_KINDS[lane.kind] || lane.kind, lane.state].join(' · ')));
    });
    return row;
  }
  function qaCrumbs(address, runId, round, lanes, laneNo) {
    var row = el('nav', 'ql-crumbs'), run = '#t=' + encodeURIComponent(address) + '&qa=' + runId, here;
    row.setAttribute('aria-label', laneNo == null ? 'Where this run is' : 'Where this lane is');
    add(row, link(null, '#t=' + encodeURIComponent(address))).textContent = address.split('/').pop();
    add(row, document.createTextNode(' · '));
    here = add(row, link(null, run));
    here.textContent = 'qa ' + round;
    if (laneNo != null) {
      var at = lanes.findIndex(function (lane) { return lane.lane_no === laneNo; });
      add(row, document.createTextNode(' · '));
      here = add(row, link(null, run + '&lane=' + laneNo));
      here.textContent = at < 0 ? 'lane ' + laneNo : 'lane ' + (at + 1) + ' of ' + lanes.length;
    }
    here.setAttribute('aria-current', 'page');
    return row;
  }
  function qaLaneWatch(view, host, sel, address, budget) {
    var active = true, timer, replay, tabs = el('div'), body = el('div');
    function reset() {
      if (replay) replay.close();
      replay = null;
    }
    function start() {
      host.replaceChildren(tabs, body);
      body.replaceChildren(el('p', 'qa-body', 'Loading this lane…'));
      load();
    }
    function load() {
      ghGet('/api/qa/runs/' + sel.id).then(function (res) {
        if (!active) return;
        if (!res.ok) {
          if (replay && (res.status === 0 || res.status >= 500)) {
            timer = setTimeout(load, QA_REREAD_MS);
            return;
          }
          reset();
          var box = qaPanel();
          add(box, el('p', 'rv-notice', "Could not load this run's detail."));
          add(box, el('button', 'qa-retry', 'Try again')).addEventListener('click', start);
          body.replaceChildren(box);
          return;
        }
        var prevHead = view.detail && qaHead(view.detail);
        view.detail = res.data;
        view.address = address;
        if (prevHead !== qaHead(res.data) && latest) render(latest);
        if (res.data.state !== 'reported') timer = setTimeout(load, QA_REREAD_MS);
        tabs.replaceChildren(qaLaneTabs(res.data, sel, address),
                             qaCrumbs(address, sel.id, res.data.round, res.data.lanes || [], sel.lane));
        var lane = qpLane(res.data, sel.lane);
        var job = lane && lane.has_stream && fullJobId(lane.lane) || null;
        var feed = lane && lane.feed === 'checkpoints' ? 'checkpoints' : 'replay';
        if (replay && (replay.job !== job || replay.feed !== feed)) reset();
        if (!job && (feed === 'replay' || !qaLaneLive(lane))) {
          reset();
          body.replaceChildren(lane ? qaLaneUnavailable(lane) : el('p', 'qa-body', 'Lane unavailable.'));
          return;
        }
        var run = '#t=' + encodeURIComponent(address) + '&qa=' + sel.id;
        var transcript = run + '&lane=' + sel.lane + '&job=' + job;
        if (!replay) replay = feed === 'checkpoints' ? qaLaneCheckpoints(body, job, run) :
          qaLaneReplay(body, job, transcript, budget);
        replay.update(lane, res.data.scenarios || []);
      });
    }
    start();
    return function () {
      active = false;
      clearTimeout(timer);
      reset();
    };
  }
  var QA_LANE = {
    mount: function (host, sel) { this.host = host; this.sel = sel; this.detail = null; this.address = null; },
    update: function (ctx) {
      var found = ctx.found, self = this;
      this.budget = found.kind === 'running' && found.row.action === 'qa' ? found.row.timeout_seconds : null;
      if (GH.login && GH.qaDetail && GH.replay) {
        if (!this.stop) this.stop = qaLaneWatch(this, this.host, this.sel, found.address, function () { return self.budget; });
        return;
      }
      this.dispose();
      var box = qaPanel(), signin = GH.on && !GH.login;
      var notice = GH.login ? 'Read-only view. This dashboard does not serve QA lane replay.' :
        signin ? 'Sign in to watch this lane.' : SD_STATES.readonly.notice;
      add(box, el('p', 'rv-notice', notice));
      if (signin) {
        var auth = add(box, el('div', 'rv-auth ql-auth'));
        ghAuth(auth);
        Array.prototype.forEach.call(auth.children, function (n) {
          if (n.tagName.toLowerCase() === 'button') n.setAttribute('class', 'qa-act');
        });
      }
      this.host.replaceChildren(box);
    },
    dispose: function () {
      if (this.stop) this.stop();
      this.stop = null;
      this.detail = null;
      this.address = null;
    },
    unmount: function () {
      this.dispose();
      this.host.replaceChildren();
      this.host = null;
    }
  };
  tkRegister('lane', QA_LANE);
