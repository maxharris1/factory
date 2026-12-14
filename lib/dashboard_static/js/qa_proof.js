  var QP_EVIDENCE = /^\/qa\/runs\/[A-Za-z0-9._-]{1,64}\/lane-[1-9][0-9]*\/[^\s"'<>]+$/;
  var QP_SCREENSHOT = 'after-screenshot.png';
  var QP_OUTPUT = 'pass-test-output.txt';
  var QP_NAMES = {video: 'Video of the scenario', trace: 'Browser trace', 'pass-test-output.txt': 'Pass-test output',
    'after-screenshot.png': 'Screenshot'};
  var QP_TAGS = {'[blocking]': 'bad', '[follow-up]': 'muted'};
  var QP_DRIFT = {none: 'No drift', advisory: 'Advisory drift', 'beyond-tolerance': 'Drift beyond tolerance'};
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
  function qpShot(url, label, reason) {
    var fig = el('figure', 'qp-shot');
    if (label) add(fig, el('figcaption', 'qp-lab', label));
    if (url) {
      var open = add(fig, link('qp-frame', url));
      open.setAttribute('target', '_blank');
      open.setAttribute('rel', 'noopener');
      var img = add(open, el('img'));
      img.addEventListener('error', function () {
        open.replaceWith(el('p', 'qp-steps', 'Screenshot unavailable'));
      });
      img.setAttribute('src', url);
      img.setAttribute('alt', label || 'The screen when it reached its verdict');
    } else if (reason) {
      add(fig, el('p', 'qp-steps', reason));
    } else {
      add(fig, el('div', 'qp-frame qp-gone', 'screenshot recycled'));
    }
    return fig;
  }
  function qpComparison(box, proof) {
    var before = proof.before || {}, after = proof.after || {}, visual = proof.visual;
    var base = proof.observations && proof.observations.base;
    if (base) add(box, qpBlock('Base observation' + (proof.base_head_short ? ' · ' + proof.base_head_short : ''), base));
    if (visual) {
      var label = (visual.advisory ? 'Advisory' : 'Mandatory') + ' visual comparison';
      var result = visual.comparison === 'compared' ? QP_DRIFT[visual.drift] :
        'Comparison unavailable' + (visual.unavailable_reason ? ' · ' + visual.unavailable_reason : '');
      add(box, qpBlock(label, [visual.target, visual.fidelity, result].filter(Boolean).join(' · ')));
    }
    var beforeUrl = before.available && qpUrl(before.url), afterUrl = after.available && qpUrl(after.url);
    var shots = beforeUrl && afterUrl ? add(box, el('div', 'qp-pair')) : box;
    if (beforeUrl) {
      var caption = before.source === 'base-lane' && proof.base_head_short ? 'Before · ' + proof.base_head_short : 'Before';
      add(shots, qpShot(beforeUrl, caption));
    } else {
      add(shots, qpBlock(visual ? 'Reference image unavailable' : 'Comparison unavailable',
        before.unavailable_reason || before.path || 'No reference image was saved.'));
    }
    add(shots, qpShot(afterUrl, 'After screenshot', after.unavailable_reason || 'Screenshot unavailable'));
  }
  function qpScreenshots(box, proof, s) {
    var files = s.files || [];
    if (proof) {
      qpComparison(box, proof);
      return files.filter(function (f) {
        return ![proof.before, proof.after].some(function (image) {
          return image && image.path === f.path && image.lane_no === f.lane_no;
        });
      });
    }
    var shot = files.find(function (f) { return qpName(f) === QP_SCREENSHOT && f.lane_no === s.asked_lane_no; });
    if (shot) {
      var fig = add(box, qpShot(shot.exists && qpUrl(shot.url)));
      if (shot.hash_ok === false) add(fig, qpMismatch(shot));
    }
    return files.filter(function (f) { return f !== shot; });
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
    add(head, el('span', 'qa-facts', 'Mandatory scenario'));
    var scenarios = detail.evidence && detail.evidence.scenarios;
    var proof = scenarios && scenarios.find(function (item) { return item.id === s.id; });
    var revision = proof ? (proof.tested_head_parts || []).join('') || proof.tested_head_short :
      qaHead(detail) || detail.head_sha_short;
    var tested = add(box, el('div', 'qp-steps', 'Tested revision '));
    add(tested, el('code', null, revision || 'unavailable'));
    if (proof && proof.current_proof === false) {
      add(tested, el('span', 'warn', ' · ' + (proof.proof_reason || 'Historical evidence')));
    }
    var words = add(box, el('div', 'qp-pair'));
    var should = add(words, qpBlock('should', (proof && proof.claim) || s.pass_test));
    if (s.steps) add(should, el('p', 'qp-steps', 'Steps: ' + s.steps));
    var observed = proof && proof.observations && proof.observations.head;
    var saw = add(words, qpBlock('saw, in its own words', observed || s.observed || 'No observation recorded.'));
    saw.setAttribute('data-tone', SCENARIO_TONES[s.result] || 'muted');
    (s.findings || []).forEach(function (f) { add(box, qpFinding(f)); });
    var files = qpScreenshots(box, proof, s);
    var output = qpOutput(view, s, files.filter(function (f) {
      return qpName(f) === QP_OUTPUT && f.lane_no === s.asked_lane_no;
    })[0]);
    if (output) add(box, output);
    add(box, qpFiles(detail, s, files));
    var note = qaNote(view, s);
    if (note) add(box, note);
    return box;
  }
