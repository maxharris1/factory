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
  function qaLaneHeader(lane, current, browserError) {
    var head = qaPanel('ql-head'), top = add(head, el('div', 'qa-top'));
    add(top, chip('qa'));
    add(top, el('span', null, 'lane ' + lane.lane_no));
    if (lane.commit_short) add(top, el('span', null, lane.kind + ' ' + lane.commit_short));
    add(top, chip((lane.state || '').toUpperCase(), qaLaneTone(lane)));
    if (browserError) add(top, chip('browser error', 'bad'));
    var facts = [lane.runner];
    if (typeof lane.elapsed_seconds === 'number') facts.push(dur(lane.elapsed_seconds));
    add(top, el('span', 'qa-facts', facts.join(' · ')));
    if (current) {
      var title = add(head, el('h2', 'qa-says', [current.id, current.criterion].filter(Boolean).join(' · ')));
      if (current.pass_test) add(title, el('span', 'ql-pass', 'Passes when ' + current.pass_test));
    }
    return head;
  }
  function qaLanePlan(scenarios, phases, kind, browser) {
    var list = el('ol', 'ql-plan');
    scenarios.forEach(function (s) {
      var row = add(list, el('li')), phase = phases[s.id];
      var result = kind === 'head' ? s.result : s.base_result;
      var state = phase === 'start' ? 'running' : QA_WORDS[result] || (phase === 'end' ? 'done' : 'waiting');
      var tone = phase === 'start' ? 'accent' : SCENARIO_TONES[result] || (phase === 'end' ? 'ok' : 'muted');
      var mark = add(row, el('span', 'ql-mark ' + tone));
      mark.setAttribute('role', 'img');
      mark.setAttribute('aria-label', state);
      mark.title = state;
      if (phase === 'start') row.setAttribute('aria-current', 'step');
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
  function qaLaneReplay(host, job) {
    var thread = liveThread(), lane, scenarios, current, phases = Object.create(null);
    var head = el('div'), cols = el('div', 'ql-layout ql-replay'), side = add(cols, el('div', 'qa-left'));
    var words = add(side, qaPanel()), plan = add(side, qaPanel()), browser, marker, browserError = false;
    add(words, el('h2', 'qa-h', 'In its own words'));
    var log = add(words, el('div', 'ql-words'));
    add(plan, el('h2', 'qa-h', 'Plan'));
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
      head.replaceChildren(qaLaneHeader(lane, scenarios.find(function (s) { return s.id === current; }), browserError));
      steps.replaceChildren(qaLanePlan(scenarios, phases, lane.kind, browser));
    }
    function close() {
      if (source) source.close();
      source = null;
    }
    host.replaceChildren(head, cols);
    thread.on(function (type, row) {
      if (type === 'side' && row.kind === 'scenario') {
        current = row.id;
        phases[current] = row.phase;
        marker = row.phase === 'start' ? row.id : null;
        paint();
      } else if (type === 'side' && row.kind === 'browser') {
        if (!browser) browser = qaLaneBrowser(job, cols.insertBefore(qaPanel('ql-browser'), side));
        browser.show(row, marker);
        var error = sdBrowserTickKind(row.action) === 'error', marked = marker;
        marker = null;
        if (browserError !== error || marked) {
          browserError = error;
          paint();
        }
      } else if (type === 'row' && row.type === 'say') {
        atWordsEnd(wordsArea());
        add(log, el('p', 'rv-say', row.record.text));
        followWords();
      }
    });
    var source = new EventSource('/api/jobs/' + job + '/stream');
    source.onmessage = function (event) {
      if (!source) return;
      var record;
      try { record = JSON.parse(event.data); } catch (err) { return; }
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
        lane = next;
        scenarios = rows;
        paint();
      }
    };
  }
  function qaLaneTabs(detail, sel, address) {
    var row = el('nav', 'ql-lanes'), run = '#t=' + encodeURIComponent(address) + '&qa=' + sel.id;
    add(row, link('qa-offer', run)).textContent = 'qa ' + detail.round + ' verdicts';
    (detail.lanes || []).forEach(function (lane) {
      var tab = add(row, link('ql-tab', run + '&lane=' + lane.lane_no));
      tab.textContent = ['lane ' + lane.lane_no, QA_KINDS[lane.kind] || lane.kind, lane.state].join(' · ');
      if (lane.lane_no === sel.lane) tab.setAttribute('aria-current', 'page');
    });
    return row;
  }
  function qaLaneCrumbs(detail, sel, address) {
    var row = el('nav', 'ql-crumbs'), run = '#t=' + encodeURIComponent(address) + '&qa=' + sel.id;
    row.setAttribute('aria-label', 'Where this lane is');
    add(row, link(null, '#t=' + encodeURIComponent(address))).textContent = address.split('/').pop();
    add(row, document.createTextNode(' · '));
    add(row, link(null, run)).textContent = 'qa ' + detail.round;
    add(row, document.createTextNode(' · '));
    var here = add(row, link(null, run + '&lane=' + sel.lane));
    here.textContent = 'lane ' + sel.lane + ' of ' + (detail.lanes || []).length;
    here.setAttribute('aria-current', 'page');
    return row;
  }
  function qaLaneWatch(view, host, sel, address) {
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
        var hadHead = !!(view.detail && qaHead(view.detail));
        view.detail = res.data;
        view.address = address;
        if (!hadHead && qaHead(res.data) && BAND_OPEN[address] === 'next' && latest) render(latest);
        if (res.data.state !== 'reported') timer = setTimeout(load, QA_REREAD_MS);
        tabs.replaceChildren(qaLaneTabs(res.data, sel, address), qaLaneCrumbs(res.data, sel, address));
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
        if (!replay) replay = feed === 'checkpoints' ? qaLaneCheckpoints(body, job, run) : qaLaneReplay(body, job);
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
      if (GH.login && GH.qaDetail && GH.replay) {
        if (!this.stop) this.stop = qaLaneWatch(this, this.host, this.sel, ctx.found.address);
        return;
      }
      this.dispose();
      var box = qaPanel(), signin = GH.on && !GH.login;
      var notice = GH.login ? 'Read-only view. This dashboard does not serve QA lane replay.' :
        SD_STATES[signin ? 'signin' : 'readonly'].notice;
      add(box, el('p', 'rv-notice', notice));
      if (signin) ghAuth(add(box, el('div', 'rv-auth')));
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
