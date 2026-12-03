  var RT = __MC_ROUTING__;
  var RT_HARNESS = Object.create(null);
  RT.harnessClasses.forEach(function (name) { RT_HARNESS[name] = 1; });
  var RT_DRAWN = Object.create(null);
  RT.drawnRoles.forEach(function (name) { RT_DRAWN[name] = 1; });
  var rtSelected = RT.roles[0];
  var rtLast = null;
  var rtDraft = null;

  function rtIsObj(v) { return Boolean(v && typeof v === 'object' && !Array.isArray(v)); }
  function rtHasOwn(obj, key) { return Boolean(obj) && Object.prototype.hasOwnProperty.call(obj, key); }
  function rtNonEmpty(v) { return typeof v === 'string' && v ? v : null; }
  function rtValidShare(v) {
    return typeof v === 'number' && isFinite(v) && Math.floor(v) === v && v >= 0 && v <= 100 ? v : null;
  }
  function rtHarnessCls(name) { return RT_HARNESS[name] ? name : 'other'; }
  function rtCanEdit() { return Boolean(GH.on && GH.login); }
  function rtDisable(node, on) {
    node.disabled = Boolean(on);
    if (on) node.setAttribute('disabled', '');
    else node.removeAttribute('disabled');
  }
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
  function rtRowListed(row) {
    return rtIsObj(row) && typeof row.harness === 'string' && RT.drawnRoles.some(function (role) {
      return rtIsObj(row[role]) && Boolean(row[role].listed);
    });
  }
  function rtOrderedEntries(rolesMap, editor, role) {
    var rawRows = rtIsObj(editor) && Array.isArray(editor.rows) ? editor.rows : [];
    var editorEntries = [];
    var byHarness = Object.create(null);
    rawRows.forEach(function (row) {
      if (!rtIsObj(row) || typeof row.harness !== 'string') return;
      var seat = row[role];
      if (!rtIsObj(seat)) return;
      var listed = Boolean(seat.listed);
      if (!listed && seat.flag !== 'unlisted') return;
      if (!byHarness[row.harness]) {
        byHarness[row.harness] = {harness: row.harness, row: row, seat: seat};
        editorEntries.push(row.harness);
      }
    });
    var cands = rtSlotCandidates(rolesMap, role);
    var ordered = [];
    var seen = Object.create(null);
    cands.forEach(function (cand) {
      if (byHarness[cand.harness] && !seen[cand.harness]) {
        seen[cand.harness] = true;
        ordered.push(byHarness[cand.harness]);
      }
    });
    editorEntries.forEach(function (h) {
      if (!seen[h]) { seen[h] = true; ordered.push(byHarness[h]); }
    });
    return ordered;
  }
  function rtEligibleEntries(ordered) {
    return ordered.filter(function (entry) {
      return Boolean(entry.seat.listed) && Boolean(entry.seat.on);
    });
  }
  function rtBuildValues(rolesMap, editor, kept) {
    var values = Object.create(null);
    var rawRows = rtIsObj(editor) && Array.isArray(editor.rows) ? editor.rows : [];
    rawRows.forEach(function (row) {
      if (!rtRowListed(row) || rtHasOwn(values, row.harness)) return;
      var old = kept && rtHasOwn(kept, row.harness) ? kept[row.harness] : null;
      var diff = old && rtHasOwn(RT.lean, old.difficulty) ? old.difficulty
        : rtHasOwn(RT.lean, row.difficulty) ? row.difficulty : 'any';
      values[row.harness] = {difficulty: diff};
    });
    RT.drawnRoles.forEach(function (role) {
      var eligible = rtEligibleEntries(rtOrderedEntries(rolesMap, editor, role));
      var remaining = 100;
      var shares = Object.create(null);
      eligible.forEach(function (entry) {
        var old = kept && rtHasOwn(kept, entry.harness) ? kept[entry.harness] : null;
        var raw = kept ? (old ? rtValidShare(old[role]) : null) : rtValidShare(entry.seat.share);
        var share = raw !== null ? Math.min(raw, remaining) : 0;
        remaining -= share;
        shares[entry.harness] = share;
      });
      if (eligible.length > 0 && remaining > 0) {
        shares[eligible[0].harness] += remaining;
      }
      eligible.forEach(function (entry) {
        if (!rtHasOwn(values, entry.harness)) values[entry.harness] = {difficulty: 'any'};
        values[entry.harness][role] = shares[entry.harness];
      });
    });
    return values;
  }
  function rtEligibleShares(ordered, role, values) {
    return rtEligibleEntries(ordered).map(function (entry) {
      var v = rtHasOwn(values, entry.harness) ? values[entry.harness] : null;
      var s = v ? rtValidShare(v[role]) : null;
      return {harness: entry.harness, share: s !== null ? s : 0};
    });
  }
  function rtLargestPeer(eligibleShares, harness) {
    var best = null;
    eligibleShares.forEach(function (item) {
      if (item.harness === harness) return;
      if (best === null || item.share > best.share) best = item;
    });
    return best;
  }
  function rtCanBump(eligibleShares, harness, delta) {
    if (delta !== 5 && delta !== -5) return false;
    var cur = null;
    for (var i = 0; i < eligibleShares.length; i++) {
      if (eligibleShares[i].harness === harness) { cur = eligibleShares[i]; break; }
    }
    if (!cur) return false;
    var peer = rtLargestPeer(eligibleShares, harness);
    if (!peer) return false;
    var nextCur = cur.share + delta;
    var nextPeer = peer.share - delta;
    return nextCur >= 0 && nextCur <= 100 && nextPeer >= 0 && nextPeer <= 100;
  }
  function rtMatchesSaved(rolesMap, editor, values) {
    if (!rtIsObj(editor) || editor.state !== 'ok' || editor.version === null) return false;
    var rawRows = Array.isArray(editor.rows) ? editor.rows : [];
    var seen = Object.create(null);
    for (var i = 0; i < rawRows.length; i++) {
      var row = rawRows[i];
      if (!rtRowListed(row) || seen[row.harness]) continue;
      seen[row.harness] = true;
      if (!rtHasOwn(values, row.harness) || values[row.harness].difficulty !== row.difficulty) return false;
    }
    for (var r = 0; r < RT.drawnRoles.length; r++) {
      var role = RT.drawnRoles[r];
      var eligible = rtEligibleEntries(rtOrderedEntries(rolesMap, editor, role));
      if (!eligible.length) continue;
      var total = 0;
      for (var j = 0; j < eligible.length; j++) {
        var entry = eligible[j];
        var raw = rtValidShare(entry.seat.share);
        if (raw === null) return false;
        total += raw;
        if (!rtHasOwn(values, entry.harness) || values[entry.harness][role] !== raw) return false;
      }
      if (total !== 100) return false;
    }
    return true;
  }
  function rtSyncDraft(d) {
    if (!rtCanEdit()) { rtDraft = null; return; }
    var editor = d.routing_editor;
    if (rtDraft && rtDraft.login !== GH.login) rtDraft = null;
    if (rtDraft && rtDraft.pending && rtDraft.pending.id && reTrack(rtDraft, editor, d)) rtDraft.dirty = false;
    if (!rtIsObj(editor) || editor.state !== 'ok') {
      if (rtDraft) rtDraft.confirm = false;
      return;
    }
    if (!rtDraft) {
      rtDraft = {login: GH.login, dirty: false, pending: null, confirm: false, out: el('span', 're-out')};
      rtDraft.out.setAttribute('role', 'status');
    }
    if (rtDraft.pending || rtDraft.confirm) return;
    if (!rtDraft.dirty) rtDraft.version = editor.version;
    rtDraft.values = rtBuildValues(rtRolesMap(d.routing), editor, rtDraft.dirty ? rtDraft.values : null);
  }
  function rtRedraw() {
    keepPlace(function () { renderMcRouting(rtLast); });
  }
  function rtApplyEdit(mutator) {
    if (!rtDraft || rtDraft.pending || !rtCanEdit()) return;
    mutator(rtDraft.values);
    rtDraft.confirm = false;
    var editor = rtLast.routing_editor;
    rtDraft.dirty = rtDraft.version !== editor.version || !rtMatchesSaved(rtRolesMap(rtLast.routing), editor, rtDraft.values);
    reOut(rtDraft, '', '');
    rtRedraw();
  }
  function rtBump(role, harness, delta) {
    if (!rtCanEdit() || !rtLast || !RT_DRAWN[role]) return;
    var editor = rtLast.routing_editor;
    if (!rtIsObj(editor) || editor.state !== 'ok') return;
    var rolesMap = rtRolesMap(rtLast.routing);
    var draft = rtDraft;
    if (!draft || draft.pending) return;
    var ordered = rtOrderedEntries(rolesMap, editor, role);
    var eligibleShares = rtEligibleShares(ordered, role, draft.values);
    if (!rtCanBump(eligibleShares, harness, delta)) return;
    var cur = null;
    for (var i = 0; i < eligibleShares.length; i++) {
      if (eligibleShares[i].harness === harness) { cur = eligibleShares[i]; break; }
    }
    var peer = rtLargestPeer(eligibleShares, harness);
    if (!cur || !peer) return;
    rtApplyEdit(function (values) {
      if (!rtHasOwn(values, harness)) values[harness] = {difficulty: 'any'};
      if (!rtHasOwn(values, peer.harness)) values[peer.harness] = {difficulty: 'any'};
      values[harness][role] = cur.share + delta;
      values[peer.harness][role] = peer.share - delta;
    });
  }
  function rtSetLean(harness, difficulty) {
    if (!rtCanEdit() || !rtLast || !rtHasOwn(RT.lean, difficulty)) return;
    var editor = rtLast.routing_editor;
    if (!rtIsObj(editor) || editor.state !== 'ok') return;
    var rolesMap = rtRolesMap(rtLast.routing);
    var eligible = rtEligibleEntries(rtOrderedEntries(rolesMap, editor, 'build'));
    if (!eligible.some(function (entry) { return entry.harness === harness; })) return;
    rtApplyEdit(function (values) {
      if (!rtHasOwn(values, harness)) values[harness] = {difficulty: difficulty};
      values[harness].difficulty = difficulty;
    });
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
      return {role: role, drawn: true, canEdit: false, summary: t.unavailable, lead: lead, rule: rule,
              segments: [], rows: [], empty: empty, errors: errors};
    }
    var ordered = rtOrderedEntries(rolesMap, editor, role);
    if (!ordered.length) {
      return {role: role, drawn: true, canEdit: false, summary: t.noHarnesses, lead: lead, rule: rule,
              segments: [], rows: [], empty: t.emptyDrawnPrefix + role + '.', errors: errors};
    }
    var cands = rtSlotCandidates(rolesMap, role);
    var canEdit = rtCanEdit();
    var unlocked = canEdit && rtDraft && !rtDraft.pending;
    var useDraftShares = Boolean(canEdit && rtDraft && (rtDraft.dirty || editor.version !== null));
    var useDraftLean = Boolean(canEdit && rtDraft && rtDraft.dirty);
    var effectiveShares = canEdit ? rtEligibleShares(ordered, role, rtDraft ? rtDraft.values : null) : [];
    var staged = [];
    var segments = [];
    var remaining = 100;
    var trackedDefaults = !useDraftShares && editor.version === null;
    ordered.forEach(function (entry) {
      var harness = entry.harness, row = entry.row, seat = entry.seat;
      var listed = Boolean(seat.listed);
      var on = Boolean(seat.on);
      var eligible = listed && on;
      var draftRow = (canEdit && rtDraft && rtHasOwn(rtDraft.values, harness)) ? rtDraft.values[harness] : null;
      var share;
      if (useDraftShares && eligible) {
        var dShare = draftRow ? rtValidShare(draftRow[role]) : null;
        share = dShare !== null ? dShare : 0;
      } else {
        share = rtValidShare(seat.share);
      }
      var flag = seat.flag;
      var cand = listed ? rtFindCandidate(cands, harness, seat.model) : null;
      var model = listed
        ? (rtNonEmpty(seat.model) || (cand ? rtNonEmpty(cand.model) : null) || t.harnessDefault)
        : (rtNonEmpty(seat.model) || t.unavailable);
      var effort = cand ? (rtNonEmpty(cand.effort) || t.harnessDefault) : t.unavailable;
      var difficulty = (useDraftLean && eligible && draftRow) ? draftRow.difficulty : row.difficulty;
      var lean = role === 'build'
        ? (rtHasOwn(RT.lean, difficulty) ? RT.lean[difficulty] : t.unavailable)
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
      staged.push({harness: harness, model: model, effort: effort, lean: lean, difficulty: difficulty,
                   value: value, note: note, live: live, seatKind: seatKind, share: share, eligible: eligible});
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
        difficulty: item.difficulty,
        value: item.value,
        note: item.note,
        live: item.seatKind === 'list_order' ? remaining > 0 : item.live,
        seatKind: item.seatKind,
        canLean: unlocked && role === 'build' && item.eligible,
        canLess: unlocked && item.eligible && rtCanBump(effectiveShares, item.harness, -5),
        canMore: unlocked && item.eligible && rtCanBump(effectiveShares, item.harness, 5)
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
    return {role: role, drawn: true, canEdit: canEdit, summary: summary, lead: lead, rule: rule,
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
      return {role: role, drawn: false, canEdit: false, summary: t.unavailable, lead: lead, rule: rule,
              segments: [], rows: [], empty: empty, errors: errors};
    }
    var entry = rolesMap[role];
    if (!entry) {
      return {role: role, drawn: false, canEdit: false, summary: t.unavailable, lead: lead, rule: rule,
              segments: [], rows: [], empty: t.emptyMissingRolePrefix + role + '.', errors: []};
    }
    var cands = Array.isArray(entry.candidates)
      ? entry.candidates.filter(function (c) { return rtIsObj(c) && typeof c.harness === 'string'; })
      : [];
    if (!cands.length) {
      return {role: role, drawn: false, canEdit: false, summary: t.noCandidates, lead: lead, rule: rule,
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
        difficulty: null,
        value: rtOrdinal(rank),
        note: rank === 1 ? t.firstPreference : t.laterPreference,
        live: rank === 1,
        seatKind: 'ordered',
        canLean: false,
        canLess: false,
        canMore: false
      };
    });
    var first = rows[0];
    var segments = [{harness: first.harness, pct: 100, label: first.model + t.first, kind: 'harness'}];
    var summary = rows.map(function (r) { return r.harness; }).join(' › ');
    return {role: role, drawn: false, canEdit: false, summary: summary, lead: lead, rule: rule,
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
      if (rtLast) rtRedraw();
    });
    return btn;
  }
  function rtLeanSelectEl(row) {
    var select = el('select', 'mc-a-rt-field mc-a-rt-lean mc-a-rt-select');
    select.setAttribute('data-field', 'lean');
    select.setAttribute('data-harness', row.harness);
    select.setAttribute('aria-label', row.harness + RT.text.leanAria);
    var validDiff = rtHasOwn(RT.lean, row.difficulty);
    if (!validDiff) {
      var missing = add(select, el('option', null, RT.text.unavailable));
      missing.setAttribute('value', '');
      missing.selected = true;
      missing.setAttribute('selected', '');
      rtDisable(missing, true);
    }
    RT.leanOrder.forEach(function (key) {
      var opt = add(select, el('option', null, RT.lean[key]));
      opt.setAttribute('value', key);
      if (validDiff && key === row.difficulty) {
        opt.selected = true;
        opt.setAttribute('selected', '');
      }
    });
    select.value = validDiff ? row.difficulty : '';
    rtDisable(select, !row.canLean);
    select.addEventListener('change', function () {
      if (select.disabled) return;
      rtSetLean(row.harness, select.value);
    });
    return select;
  }
  function rtStepBtnEl(role, harness, delta, label, ariaPrefix, enabled) {
    var btn = el('button', 'mc-a-rt-btn', label);
    btn.setAttribute('type', 'button');
    btn.setAttribute('data-step', String(delta));
    btn.setAttribute('data-role', role);
    btn.setAttribute('data-harness', harness);
    btn.setAttribute('aria-label', ariaPrefix + ' for ' + harness + ' ' + role);
    rtDisable(btn, !enabled);
    btn.addEventListener('click', function () {
      if (btn.disabled) return;
      rtBump(role, harness, delta);
    });
    return btn;
  }
  function rtLeanCtlEl(role, row) {
    var ctl = el('span', 'mc-a-rt-lean-ctl');
    ctl.setAttribute('data-ctl', 'lean');
    ctl.setAttribute('data-role', role);
    ctl.setAttribute('data-harness', row.harness);
    add(ctl, rtLeanSelectEl(row));
    return ctl;
  }
  function rtShareCtlEl(role, row, valEl) {
    var t = RT.text;
    var ctl = el('span', 'mc-a-rt-ctl');
    ctl.setAttribute('data-ctl', 'share');
    ctl.setAttribute('data-role', role);
    ctl.setAttribute('data-harness', row.harness);
    add(ctl, rtStepBtnEl(role, row.harness, -5, t.lessLabel, t.lessAria, row.canLess));
    add(ctl, valEl);
    add(ctl, rtStepBtnEl(role, row.harness, 5, t.moreLabel, t.moreAria, row.canMore));
    return ctl;
  }
  function rtRowEl(row, role, canEdit) {
    var div = el('div', 'mc-a-rt-row mc-a-rt-seat-' + row.seatKind);
    div.setAttribute('data-harness', row.harness);
    div.setAttribute('data-seat', row.seatKind);
    add(div, el('span', 'mc-a-rt-chip mc-a-rt-h-' + row.harnessCls, row.harness));
    add(div, el('span', 'mc-a-rt-field mc-a-rt-model', row.model));
    add(div, el('span', 'mc-a-rt-field mc-a-rt-effort', row.effort));
    if (canEdit && role === 'build') {
      add(div, rtLeanCtlEl(role, row));
    } else if (row.lean !== null) {
      add(div, el('span', 'mc-a-rt-field mc-a-rt-lean', row.lean));
    }
    var valEl = el('b', row.live ? 'mc-a-rt-val mc-a-rt-live' : 'mc-a-rt-val mc-a-rt-dim', row.value);
    add(div, canEdit ? rtShareCtlEl(role, row, valEl) : valEl);
    add(div, el('span', 'mc-a-rt-note', row.note));
    return div;
  }
  function rtDetailEl(rv, editable) {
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
      rv.rows.forEach(function (row) { add(rows, rtRowEl(row, rv.role, rv.canEdit)); });
    } else {
      add(detail, el('p', 'empty mc-a-rt-empty', rv.empty || ''));
    }
    if (rv.errors.length) {
      var ul = add(detail, el('ul', 'mc-a-rt-errors'));
      rv.errors.forEach(function (err) { add(ul, el('li', null, err)); });
    }
    add(detail, el('p', 'mc-a-rt-rule', rv.rule));
    add(detail, el('p', 'mc-a-rt-foot', t.footApply));
    rtActions(detail, editable);
    var rep = add(detail, el('p', 'mc-a-rt-foot mc-a-rt-report'));
    add(rep, document.createTextNode(t.footReportBefore));
    var a = add(rep, link(null, t.footReportHref));
    a.textContent = t.footReportLink;
    add(rep, document.createTextNode(t.footReportAfter));
    return detail;
  }
  function rtSend(draft, op) {
    var body = {target: 'routing', op: op, expect: draft.version};
    if (op === 'save') body.value = draft.values;
    draft.confirm = false;
    draft.pending = {id: null, expect: draft.version};
    reOut(draft, '', 'sending…');
    rtRedraw();
    ghPost('/api/settings', body, true).then(function (res) {
      if (rtDraft !== draft || !rtCanEdit() || GH.login !== draft.login) return;
      if (res.status === 202 && rtNonEmpty(res.data.id)) {
        draft.pending.id = res.data.id;
        reOut(draft, 'ok', RE.QUEUED);
      } else {
        draft.pending = null;
        var reason = res.status === 202 ? 'missing request id' : res.error || 'http-' + res.status;
        reOut(draft, 'bad', 'error: ' + reReason(reason));
      }
      rtRedraw();
    });
  }
  function rtActions(root, editable) {
    var draft = rtDraft;
    if (!draft || (!editable && !draft.out.textContent)) return;
    var foot = add(root, el('div', 're-form mc-a-rt-actions'));
    function button(parent, op, label, disabled, action) {
      var node = reButton(parent, op, label);
      rtDisable(node, disabled);
      node.addEventListener('click', function () {
        if (!node.disabled && node.isConnected && rtCanEdit() && rtDraft === draft && !draft.pending) action();
      });
    }
    if (editable) {
      var locked = !!draft.pending || draft.confirm;
      var totals = reCheck(draft.values, null).roles;
      var saved = Number.isSafeInteger(draft.version);
      var invalid = (!saved && draft.version !== null) || RT.drawnRoles.some(function (role) { return totals[role].error; });
      button(foot, 'save', 'Save', locked || !draft.dirty || invalid, function () { rtSend(draft, 'save'); });
      button(foot, 'discard', 'Discard', locked || !draft.dirty, function () {
        draft.dirty = false;
        reOut(draft, '', '');
        rtRedraw();
      });
      button(foot, 'reset', 'Reset to defaults', locked || !saved, function () {
        draft.confirm = true;
        rtRedraw();
      });
      if (draft.confirm) {
        var box = add(foot, el('span', 're-confirm'));
        add(box, el('span', null, 'Reset to tracked defaults?'));
        button(box, 'confirm-reset', 'Confirm reset', false, function () { rtSend(draft, 'reset'); });
        button(box, 'cancel-reset', 'Cancel', false, function () { draft.confirm = false; rtRedraw(); });
      }
    }
    add(foot, draft.out);
  }
  function renderMcRouting(d) {
    rtLast = d;
    if (!byId('routing')) return;
    if (!GH.started) { GH.started = true; ghStart(); }
    rtSyncDraft(d);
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
    add(wrap, rtDetailEl(cur, Boolean(cur.drawn && d.routing_editor && d.routing_editor.state === 'ok')));
  }
  (MC_SCREENS.accounts = MC_SCREENS.accounts || []).push(renderMcRouting);
