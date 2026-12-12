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
  function qaLanePlan(scenarios, phases, kind) {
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
      add(row, el('span', 'qa-id', s.id));
      add(row, el('span', null, s.pass_test));
    });
    return list;
  }
  function qaLaneUnavailable(lane) {
    var box = qaPanel();
    add(box, el('p', 'rv-notice', ['No stream for lane ' + lane.lane_no, lane.state, lane.reason].filter(Boolean).join(' · ')));
    var url = qpHttps(lane.agent_url);
    if (url) {
      var out = add(box, link('qa-offer', url));
      out.setAttribute('target', '_blank');
      out.setAttribute('rel', 'noopener noreferrer');
      out.textContent = 'Open cloud session ↗';
    }
    return box;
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
    var view = {shots: [], at: -1, live: true}, thumbs = [];
    var tones = {navigation: 'ok', click: 'accent', error: 'bad', scenario: 'warn'};
    var bar = add(panel, el('div', 'ql-address')), stage = add(panel, el('div', 'ql-stage'));
    var controls = add(panel, el('div', 'ql-controls'));
    var prev = ghButton(controls, '◀ key', function () { seek(sdBrowserKey(view, -1), false); }, 'lr-open');
    var track = add(controls, el('div', 'ql-track')), scrub = add(track, el('input'));
    scrub.setAttribute('type', 'range');
    scrub.setAttribute('min', '0');
    scrub.setAttribute('aria-label', 'Browser timeline');
    scrub.addEventListener('input', function () { seek(Number(scrub.value), false); });
    var ticks = add(track, el('div', 'ql-ticks'));
    ticks.setAttribute('aria-hidden', 'true');
    var next = ghButton(controls, 'key ▶', function () { seek(sdBrowserKey(view, 1), false); }, 'lr-open');
    var legend = add(panel, el('div', 'ql-legend'));
    Object.keys(tones).forEach(function (kind) {
      var item = add(legend, el('span'));
      add(item, el('span', tones[kind], '■ '));
      add(item, el('span', null, kind === 'navigation' ? 'page load' : kind));
    });
    var mode = ghButton(legend, 'LIVE', function () {
      seek(view.live ? view.at : view.shots.length - 1, !view.live);
    }, 'lr-open');
    var strip = add(panel, el('div', 'ql-shots'));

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
    return function (frame, scenario) {
      var index = view.shots.push(frame) - 1;
      scrub.setAttribute('max', String(index));
      scrub.disabled = index === 0;
      ticks.style.setProperty('--last', Math.max(index, 1));
      if (scenario) tick(index, 'scenario', scenario);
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
    };
  }
  function qaLaneReplay(host, job) {
    var thread = liveThread(), lane, scenarios, current, phases = Object.create(null);
    var head = el('div'), cols = el('div', 'ql-layout'), side = add(cols, el('div', 'qa-left'));
    var words = add(side, qaPanel()), plan = add(side, qaPanel()), showFrame, marker, browserError = false;
    add(words, el('h2', 'qa-h', 'In its own words'));
    var log = add(words, el('div', 'ql-words'));
    add(plan, el('h2', 'qa-h', 'Plan'));
    var steps = add(plan, el('div'));

    function paint() {
      head.replaceChildren(qaLaneHeader(lane, scenarios.find(function (s) { return s.id === current; }), browserError));
      steps.replaceChildren(qaLanePlan(scenarios, phases, lane.kind));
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
        if (!showFrame) showFrame = qaLaneBrowser(job, cols.insertBefore(qaPanel('ql-browser'), side));
        showFrame(row, marker);
        marker = null;
        var error = sdBrowserTickKind(row.action) === 'error';
        if (browserError !== error) {
          browserError = error;
          paint();
        }
      } else if (type === 'row' && row.type === 'say') {
        var follow = rvAtBottom(log);
        add(log, el('p', 'rv-say', row.record.text));
        if (follow) log.scrollTop = log.scrollHeight;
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
      job: job, close: close,
      update: function (next, rows) {
        lane = next;
        scenarios = rows;
        paint();
      }
    };
  }
  function qaLaneWatch(host, sel) {
    var active = true, timer, replay;
    function reset() {
      if (replay) replay.close();
      replay = null;
    }
    function start() {
      host.replaceChildren(el('p', 'qa-body', 'Loading this lane…'));
      load();
    }
    function load() {
      ghGet('/api/qa/runs/' + sel.id).then(function (res) {
        if (!active) return;
        if (!res.ok) {
          reset();
          var box = qaPanel();
          add(box, el('p', 'rv-notice', "Could not load this run's detail."));
          add(box, el('button', 'qa-retry', 'Try again')).addEventListener('click', start);
          host.replaceChildren(box);
          return;
        }
        if (res.data.state !== 'reported') timer = setTimeout(load, QA_REREAD_MS);
        var lane = qpLane(res.data, sel.lane);
        var job = lane && lane.has_stream && lane.feed !== 'checkpoints' && fullJobId(lane.lane);
        if (replay && replay.job !== job) reset();
        if (!job) {
          host.replaceChildren(lane ? qaLaneUnavailable(lane) : el('p', 'qa-body', 'Lane unavailable.'));
          return;
        }
        if (!replay) replay = qaLaneReplay(host, job);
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
    mount: function (host, sel) { this.host = host; this.sel = sel; },
    update: function () {
      if (GH.login && GH.qaDetail && GH.replay) {
        if (!this.stop) this.stop = qaLaneWatch(this.host, this.sel);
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
    },
    unmount: function () {
      this.dispose();
      this.host.replaceChildren();
      this.host = null;
    }
  };
  tkRegister('lane', QA_LANE);
