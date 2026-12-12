  var QP_EVIDENCE = /^\/qa\/runs\/[A-Za-z0-9._-]{1,64}\/lane-[1-9][0-9]*\/[^\s"'<>]+$/;
  var QP_SCREENSHOT = 'after-screenshot.png';
  var QP_OUTPUT = 'pass-test-output.txt';
  var QP_NAMES = {video: 'Video of the scenario', trace: 'Browser trace', 'pass-test-output.txt': 'Pass-test output',
    'after-screenshot.png': 'Screenshot'};
  var QP_TAGS = {'[blocking]': 'bad', '[follow-up]': 'muted'};
  function qpUrl(url) {
    return typeof url === 'string' && url.indexOf('..') < 0 && url.indexOf('//') < 0 && QP_EVIDENCE.test(url) ? url : null;
  }
  function qpHttps(url) {
    try { return new URL(url).protocol === 'https:' ? url : null; } catch (e) { return null; }
  }
  function qpName(f) { return f.path.split('/').pop(); }
  function qpLane(detail, laneNo) {
    return (detail.lanes || []).filter(function (l) { return l.lane_no === laneNo; })[0];
  }
  function qpSize(n) {
    if (n >= 1048576) return (n / 1048576).toFixed(1) + ' MB';
    return n >= 1024 ? (n / 1024).toFixed(1) + ' KB' : n + ' B';
  }
  function qpChips(s) {
    if (s.result !== 'failed') return [];
    var chips = [];
    if (s.repeats >= 2) chips.push(['bad', 'failed twice']);
    if (!s.is_new && s.base_result === 'verified') chips.push(['muted', 'passes without this change']);
    if (!s.is_new && s.base_result === 'failed') chips.push(['muted', 'already failing before this change']);
    if (s.cause === 'drift') chips.push(['warn', 'the QA skill is out of date, not the product']);
    return chips;
  }
  function qpBlock(label, text, cls) {
    var box = el('div', 'qp-block' + (cls ? ' ' + cls : ''));
    add(box, el('span', 'qp-lab', label));
    add(box, el('p', 'qp-text', text || '—'));
    return box;
  }
  function qpFinding(f) {
    var box = el('div', 'qp-finding');
    add(box, el('span', 'chip ' + (QP_TAGS[f.tag] || 'muted'), f.tag));
    [['steps', f.steps], ['expected', f.expected], ['observed', f.observed]].forEach(function (pair) {
      if (!pair[1]) return;
      var line = add(box, el('p', 'qp-text'));
      add(line, el('span', 'qp-lab', pair[0]));
      add(line, document.createTextNode(' ' + pair[1]));
    });
    return box;
  }
  function qpMismatch(f) {
    return el('span', 'qp-bad', "does not match the lane's report" + (f.mismatch_reason ? ': ' + f.mismatch_reason : ''));
  }
  function qpShot(f) {
    var fig = el('figure', 'qp-shot'), url = qpUrl(f.url);
    if (f.exists && url) {
      var open = add(fig, link('qp-frame', url));
      open.setAttribute('target', '_blank');
      open.setAttribute('rel', 'noopener');
      var img = add(open, el('img'));
      img.setAttribute('src', url);
      img.setAttribute('alt', 'The screen when it reached its verdict');
    } else {
      add(fig, el('div', 'qp-frame qp-gone', 'screenshot recycled'));
    }
    if (f.hash_ok === false) add(fig, qpMismatch(f));
    return fig;
  }
  function qpRow(box, name, url, sides) {
    var row = add(box, url ? link('qp-file', url) : el('div', 'qp-file'));
    if (url && /^https:/.test(url)) {
      row.setAttribute('target', '_blank');
      row.setAttribute('rel', 'noopener noreferrer');
    }
    add(row, el('span', null, name));
    (sides || []).forEach(function (side) { add(row, typeof side === 'string' ? el('span', 'qp-side', side) : side); });
    return row;
  }
  function qpFileName(detail, s, f) {
    var name = QP_NAMES[qpName(f)] || QP_NAMES[f.kind] || qpName(f);
    if (f.lane_no === s.asked_lane_no) return name;
    var lane = qpLane(detail, f.lane_no);
    return name + ' · lane ' + f.lane_no + (lane && lane.kind ? ' · ' + lane.kind : '');
  }
  function qpFiles(detail, s, files) {
    var box = el('div', 'qp-files');
    if (!(s.files || []).length) add(box, el('p', 'qp-none', 'No files were saved for this scenario'));
    files.forEach(function (f) {
      var url = f.exists ? qpUrl(f.url) : null;
      var sides = [f.exists ? qpSize(f.size || 0) : 'recycled'];
      if (f.hash_ok === false) sides = f.exists ? [qpMismatch(f)] : sides.concat([qpMismatch(f)]);
      qpRow(box, qpFileName(detail, s, f), url, sides);
    });
    var lane = qpLane(detail, s.asked_lane_no);
    var agent = lane && qpHttps(lane.agent_url);
    if (agent) qpRow(box, 'cloud session ↗', agent, []);
    (detail.design_refs || []).forEach(function (ref) {
      var url = qpHttps(ref);
      qpRow(box, 'design reference', url, [url ? 'open ↗' : ref]);
    });
    return box;
  }
  function qpOutput(view, s, f) {
    var url = f && f.exists ? qpUrl(f.url) : null;
    if (!url) return null;
    var box = el('div', 'qp-block'), got = view.proofText[s.id], token = view.token;
    add(box, el('span', 'qp-lab', 'pass-test output'));
    if (got === undefined) {
      got = view.proofText[s.id] = null;
      fetch(url, {credentials: 'same-origin'}).then(function (res) { return res.ok ? res.text() : null; })
        .catch(function () { return null; }).then(function (text) {
          if (view.token !== token) return;
          view.proofText[s.id] = text === null ? false : text;
          view.update(view.ctx);
        });
    }
    if (got === null) {
      var bars = add(box, el('div', 'qp-bars'));
      bars.setAttribute('aria-hidden', 'true');
      [0, 1, 2].forEach(function () { add(bars, el('span', 'qa-bar')); });
    } else {
      add(box, el('pre', 'qp-pre', got === false ? 'Could not load the pass-test output.' : got));
    }
    return box;
  }
  function qaProofPanel(view, detail, s) {
    var box = qaPanel('qa-proof');
    box.setAttribute('id', 'qa-proof');
    if (!s) return box;
    var head = add(box, el('h2', 'qp-head'));
    add(head, el('span', 'qa-h', s.id + (s.criterion ? ' · ' + s.criterion : '')));
    qpChips(s).forEach(function (chip) { add(head, el('span', 'chip ' + chip[0], chip[1])); });
    var words = add(box, el('div', 'qp-pair'));
    var should = add(words, qpBlock('should', s.pass_test));
    if (s.steps) add(should, el('p', 'qp-steps', 'Steps: ' + s.steps));
    var saw = add(words, qpBlock('saw, in its own words', s.observed));
    saw.setAttribute('data-tone', SCENARIO_TONES[s.result] || 'muted');
    (s.findings || []).forEach(function (f) { add(box, qpFinding(f)); });
    var files = s.files || [];
    var shot = files.filter(function (f) { return qpName(f) === QP_SCREENSHOT && f.lane_no === s.asked_lane_no; })[0];
    if (shot) add(box, qpShot(shot));
    var output = qpOutput(view, s, files.filter(function (f) {
      return qpName(f) === QP_OUTPUT && f.lane_no === s.asked_lane_no;
    })[0]);
    if (output) add(box, output);
    add(box, qpFiles(detail, s, files.filter(function (f) { return f !== shot; })));
    var note = qaNote(view, s);
    if (note) add(box, note);
    return box;
  }
