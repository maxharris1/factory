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
  var QL_STRIPS = {running: ['scan', '#a9b1d6'], launching: ['spin3', '#7dcfff'], reported: ['static', '#8b93b8'],
                   dropped: ['static', '#f7768e'], 'timed-out': ['static', '#f7768e'], gap: ['static', '#ff9e64']};
  var QL_STATE_TONES = {running: 'ok', launching: 'ok', reported: 'muted', cancelled: 'muted'};
  function qaLaneStrip(lane) {
    var look = sdOwn(QL_STRIPS, lane.state) ? QL_STRIPS[lane.state] : ['static', '#8b93b8'];
    var still = !qaLaneLive(lane), box = el('div', 'ql-strip');
    box.setAttribute('aria-hidden', 'true');
    add(box, PX.strip('qa-lane-' + lane.lane_no, {effect: look[0], tint: look[1], still: still,
                                                  seed: 4, height: 14}));
    return box;
  }
  function qaLaneResult(s, lane, results) {
    if (results[s.id] || lane.state !== 'reported') return results[s.id];
    return lane.kind === 'head' ? s.result : s.base_result;
  }
  function qaLaneMark(s, v) {
    var phase = v.phases[s.id], result = qaLaneResult(s, v.lane, v.results);
    if (phase === 'start') return ['running', 'accent'];
    if (result) return [QA_WORDS[result] || result, SCENARIO_TONES[result] || 'muted'];
    return phase === 'end' ? ['done', 'muted'] : ['waiting', 'ql-wait'];
  }
  function qaLaneDone(v) {
    return v.rows.filter(function (s) { return ['running', 'waiting'].indexOf(qaLaneMark(s, v)[0]) < 0; }).length;
  }
  function qaLaneHeader(v) {
    var lane = v.lane, live = qaLaneLive(lane), head = qaPanel('ql-head ql-head-replay');
    add(head, qaLaneStrip(lane));
    var body = add(head, el('div', 'ql-head-body')), main = add(body, el('div', 'ql-head-main'));
    var elapsed = qaLaneFacts(main, lane, v.playback);
    var current = v.rows.find(function (s) { return s.id === v.current; });
    var title = add(main, el('h2', 'ql-heading'));
    if (current) {
      add(title, el('span', 'ql-scen-id', current.id));
      add(title, el('span', null, current.pass_test || current.criterion || current.id));
    } else add(title, el('span', null, live ? 'No scenario observed yet' : 'No scenario observed in playback'));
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
    if (live && current) {
      var at = v.rows.indexOf(current) + 1;
      add(right, el('span', null, 'scenario ' + at + ' of ' + v.rows.length + ' · verdicts arrive when it reports'));
    }
    qaLaneSessions(body, lane);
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
  function qaLaneFacts(main, lane, playback) {
    var top = add(main, el('div', 'ql-top'));
    // Reporting confirms delivery. Only the run verdict establishes a pass.
    var verdict = playback.verdict;
    add(top, verdict ? chip('QA ' + verdict, qaTone({result: verdict})) : chip('qa'));
    if (lane.commit_short) add(top, el('span', 'ql-commit', lane.kind + ' ' + lane.commit_short));
    add(top, el('span', 'ql-state ' + (QL_STATE_TONES[lane.state] || qaLaneTone(lane)), (lane.state || '').toUpperCase()));
    var elapsed = typeof lane.elapsed_seconds === 'number' ? dur(lane.elapsed_seconds) : null;
    var facts = [lane.runner, elapsed && elapsed + ' in', lane.reason].filter(Boolean);
    if (facts.length) add(top, el('span', null, facts.join(' · ')));
    if (playback.state === 'live') return elapsed;
    var notice = add(main, el('div', 'ql-top'));
    if (playback.state === 'failed') {
      add(notice, chip('Playback problem', 'bad'));
      add(notice, el('span', null, 'The lane stream could not be read.'));
    } else {
      var messages = {
        off: 'Playback is not available on this dashboard. Showing what the run detail reports.',
        connecting: 'Waiting for the lane stream.',
        none: qaLaneLive(lane) ? 'No lane stream yet.' : 'No lane stream available.'
      };
      add(notice, el('span', null, messages[playback.state]));
    }
    if (!playback.inRun) add(notice, link('qa-offer', playback.run)).textContent = 'Back to qa ' + playback.round;
    return elapsed;
  }
  function qaLaneSession(cls, url) {
    var out = link(cls, url);
    out.setAttribute('target', '_blank');
    out.setAttribute('rel', 'noopener noreferrer');
    out.textContent = 'Open cloud session ↗';
    return out;
  }
  function qaLaneSessions(body, lane) {
    var url = qpHttps(lane.agent_url);
    if (!url) return;
    add(body, qaLaneSession('qc-out', url));
    add(body, qaLaneSession('qc-open', url));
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
  function qaLaneReplay(host, playback, transcript, budget) {
    var thread = liveThread(), browser, marker, tools = Object.create(null);
    var v = {playback: playback, lane: null, rows: [], current: null, phases: Object.create(null), results: Object.create(null),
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
    function followLive() {
      if (playback.source) followWords();
    }
    if (QL_PHONE) QL_PHONE.addEventListener('change', followLive);

    function paint() {
      v.budget = budget();
      head.replaceChildren(qaLaneHeader(v));
      if (playback.state === 'failed') log.textContent = SD_NO_STREAM;
      var done = qaLaneDone(v);
      planSub.textContent = done || v.current ? done + ' of ' + v.rows.length + ' done' : '';
      steps.replaceChildren(qaLanePlan(v, browser));
      paintNow();
      PX.bind();
    }
    function paintNow() {
      now.replaceChildren();
      var open = Object.keys(tools).map(function (seq) { return tools[seq]; }).pop();
      var doing = open ? open.title : v.phases[v.current] === 'start' ? v.current : null;
      now.hidden = !playback.source || !qaLaneLive(v.lane) || !doing;
      if (now.hidden) return;
      add(now, el('span', 'ql-now-sq')).setAttribute('aria-hidden', 'true');
      add(now, el('b', null, doing + ' · running'));
      if (open && open.detail) add(now, el('span', null, open.detail));
    }
    host.replaceChildren(head, cols);
    thread.on(function (type, row) {
      if (type === 'side' && row.kind === 'scenario') {
        var id = qaLaneCheckpointId(row.id), start = row.phase === 'start';
        if (start || v.phases[v.current] !== 'start') v.current = id;
        v.phases[id] = row.phase;
        if (row.phase === 'end' && row.result) v.results[id] = row.result;
        if (start) marker = id;
        else if (marker === id) marker = null;
        paint();
      } else if (type === 'side' && row.kind === 'browser') {
        if (!browser) browser = qaLaneBrowser(playback.job, cols.insertBefore(qaPanel('ql-browser'), side));
        var marked = row.scenario ? qaLaneCheckpointId(row.scenario) : marker;
        browser.show(row, marked);
        var error = sdBrowserTickKind(row.action) === 'error';
        if (marker === marked) marker = null;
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
    qaLaneStream(playback, thread, paint, function (record) {
      if (typeof record.ts === 'number' && isFinite(record.ts) && !(record.ts <= v.lastTs)) v.lastTs = record.ts;
    });
    return {
      close: function () {
        if (QL_PHONE) QL_PHONE.removeEventListener('change', followLive);
      },
      update: function (next, rows) {
        v.lane = next;
        v.rows = qaLaneCheckpointRows(next, rows);
        paint();
      }
    };
  }
  function qaLatestLanes(detail) {
    var latest = [], at = Object.create(null);
    (detail.lanes || []).forEach(function (lane) {
      var key = lane.slice == null ? 'lane ' + lane.lane_no : 'slice ' + lane.slice;
      if (!(key in at)) at[key] = latest.push(lane) - 1;
      else if (!((latest[at[key]].attempt || 0) > (lane.attempt || 0))) latest[at[key]] = lane;
    });
    return latest;
  }
  function qaLaneByNo(detail, no) {
    return qaLatestLanes(detail).find(function (lane) { return lane.lane_no === no; }) || null;
  }
  function qaLaneTabs(detail, sel, address, onPick) {
    var row = el('nav', 'ql-lanes'), run = '#t=' + encodeURIComponent(address) + '&qa=' + sel.id;
    row.setAttribute('aria-label', 'Lanes in this QA run');
    if (!onPick) add(row, link('ql-verdicts', run)).textContent = 'qa ' + detail.round + ' verdicts';
    qaLatestLanes(detail).forEach(function (lane) {
      var tab = add(row, link('ql-tab', run + '&lane=' + lane.lane_no));
      if (onPick) {
        tab.addEventListener('click', function (ev) {
          ev.preventDefault();
          onPick(lane.lane_no);
        });
      }
      if (lane.lane_no === sel.lane) {
        tab.setAttribute('aria-current', 'page');
        var tone = qaLaneLive(lane) ? 'ok' : qaLaneTone(lane);
        add(tab, el('span', 'ql-dot ' + tone)).setAttribute('aria-hidden', 'true');
      }
      add(tab, document.createTextNode(['lane ' + lane.lane_no, QA_KINDS[lane.kind] || lane.kind, lane.state].join(' · ')));
    });
    return row;
  }
  var QL_ROUNDS = {};
  function qaRunChooser(bar, runs, runId) {
    var picker = details(bar, 'ql-runs-' + runId, 'runs · ' + runs.length, 'ql-runs');
    var list = add(picker, el('nav', 'ql-run-list'));
    list.setAttribute('aria-label', 'QA runs');
    list.addEventListener('click', function () { picker.open = false; });
    runs.forEach(function (r) {
      var a = add(list, link(null, r.href)), round = QL_ROUNDS[r.id];
      if (r.id === runId) a.setAttribute('aria-current', 'page');
      add(a, el('span', 'ql-dot ' + r.tone)).setAttribute('aria-hidden', 'true');
      add(a, document.createTextNode(r.label || 'qa' + (round ? ' ' + round : '') + ' · live'));
    });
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
    QL_ROUNDS[runId] = round;
    var runs = BAND_RUNS[address];
    if (!runs || runs.length < 2) return row;
    var bar = el('div', 'ql-run-nav');
    add(bar, row);
    qaRunChooser(bar, runs, runId);
    return bar;
  }
  function qaLaneStream(playback, thread, paint, onRecord) {
    var source = new EventSource('/api/jobs/' + playback.job + '/stream');
    playback.source = source;
    source.onmessage = function (event) {
      if (!playback.source) return;
      var record;
      try { record = JSON.parse(event.data); } catch (err) { return; }
      if (onRecord) onRecord(record);
      thread.push(record);
      if (playback.state === 'connecting' && thread.highest !== null) {
        playback.state = 'live';
        paint();
      }
    };
    function ended(event) {
      if (!playback.source) return;
      source.close();
      playback.source = null;
      if (thread.highest === null) playback.state = event.type === 'error' ? 'failed' : 'none';
      paint();
    }
    source.addEventListener('end', ended);
    source.onerror = function (event) {
      if (source.readyState !== EventSource.CLOSED) return;
      ghStreamClosed(function () { return playback.source === source; }, function () { ended(event); });
    };
  }
  function qaLaneReset(state) {
    if (!state.replay) return;
    if (state.playback.source) state.playback.source.close();
    state.playback.source = null;
    state.replay.close();
    state.replay = null;
  }
  function qaLaneSync(state, host, detail, lane, opts) {
    var job = opts.canReplay && lane.has_stream && fullJobId(lane.lane) || null;
    var feed = !job || lane.feed === 'checkpoints' ? 'checkpoints' : 'replay', was = state.playback;
    if (state.replay && (was.lane !== lane.lane_no || was.job !== job || was.feed !== feed || was.state === 'failed')) {
      qaLaneReset(state);
    }
    if (!state.replay) {
      state.playback = {run: opts.run, round: detail.round, lane: lane.lane_no, job: job, feed: feed, inRun: !!opts.inRun,
                        state: !opts.canReplay ? 'off' : job ? 'connecting' : 'none'};
      var transcript = opts.run + '&lane=' + lane.lane_no + '&job=' + job;
      state.replay = feed === 'checkpoints' ? qaLaneCheckpoints(host, state.playback) :
        qaLaneReplay(host, state.playback, transcript, opts.budget);
    }
    state.playback.verdict = detail.state === 'reported' &&
      ['PASS', 'PARTIAL', 'FAIL', 'BLOCKED'].indexOf(detail.verdict) >= 0 ? detail.verdict : null;
    state.replay.update(lane, detail.scenarios || []);
  }
  function qaLaneWatch(view, host, sel, address, budget, canReplay) {
    var run = '#t=' + encodeURIComponent(address) + '&qa=' + sel.id;
    var active = true, timer, state = {}, tabs = el('div'), body = el('div');
    function start() {
      host.replaceChildren(tabs, body);
      body.replaceChildren(el('p', 'qa-body', 'Loading this lane…'));
      load();
    }
    function load() {
      ghGet('/api/qa/runs/' + sel.id).then(function (res) {
        if (!active) return;
        if (!res.ok) {
          if (state.replay && (res.status === 0 || res.status >= 500)) {
            timer = setTimeout(load, QA_REREAD_MS);
            return;
          }
          qaLaneReset(state);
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
                             qaCrumbs(address, sel.id, res.data.round, qaLatestLanes(res.data), sel.lane));
        var lane = qpLane(res.data, sel.lane);
        if (!lane) {
          qaLaneReset(state);
          body.replaceChildren(el('p', 'qa-body', 'Lane unavailable.'));
          return;
        }
        qaLaneSync(state, body, res.data, lane, {run: run, canReplay: canReplay, budget: budget});
      });
    }
    start();
    return function () {
      active = false;
      clearTimeout(timer);
      qaLaneReset(state);
    };
  }
  var QA_LANE = {
    mount: function (host, sel) { this.host = host; this.sel = sel; this.detail = null; this.address = null; },
    update: function (ctx) {
      var found = ctx.found, self = this;
      this.budget = found.kind === 'running' && found.row.action === 'qa' ? found.row.timeout_seconds : null;
      if (GH.login && GH.qaDetail) {
        if (!this.stop) {
          this.stop = qaLaneWatch(this, this.host, this.sel, found.address, function () { return self.budget; }, GH.replay);
        }
        return;
      }
      this.dispose();
      var box = qaPanel(), signin = GH.on && !GH.login;
      var notice = GH.login ? 'Read-only view. This dashboard does not serve QA lane replay.' :
        signin ? 'Sign in to watch this lane.' : SD_STATES.readonly.notice;
      add(box, el('p', 'rv-notice', notice));
      if (signin) {
        rvAuth(add(box, el('div', 'rv-auth')));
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
