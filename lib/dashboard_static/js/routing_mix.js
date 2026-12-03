  var RT = __MC_ROUTING__;
  var RT_HARNESS = {};
  RT.harnessClasses.forEach(function (name) { RT_HARNESS[name] = 1; });
  var RT_DRAWN = {};
  RT.drawnRoles.forEach(function (name) { RT_DRAWN[name] = 1; });
  var rtSelected = RT.roles[0];
  var rtLast = null;

  function rtIsObj(v) { return Boolean(v && typeof v === 'object' && !Array.isArray(v)); }
  function rtNonEmpty(v) { return typeof v === 'string' && v ? v : null; }
  function rtValidShare(v) {
    return typeof v === 'number' && isFinite(v) && Math.floor(v) === v && v >= 0 && v <= 100 ? v : null;
  }
  function rtHarnessCls(name) { return RT_HARNESS[name] ? name : 'other'; }
  function rtUtc(value) {
    if (typeof value !== 'number' || !isFinite(value) || value < 0 || value > 253402300799) return null;
    var dt = new Date(Math.floor(value) * 1000);
    if (isNaN(dt.getTime())) return null;
    return dt.toISOString().slice(0, 16).replace('T', ' ') + ' UTC';
  }
  function rtOrdinal(rank) {
    var m100 = rank % 100;
    var suf = (m100 >= 11 && m100 <= 13) ? 'th' : ({1: 'st', 2: 'nd', 3: 'rd'}[rank % 10] || 'th');
    return String(rank) + suf;
  }
  function rtMixText(mix) {
    var t = RT.text;
    if (!rtIsObj(mix)) return t.mixUnavailable;
    var version = (mix.version === undefined || typeof mix.version === 'boolean') ? null : mix.version;
    var saved = rtUtc(mix.saved_at);
    if (version !== null) {
      return saved !== null ? t.mixPrefix + version + t.mixSaved + saved : t.mixPrefix + version + t.mixSaveTimeUnavailable;
    }
    return saved !== null ? t.trackedDefaults + t.mixSaved + saved : t.trackedDefaults + t.notSavedYet;
  }
  function rtSubtitle(routing) {
    var t = RT.text;
    if (!rtIsObj(routing)) return t.routingUnavailable;
    if (routing.state === 'ok') {
      var budget = rtNonEmpty(routing.budget);
      var ceiling = rtNonEmpty(routing.ceiling);
      return budget && ceiling ? budget + t.budgetSep + ceiling : t.routingUnavailable;
    }
    if (routing.state === 'missing') return t.routingMissing;
    if (routing.state === 'invalid') return t.routingInvalid;
    return t.routingUnavailable;
  }
  function rtRolesMap(routing) {
    var found = Object.create(null);
    if (!rtIsObj(routing) || routing.state !== 'ok' || !Array.isArray(routing.roles)) return found;
    routing.roles.forEach(function (entry) {
      if (rtIsObj(entry) && typeof entry.role === 'string') found[entry.role] = entry;
    });
    return found;
  }
  function rtErrors(routing) {
    if (!rtIsObj(routing) || routing.state !== 'invalid' || !Array.isArray(routing.errors)) return [];
    return routing.errors.filter(function (err) { return typeof err === 'string' && err; });
  }
  function rtSlotCandidates(rolesMap, role) {
    var cands = [];
    (RT.roleSlots[role] || []).forEach(function (slot) {
      var entry = rolesMap[slot];
      if (!entry || !Array.isArray(entry.candidates)) return;
      entry.candidates.forEach(function (cand) {
        if (rtIsObj(cand) && typeof cand.harness === 'string') cands.push(cand);
      });
    });
    return cands;
  }
  function rtFindCandidate(cands, harness, seatModel) {
    var target = seatModel === undefined ? null : seatModel;
    var i, cand;
    for (i = 0; i < cands.length; i++) {
      cand = cands[i];
      var cm = cand.model === undefined ? null : cand.model;
      if (cand.harness === harness && cm === target) return cand;
    }
    for (i = 0; i < cands.length; i++) {
      cand = cands[i];
      if (cand.harness === harness) return cand;
    }
    return null;
  }
  function rtDrawnRoleView(role, rolesMap, errors, editor) {
    var t = RT.text;
    var lead = t.drawnLeadPrefix + role + t.drawnLeadSuffix;
    var rule = RT.rules[role];
    var editorState = rtIsObj(editor) ? editor.state : null;
    if (editorState !== 'ok') {
      var empty = editorState === 'missing' ? t.routingMissing
        : editorState === 'invalid' ? t.routingInvalid
        : t.sharesUnavailable;
      return {role: role, drawn: true, summary: t.unavailable, lead: lead, rule: rule,
              segments: [], rows: [], empty: empty, errors: errors};
    }
    var rawRows = Array.isArray(editor.rows) ? editor.rows : [];
    var editorEntries = [];
    var byHarness = Object.create(null);
    rawRows.forEach(function (row) {
      if (!rtIsObj(row) || typeof row.harness !== 'string') return;
      var seat = row[role];
      if (!rtIsObj(seat)) return;
      var listed = Boolean(seat.listed);
      if (!listed && seat.flag !== 'unlisted') return;
      if (!byHarness[row.harness]) {
        byHarness[row.harness] = {row: row, seat: seat};
        editorEntries.push(row.harness);
      }
    });
    var cands = rtSlotCandidates(rolesMap, role);
    var ordered = [];
    var seen = Object.create(null);
    cands.forEach(function (cand) {
      if (byHarness[cand.harness] && !seen[cand.harness]) {
        seen[cand.harness] = true;
        ordered.push(cand.harness);
      }
    });
    editorEntries.forEach(function (h) {
      if (!seen[h]) { seen[h] = true; ordered.push(h); }
    });
    if (!ordered.length) {
      return {role: role, drawn: true, summary: t.noHarnesses, lead: lead, rule: rule,
              segments: [], rows: [], empty: t.emptyDrawnPrefix + role + '.', errors: errors};
    }
    var staged = [];
    var segments = [];
    var remaining = 100;
    var trackedDefaults = editor.version === null;
    ordered.forEach(function (harness) {
      var pair = byHarness[harness];
      var row = pair.row, seat = pair.seat;
      var listed = Boolean(seat.listed);
      var on = Boolean(seat.on);
      var share = rtValidShare(seat.share);
      var flag = seat.flag;
      var cand = listed ? rtFindCandidate(cands, harness, seat.model) : null;
      var model = listed
        ? (rtNonEmpty(seat.model) || (cand ? rtNonEmpty(cand.model) : null) || t.harnessDefault)
        : (rtNonEmpty(seat.model) || t.unavailable);
      var effort = cand ? (rtNonEmpty(cand.effort) || t.harnessDefault) : t.unavailable;
      var lean = role === 'build'
        ? (Object.prototype.hasOwnProperty.call(RT.lean, row.difficulty) ? RT.lean[row.difficulty] : t.unavailable)
        : null;
      var seatKind, value, note, live;
      if (listed && on && share !== null && (share > 0 || trackedDefaults)) {
        seatKind = 'share';
        value = share > 0 ? share + '%' : t.underOneShare;
        note = share > 0 ? share + t.shareOfPrefix : t.underOneNote;
        live = true;
        if (share > 0 && remaining > 0) {
          var pct = Math.min(share, remaining);
          remaining -= pct;
          segments.push({harness: harness, pct: pct, label: pct >= 20 ? model + ' · ' + share : String(share), kind: 'harness'});
        }
      } else if (listed && on && share === 0) {
        seatKind = 'fallback';
        value = '0%';
        note = t.fallbackOnly;
        live = false;
      } else if (listed && on) {
        seatKind = 'list_order';
        value = t.listOrder;
        note = t.byListOrder;
        live = false;
      } else if (listed) {
        seatKind = 'omitted';
        value = t.off;
        note = flag === 'unmentioned' ? t.omittedUnmentioned : t.omittedSaved;
        live = false;
      } else {
        seatKind = 'unlisted';
        value = share !== null ? share + '%' : t.off;
        note = t.unlisted;
        live = false;
      }
      staged.push({harness: harness, model: model, effort: effort, lean: lean, value: value,
                   note: note, live: live, seatKind: seatKind, share: share});
    });
    var assigned = 100 - remaining;
    var hasListOrder = staged.some(function (item) { return item.seatKind === 'list_order'; });
    var hasShare = staged.some(function (item) { return item.seatKind === 'share'; });
    var showRest = remaining > 0 && (hasListOrder || (trackedDefaults && hasShare));
    if (showRest) {
      var restLabel = assigned === 0 ? t.byListOrder
        : remaining >= 20 ? t.byListOrder + ' · ' + remaining
        : String(remaining);
      segments.push({harness: 'rest', pct: remaining, label: restLabel, kind: 'rest'});
    }
    var rows = staged.map(function (item) {
      return {
        harness: item.harness,
        harnessCls: rtHarnessCls(item.harness),
        model: item.model,
        effort: item.effort,
        lean: item.lean,
        value: item.value,
        note: item.note,
        live: item.seatKind === 'list_order' ? remaining > 0 : item.live,
        seatKind: item.seatKind
      };
    });
    var summaryParts = staged.filter(function (item) { return item.seatKind === 'share' && item.share > 0; })
      .map(function (item) { return item.harness + ' ' + item.share; });
    if (showRest) {
      summaryParts.push(summaryParts.length ? remaining + ' ' + t.byListOrder : t.byListOrder);
    }
    var summary = summaryParts.length ? summaryParts.join(' · ')
      : staged.some(function (item) { return item.seatKind === 'fallback'; }) ? t.fallbackOnly
      : t.allOff;
    return {role: role, drawn: true, summary: summary, lead: lead, rule: rule,
            segments: segments, rows: rows, empty: null, errors: errors};
  }
  function rtOrderedRoleView(role, routingState, rolesMap, errors) {
    var t = RT.text;
    var lead = t.orderedLeadPrefix + role + t.orderedLeadSuffix;
    var rule = RT.rules.ordered;
    if (routingState !== 'ok') {
      var empty = routingState === 'missing' ? t.routingMissing
        : routingState === 'invalid' ? t.routingInvalid
        : t.orderUnavailable;
      return {role: role, drawn: false, summary: t.unavailable, lead: lead, rule: rule,
              segments: [], rows: [], empty: empty, errors: errors};
    }
    var entry = rolesMap[role];
    if (!entry) {
      return {role: role, drawn: false, summary: t.unavailable, lead: lead, rule: rule,
              segments: [], rows: [], empty: t.emptyMissingRolePrefix + role + '.', errors: []};
    }
    var cands = Array.isArray(entry.candidates)
      ? entry.candidates.filter(function (c) { return rtIsObj(c) && typeof c.harness === 'string'; })
      : [];
    if (!cands.length) {
      return {role: role, drawn: false, summary: t.noCandidates, lead: lead, rule: rule,
              segments: [], rows: [], empty: t.emptyOrderedPrefix + role + '.', errors: []};
    }
    var rows = cands.map(function (cand, idx) {
      var rank = idx + 1;
      return {
        harness: cand.harness,
        harnessCls: rtHarnessCls(cand.harness),
        model: rtNonEmpty(cand.model) || t.harnessDefault,
        effort: rtNonEmpty(cand.effort) || t.harnessDefault,
        lean: null,
        value: rtOrdinal(rank),
        note: rank === 1 ? t.firstPreference : t.laterPreference,
        live: rank === 1,
        seatKind: 'ordered'
      };
    });
    var first = rows[0];
    var segments = [{harness: first.harness, pct: 100, label: first.model + t.first, kind: 'harness'}];
    var summary = rows.map(function (r) { return r.harness; }).join(' › ');
    return {role: role, drawn: false, summary: summary, lead: lead, rule: rule,
            segments: segments, rows: rows, empty: null, errors: []};
  }
  function rtModel(d) {
    var routing = d.routing;
    var editor = d.routing_editor;
    var routingState = rtIsObj(routing) ? routing.state : null;
    var rolesMap = rtRolesMap(routing);
    var errors = rtErrors(routing);
    var roles = RT.roles.map(function (role) {
      return RT_DRAWN[role]
        ? rtDrawnRoleView(role, rolesMap, errors, editor)
        : rtOrderedRoleView(role, routingState, rolesMap, errors);
    });
    return {subtitle: rtSubtitle(routing), mixText: rtMixText(d.mix), roles: roles};
  }
  function rtSegEl(seg, showLabel) {
    var pct = Math.max(0, Math.min(100, Math.floor(seg.pct)));
    var cls = seg.kind === 'rest' ? 'mc-a-rt-seg-rest' : 'mc-a-rt-h-' + rtHarnessCls(seg.harness);
    var node = el('span', 'mc-a-rt-seg ' + cls, showLabel ? seg.label : null);
    node.setAttribute('data-t', String(Math.floor(pct / 10)));
    node.setAttribute('data-o', String(pct % 10));
    return node;
  }
  function rtRoleBtnEl(rv, isSelected) {
    var btn = el('button', isSelected ? 'mc-a-rt-role is-selected' : 'mc-a-rt-role');
    btn.setAttribute('type', 'button');
    btn.setAttribute('data-role', rv.role);
    btn.setAttribute('aria-pressed', isSelected ? 'true' : 'false');
    var rh = add(btn, el('span', 'mc-a-rt-rh'));
    add(rh, el('b', 'mc-a-rt-rn', rv.role));
    add(rh, el('span', 'mc-a-rt-rs', rv.summary));
    var bar = add(btn, el('span', 'mc-a-rt-bar mc-a-rt-bar-sm'));
    bar.setAttribute('aria-hidden', 'true');
    rv.segments.forEach(function (seg) { add(bar, rtSegEl(seg, false)); });
    btn.addEventListener('click', function () {
      if (rtSelected === rv.role) return;
      rtSelected = rv.role;
      if (rtLast) keepPlace(function () { renderMcRouting(rtLast); });
    });
    return btn;
  }
  function rtRowEl(row) {
    var div = el('div', 'mc-a-rt-row mc-a-rt-seat-' + row.seatKind);
    div.setAttribute('data-harness', row.harness);
    div.setAttribute('data-seat', row.seatKind);
    add(div, el('span', 'mc-a-rt-chip mc-a-rt-h-' + row.harnessCls, row.harness));
    add(div, el('span', 'mc-a-rt-field mc-a-rt-model', row.model));
    add(div, el('span', 'mc-a-rt-field mc-a-rt-effort', row.effort));
    if (row.lean !== null) add(div, el('span', 'mc-a-rt-field mc-a-rt-lean', row.lean));
    add(div, el('b', row.live ? 'mc-a-rt-val mc-a-rt-live' : 'mc-a-rt-val mc-a-rt-dim', row.value));
    add(div, el('span', 'mc-a-rt-note', row.note));
    return div;
  }
  function rtDetailEl(rv) {
    var t = RT.text;
    var detail = el('div', 'mc-a-rt-detail');
    detail.setAttribute('data-detail-role', rv.role);
    var head = add(detail, el('div', 'mc-a-rt-head'));
    add(head, el('b', 'mc-a-rt-title', rv.role));
    add(head, el('span', 'mc-a-rt-lead', rv.lead));
    if (rv.segments.length) {
      var bar = add(detail, el('div', 'mc-a-rt-bar mc-a-rt-bar-lg'));
      bar.setAttribute('aria-hidden', 'true');
      rv.segments.forEach(function (seg) { add(bar, rtSegEl(seg, true)); });
    }
    if (rv.rows.length) {
      var rows = add(detail, el('div', 'mc-a-rt-rows'));
      rv.rows.forEach(function (row) { add(rows, rtRowEl(row)); });
    } else {
      add(detail, el('p', 'empty mc-a-rt-empty', rv.empty || ''));
    }
    if (rv.errors.length) {
      var ul = add(detail, el('ul', 'mc-a-rt-errors'));
      rv.errors.forEach(function (err) { add(ul, el('li', null, err)); });
    }
    add(detail, el('p', 'mc-a-rt-rule', rv.rule));
    add(detail, el('p', 'mc-a-rt-foot', t.footApply));
    var rep = add(detail, el('p', 'mc-a-rt-foot mc-a-rt-report'));
    add(rep, document.createTextNode(t.footReportBefore));
    var a = add(rep, link(null, t.footReportHref));
    a.textContent = t.footReportLink;
    add(rep, document.createTextNode(t.footReportAfter));
    return detail;
  }
  function renderMcRouting(d) {
    rtLast = d;
    var view = rtModel(d);
    var root = panel('routing', RT.title, view.subtitle);
    if (!root) return;
    add(root, el('p', 'mc-a-rt-mix', view.mixText));
    var wrap = add(root, el('div', 'mc-a-rt-wrap'));
    var list = add(wrap, el('div', 'mc-a-rt-roles'));
    list.setAttribute('role', 'group');
    list.setAttribute('aria-label', RT.text.rolesLabel);
    var cur = view.roles[0];
    view.roles.forEach(function (rv) {
      if (rv.role === rtSelected) cur = rv;
    });
    view.roles.forEach(function (rv) { add(list, rtRoleBtnEl(rv, rv.role === cur.role)); });
    add(wrap, rtDetailEl(cur));
  }
  (MC_SCREENS.accounts = MC_SCREENS.accounts || []).push(renderMcRouting);
