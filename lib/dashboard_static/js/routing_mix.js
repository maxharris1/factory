  var RT = __MC_ROUTING__;
  var RE = {ERRORS: RT.errors, REASONS: RT.reasons, QUEUED: RT.queued};
  var RE_WORDS = Object.assign(Object.create(null), RE.ERRORS, RE.REASONS);
  function reReason(code) { return (code && RE_WORDS[code]) || String(code || 'unknown'); }
  function reOut(f, tone, text) {
    f.out.className = tone ? 're-out ' + tone : 're-out';
    f.out.textContent = text;
  }
  function reResultOf(d, id) {
    var rows = (d && d.settings && d.settings.results) || [];
    for (var i = rows.length - 1; i >= 0; i--) {
      var row = rows[i];
      if (row && row.id === id && row.result !== 'pending') return row;
    }
    return null;
  }
  function reAppliedText(row) {
    if (row.new === 'defaults') return 'applied: tracked defaults';
    if (typeof row.new === 'string' && /^v[0-9]+$/.test(row.new)) return 'applied: saved version ' + row.new.slice(1);
    return 'applied';
  }
  function reReconciled(pending, m, row) {
    if (!m) return false;
    if (row.new === 'defaults') {
      return m.version === null || (typeof m.version === 'number' && typeof pending.expect === 'number' && m.version > pending.expect);
    }
    if (typeof row.new === 'string' && /^v[0-9]+$/.test(row.new)) {
      var target = Number(row.new.slice(1));
      return (typeof m.version === 'number' && m.version >= target) ||
        (m.version === null && Array.isArray(m.audit) && m.audit.some(function (c) { return c && typeof c.id === 'number' && c.id >= target; }));
    }
    return true;
  }
  function reTrack(f, m, d) {
    if (!f.pending) return false;
    var row = f.pending.row || reResultOf(d, f.pending.id);
    if (!row) return false;
    if (row.result === 'applied') {
      f.pending.row = row;
      if (!reReconciled(f.pending, m, row)) return false;
      f.pending = null;
      reOut(f, 'ok', reAppliedText(row));
      return true;
    }
    f.pending = null;
    reOut(f, 'bad', row.result + ': ' + reReason(row.error));
    return false;
  }
  function reButton(parent, op, text) {
    var b = add(parent, el('button', null, text));
    b.setAttribute('type', 'button');
    b.setAttribute('data-op', op);
    return b;
  }
  var RT_HARNESS = Object.create(null);
  RT.harnessClasses.forEach(function (name) { RT_HARNESS[name] = 1; });
  var RT_DRAWN = Object.create(null);
  RT.drawnRoles.forEach(function (name) { RT_DRAWN[name] = 1; });
  var RT_MODEL_TOKEN = new RegExp(RT.modelToken);
  var rtSelected = RT.roles[0];
  var rtLast = null;
  var rtDraft = null;
  var rtSlug = null;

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
  function rtMixText(mix) {
    var t = RT.text;
    if (!rtIsObj(mix)) return t.mixUnavailable;
    var version = (mix.version === undefined || typeof mix.version === 'boolean') ? null : mix.version;
    var saved = rtUtc(mix.saved_at);
    if (version !== null) {
      var named = t.mixPrefix + version + (rtNonEmpty(mix.name) ? t.mixNameOpen + mix.name + t.mixNameClose : '');
      return saved !== null ? named + t.mixSaved + saved : named + t.mixSaveTimeUnavailable;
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
  function rtRowByHarness(editor) {
    var map = Object.create(null);
    var rawRows = rtIsObj(editor) && Array.isArray(editor.rows) ? editor.rows : [];
    rawRows.forEach(function (row) {
      if (rtIsObj(row) && typeof row.harness === 'string' && !map[row.harness]) map[row.harness] = row;
    });
    return map;
  }
  function rtIsOmittedSeat(editor, role, harness) {
    var row = rtRowByHarness(editor)[harness];
    var seat = row && rtIsObj(row[role]) ? row[role] : null;
    return Boolean(seat && seat.listed && !seat.on);
  }
  function rtRowActive(row) {
    return rtIsObj(row) && typeof row.harness === 'string' && RT.roles.some(function (role) {
      return rtIsObj(row[role]) && Boolean(row[role].listed) && Boolean(row[role].on);
    });
  }
  function rtSeatEntries(rolesMap, editor, role) {
    var rawRows = rtIsObj(editor) && Array.isArray(editor.rows) ? editor.rows : [];
    var editorEntries = [];
    var byHarness = Object.create(null);
    rawRows.forEach(function (row) {
      if (!rtIsObj(row) || typeof row.harness !== 'string') return;
      var seat = row[role];
      if (!rtIsObj(seat)) return;
      var listed = Boolean(seat.listed);
      var on = Boolean(seat.on);
      if (listed && !on) return;
      if (!listed && seat.flag !== 'unlisted') return;
      if (!byHarness[row.harness]) {
        byHarness[row.harness] = {harness: row.harness, row: row, seat: seat};
        editorEntries.push(row.harness);
      }
    });
    var cands = rtSlotCandidates(rolesMap, role);
    if (!editorEntries.length && role !== 'build' && role !== 'review') {
      var overlayPool = rtIsObj(editor) && rtIsObj(editor.pools) && Array.isArray(editor.pools[role])
        ? editor.pools[role]
        : null;
      var fallbackCands = overlayPool && overlayPool.length ? overlayPool : cands;
      var seenFallback = Object.create(null);
      var firstFallback = true;
      fallbackCands.forEach(function (cand) {
        if (!rtIsObj(cand) || typeof cand.harness !== 'string' || seenFallback[cand.harness]) return;
        seenFallback[cand.harness] = true;
        var synthSeat = {
          model: cand.model || null,
          listed: true,
          on: true,
          share: firstFallback ? 100 : 0,
          flag: null
        };
        firstFallback = false;
        var synthRow = {harness: cand.harness, difficulty: 'any'};
        synthRow[role] = synthSeat;
        byHarness[cand.harness] = {harness: cand.harness, row: synthRow, seat: synthSeat, synth: true};
        editorEntries.push(cand.harness);
      });
    }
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
  function rtAdded(edit) {
    return edit ? edit.pool.filter(function (cand) {
      return !edit.base.some(function (b) { return b.harness === cand.harness; });
    }) : [];
  }
  function rtRemoved(edit) {
    return edit ? edit.base.filter(function (cand) {
      return !edit.pool.some(function (p) { return p.harness === cand.harness; });
    }) : [];
  }
  function rtPoolMembershipChanged(draft) {
    return Boolean(draft && draft.poolEdits && RT.roles.some(function (role) {
      var edit = draft.poolEdits[role];
      return Boolean(edit && (rtAdded(edit).length > 0 || rtRemoved(edit).length > 0));
    }));
  }
  function rtOrderedEntries(rolesMap, editor, role) {
    var ordered = rtSeatEntries(rolesMap, editor, role);
    var edit = rtDraft && rtDraft.poolEdits && rtDraft.poolEdits[role];
    if (!edit) return ordered;
    var byHarness = rtRowByHarness(editor);
    var seatedByHarness = Object.create(null);
    ordered.forEach(function (e) { seatedByHarness[e.harness] = e; });
    var pooled = edit.pool.map(function (cand) {
      if (seatedByHarness[cand.harness]) return seatedByHarness[cand.harness];
      var row = byHarness[cand.harness] || {harness: cand.harness, difficulty: 'any'};
      return {harness: cand.harness, row: row, added: true,
              seat: {model: cand.model, listed: true, on: true, share: 0, flag: null}};
    });
    var unlisted = ordered.filter(function (entry) {
      return !entry.seat.listed && entry.seat.flag === 'unlisted' &&
        !edit.pool.some(function (cand) { return cand.harness === entry.harness; });
    });
    return pooled.concat(unlisted);
  }
  function rtEligibleEntries(ordered) {
    return ordered.filter(function (entry) {
      return Boolean(entry.seat.listed) && Boolean(entry.seat.on);
    });
  }
  function rtIncumbent(eligible) {
    return eligible.find(function (entry) { return !entry.added; }) || null;
  }
  function rtSharesHeld(draft) {
    return Boolean(draft && (draft.sharesDirty || rtPoolMembershipChanged(draft)));
  }
  function rtKeptLean(kept, row) {
    var old = kept && rtHasOwn(kept, row.harness) ? kept[row.harness] : null;
    return old && rtHasOwn(RT.lean, old.difficulty) ? old.difficulty
      : rtHasOwn(RT.lean, row.difficulty) ? row.difficulty : 'any';
  }
  function rtBuildValues(rolesMap, editor, kept, manualShares, rawShares) {
    var values = Object.create(null);
    var rawRows = rtIsObj(editor) && Array.isArray(editor.rows) ? editor.rows : [];
    rawRows.forEach(function (row) {
      if (!rtRowActive(row) || rtHasOwn(values, row.harness)) return;
      values[row.harness] = {difficulty: rtKeptLean(kept, row)};
    });
    RT.roles.forEach(function (role) {
      var eligible = rtEligibleEntries(rtOrderedEntries(rolesMap, editor, role));
      var shares = Object.create(null);
      if (kept && manualShares && manualShares[role]) {
        var eligibleSet = Object.create(null);
        eligible.forEach(function (entry) { eligibleSet[entry.harness] = true; });
        var dropped = 0;
        Object.keys(kept).forEach(function (h) {
          if (eligibleSet[h]) return;
          var oldVal = rtValidShare(kept[h][role]);
          if (oldVal !== null && oldVal > 0) dropped += oldVal;
        });
        eligible.forEach(function (entry) {
          var key = rtRawKey(role, entry.harness);
          if (rawShares && rtHasOwn(rawShares, key)) {
            shares[entry.harness] = null;
          } else {
            var old = rtHasOwn(kept, entry.harness) ? kept[entry.harness] : null;
            var raw = old ? rtValidShare(old[role]) : null;
            shares[entry.harness] = raw !== null ? raw : 0;
          }
        });
        var manualIncumbent = rtIncumbent(eligible);
        if (manualIncumbent && dropped > 0 && shares[manualIncumbent.harness] !== null) {
          shares[manualIncumbent.harness] = Math.min(100, shares[manualIncumbent.harness] + dropped);
        }
      } else {
        var remaining = 100;
        eligible.forEach(function (entry) {
          var old = kept && rtHasOwn(kept, entry.harness) ? kept[entry.harness] : null;
          var raw = kept ? (old ? rtValidShare(old[role]) : null) : rtValidShare(entry.seat.share);
          var share = raw !== null ? Math.min(raw, remaining) : 0;
          remaining -= share;
          shares[entry.harness] = share;
        });
        var incumbent = rtIncumbent(eligible);
        if (incumbent && remaining > 0) shares[incumbent.harness] += remaining;
      }
      eligible.forEach(function (entry) {
        if (!rtHasOwn(values, entry.harness)) values[entry.harness] = {difficulty: rtKeptLean(kept, entry.row)};
        values[entry.harness][role] = shares[entry.harness];
      });
    });
    return values;
  }
  function rtRawKey(role, harness) { return role + ':' + harness; }
  function rtRoleShares(ordered, role, draft) {
    var eligible = rtEligibleEntries(ordered);
    var rawMap = draft && draft.rawShares ? draft.rawShares : null;
    var values = draft && draft.values ? draft.values : null;
    var items = eligible.map(function (entry) {
      var key = rtRawKey(role, entry.harness);
      var hasRaw = Boolean(rawMap && rtHasOwn(rawMap, key));
      var v = values && rtHasOwn(values, entry.harness) ? values[entry.harness] : null;
      var share = hasRaw ? null : (v ? rtValidShare(v[role]) : null);
      return {harness: entry.harness, share: share, raw: hasRaw ? rawMap[key] : null};
    });
    var bad = false;
    var total = 0;
    items.forEach(function (item) {
      if (item.share === null) bad = true;
      else total += item.share;
    });
    return {items: items, total: bad ? null : total, valid: !bad && total === 100};
  }
  function rtLargestPeer(items, harness) {
    var best = null;
    items.forEach(function (item) {
      if (item.harness === harness || item.share === null) return;
      if (best === null || item.share > best.share) best = item;
    });
    return best;
  }
  function rtCanBump(state, harness, delta) {
    if (!state || state.total === null || state.items.length < 2) return false;
    var cur = state.items.find(function (item) { return item.harness === harness; });
    if (!cur || cur.share === null) return false;
    if (delta < 0) return cur.share > 0;
    if (delta > 0) {
      if (cur.share >= 100) return false;
      return state.total !== 100 || (state.total - cur.share) > 0;
    }
    return false;
  }
  function rtSharesDefaults(editor) {
    return editor.version === null || editor.shares_defaults === true;
  }
  function rtMatchesSaved(rolesMap, editor, draft) {
    if (!rtIsObj(editor) || editor.state !== 'ok' || rtSharesDefaults(editor)) return false;
    if (draft.rawShares && Object.keys(draft.rawShares).length > 0) return false;
    var values = draft.values;
    var rawRows = Array.isArray(editor.rows) ? editor.rows : [];
    var seen = Object.create(null);
    for (var i = 0; i < rawRows.length; i++) {
      var row = rawRows[i];
      if (!rtRowActive(row) || seen[row.harness]) continue;
      seen[row.harness] = true;
      if (!rtHasOwn(values, row.harness) || values[row.harness].difficulty !== row.difficulty) return false;
    }
    for (var r = 0; r < RT.roles.length; r++) {
      var role = RT.roles[r];
      var eligible = rtEligibleEntries(rtOrderedEntries(rolesMap, editor, role));
      if (!eligible.length) continue;
      var hasExplicit = eligible.some(function (entry) { return rtValidShare(entry.seat.share) !== null; });
      if (!hasExplicit && role !== 'build' && role !== 'review') {
        var synthBase = draft.baseValues;
        if (!synthBase) return false;
        for (var k = 0; k < eligible.length; k++) {
          var eh = eligible[k].harness;
          var expected = rtHasOwn(synthBase, eh) ? synthBase[eh][role] : null;
          if (!rtHasOwn(values, eh) || values[eh][role] !== expected) return false;
        }
        continue;
      }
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
  function rtModelToken(value) {
    var match = typeof value === 'string' && RT_MODEL_TOKEN.exec(value);
    return Boolean(match && match[0] === value);
  }
  function rtPool(raw) {
    if (!Array.isArray(raw) || !raw.length) return null;
    var seen = Object.create(null), pool = [];
    for (var i = 0; i < raw.length; i++) {
      var c = raw[i];
      if (!rtIsObj(c) || RT.harnesses.indexOf(c.harness) < 0 || seen[c.harness] ||
          !rtModelToken(c.model) || RT.efforts.indexOf(c.effort) < 0) return null;
      seen[c.harness] = true;
      pool.push({harness: c.harness, model: c.model, effort: c.effort});
    }
    return pool;
  }
  function rtSavedOverlay(editor) {
    if (!rtIsObj(editor.pools) || (editor.name !== null &&
        (typeof editor.name !== 'string' || Array.from(editor.name).length > 120 || /[\x00-\x1f\x7f-\x9f]/.test(editor.name) ||
         editor.name.indexOf('[redacted') !== -1))) return null;
    var pools = Object.create(null);
    for (var role of Object.keys(editor.pools)) {
      var pool = rtPool(editor.pools[role]);
      if (RT.roles.indexOf(role) < 0 || !pool) return null;
      pools[role] = pool;
    }
    return {pools: pools, name: editor.name};
  }
  function rtUsableModels(editor, harness) {
    var models = [];
    if (!rtIsObj(editor.catalog) || !Array.isArray(editor.catalog[harness])) return models;
    editor.catalog[harness].forEach(function (item) {
      if (!rtIsObj(item) || !rtModelToken(item.model) || !Array.isArray(item.efforts) ||
          !RT.efforts.every(function (effort) { return item.efforts.indexOf(effort) !== -1; })) return;
      if (models.indexOf(item.model) < 0) models.push(item.model);
    });
    return models;
  }
  function rtCatalogModels(editor, cand) {
    var models = rtUsableModels(editor, cand.harness);
    if (!models.length) return null;
    if (models.indexOf(cand.model) < 0) models.unshift(cand.model);
    return models;
  }
  function rtAddChoices(data, editor) {
    return RT.harnesses.filter(function (harness) {
      return !data.pool.some(function (cand) { return cand.harness === harness; }) &&
        rtUsableModels(editor, harness).length > 0;
    });
  }
  function rtTrackedPool(role, rolesMap, editor) {
    if (role !== 'build') {
      return (RT.roleSlots[role] || []).length === 1 && rtIsObj(rolesMap[role]) ? rtPool(rolesMap[role].candidates) : null;
    }
    var cands = rtSlotCandidates(rolesMap, role);
    return rtPool(rtSeatEntries(rolesMap, editor, role)
      .filter(function (entry) { return entry.seat.listed; })
      .map(function (entry) {
        var cand = rtFindCandidate(cands, entry.harness, entry.seat.model);
        return cand && {harness: entry.harness, model: cand.model, effort: cand.effort};
      }));
  }
  function rtCurrentPool(role, rolesMap, editor) {
    if (!rtIsObj(editor) || editor.state !== 'ok') return null;
    var tracked = rtTrackedPool(role, rolesMap, editor);
    var latest = rtSavedOverlay(editor);
    var base = tracked && latest ? latest.pools[role] || tracked : null;
    if (!base) return null;
    var active = base.filter(function (cand) { return !rtIsOmittedSeat(editor, role, cand.harness); });
    return active.length ? active : base;
  }
  function rtRebase(edit, current) {
    function find(pool, harness) {
      return pool.find(function (cand) { return cand.harness === harness; }) || null;
    }
    function order(pool) {
      return pool.filter(function (cand) { return find(edit.base, cand.harness) && find(current, cand.harness); })
        .map(function (cand) { return cand.harness; }).join(' ');
    }
    var was = order(edit.base), mine = order(edit.pool), now = order(current);
    if (mine !== was && now !== was && now !== mine) return null;
    var removed = Object.create(null);
    rtRemoved(edit).forEach(function (cand) { removed[cand.harness] = true; });
    var ranked = (mine === was ? now : mine).split(' ').filter(Boolean);
    var next = 0;
    var pool = [];
    current.forEach(function (cand) {
      if (removed[cand.harness]) return;
      if (!find(edit.base, cand.harness)) { pool.push(cand); return; }
      var harness = ranked[next++];
      while (harness && removed[harness]) harness = ranked[next++];
      if (!harness) return;
      var base = find(edit.base, harness), edited = find(edit.pool, harness), latest = find(current, harness);
      if (!edited || !latest) return;
      pool.push({harness: harness,
                 model: edited.model !== base.model ? edited.model : latest.model,
                 effort: edited.effort !== base.effort ? edited.effort : latest.effort});
    });
    edit.pool.forEach(function (cand, index) {
      if (!find(edit.base, cand.harness) && !find(pool, cand.harness)) {
        pool.splice(Math.min(index, pool.length), 0, cand);
      }
    });
    return pool.length ? pool : null;
  }
  function rtEditorHasRole(editor, role) {
    var rawRows = rtIsObj(editor) && Array.isArray(editor.rows) ? editor.rows : [];
    return rawRows.some(function (row) { return rtIsObj(row) && rtIsObj(row[role]); });
  }
  function rtMove(flows, role, from, to, amount) {
    if (!flows || !flows[role] || !from || !to) return;
    [[from, to, amount], [to, from, -amount]].forEach(function (edge) {
      var out = flows[role][edge[0]] = flows[role][edge[0]] || Object.create(null);
      out[edge[1]] = (out[edge[1]] || 0) + edge[2];
    });
  }
  function rtSameValues(a, b) {
    var harnesses = Object.keys(a).sort();
    return harnesses.join(' ') === Object.keys(b).sort().join(' ') && harnesses.every(function (harness) {
      return ['difficulty'].concat(RT.roles).every(function (field) { return a[harness][field] === b[harness][field]; });
    });
  }
  function rtReturnLostShares(rolesMap, editor) {
    if (!rtDraft.sharesDirty || rtDraft.version !== editor.version || !rtDraft.flows || !rtDraft.baseValues) return;
    var base = rtBuildValues(rolesMap, editor, rtDraft.baseValues);
    rtDraft.baseValues = base;
    var values = Object.create(null);
    Object.keys(rtDraft.values).forEach(function (harness) { values[harness] = Object.assign({}, rtDraft.values[harness]); });
    var lost = false;
    RT.roles.forEach(function (role) {
      var flows = rtDraft.flows[role];
      if (!flows) return;
      Object.keys(values).forEach(function (gone) {
        if (!rtHasOwn(values[gone], role) || (rtHasOwn(base, gone) && rtHasOwn(base[gone], role))) return;
        lost = true;
        var edges = flows[gone] || Object.create(null);
        var donors = Object.keys(edges).filter(function (harness) { return edges[harness] < 0; });
        Object.keys(edges).filter(function (harness) { return edges[harness] > 0; }).forEach(function (taker) {
          donors.forEach(function (donor) {
            var through = Math.min(edges[taker], -edges[donor]);
            if (through <= 0) return;
            rtMove(rtDraft.flows, role, gone, taker, -through);
            rtMove(rtDraft.flows, role, donor, gone, -through);
            rtMove(rtDraft.flows, role, donor, taker, through);
          });
        });
        donors.forEach(function (donor) {
          values[donor][role] += -edges[donor];
          values[gone][role] += edges[donor];
        });
        if (role === 'build' && rtHasOwn(base, gone)) {
          values[gone].difficulty = base[gone].difficulty;
        }
        Object.keys(edges).forEach(function (harness) { delete flows[harness][gone]; });
        delete flows[gone];
      });
    });
    if (!lost) return;
    rtDraft.values = rtBuildValues(rolesMap, editor, values);
    rtDraft.sharesDirty = !rtSameValues(rtDraft.values, base);
  }
  function rtRebaseEdits(d) {
    var rolesMap = rtRolesMap(d.routing);
    var editor = d.routing_editor;
    var lost = false, dropped = false;
    Object.keys(rtDraft.poolEdits).forEach(function (role) {
      var edit = rtDraft.poolEdits[role];
      var current = rtCurrentPool(role, rolesMap, editor);
      var rebased = current && (JSON.stringify(current) === JSON.stringify(edit.base) ? edit.pool : rtRebase(edit, current));
      if (!rebased) lost = true;
      var pool = rebased && rebased.filter(function (cand) {
        return current.some(function (c) { return c.harness === cand.harness; }) ||
          rtUsableModels(editor, cand.harness).indexOf(cand.model) >= 0;
      });
      if (pool && pool.length < rebased.length) dropped = true;
      if (!pool || JSON.stringify(pool) === JSON.stringify(current)) delete rtDraft.poolEdits[role];
      else rtDraft.poolEdits[role] = {base: current, pool: pool};
    });
    rtReturnLostShares(rolesMap, editor);
    if (!rtDraft.sharesTouched && !rtPoolMembershipChanged(rtDraft) && !Object.keys(rtDraft.rawShares || {}).length) {
      rtDraft.sharesDirty = false;
    }
    rtDraft.dirty = rtDraft.sharesDirty || Object.keys(rtDraft.poolEdits).length > 0 || rtNameChanged(rtDraft);
    if (lost) reOut(rtDraft, 'bad', RT.text.poolConflict);
    else if (dropped) reOut(rtDraft, 'bad', RT.text.addLost);
  }
  function rtPoolDraft(role, rolesMap, editor) {
    if (!rtCanEdit() || !rtDraft || !rtDraft.overlay) return null;
    var current = rtCurrentPool(role, rolesMap, editor);
    if (!current) return null;
    var edit = rtDraft.poolEdits[role];
    var pool = edit ? edit.pool : current;
    var models = pool.map(function (cand) { return rtCatalogModels(editor, cand); });
    if (models.some(function (choices) { return !choices; })) return null;
    return {pool: pool, models: models, base: edit ? edit.base : pool};
  }
  function rtRefreshDirty() {
    if (!rtDraft || !rtLast) return;
    var editor = rtLast.routing_editor;
    var rolesMap = rtRolesMap(rtLast.routing);
    var memChanged = rtPoolMembershipChanged(rtDraft);
    var hasRaw = rtDraft.rawShares && Object.keys(rtDraft.rawShares).length > 0;
    rtDraft.sharesDirty = Boolean(
      hasRaw || memChanged ||
      (rtDraft.sharesTouched && (rtDraft.version !== editor.version || !rtMatchesSaved(rolesMap, editor, rtDraft)))
    );
    rtDraft.dirty = rtDraft.sharesDirty || Object.keys(rtDraft.poolEdits).length > 0 || rtNameChanged(rtDraft);
  }
  function rtNameChanged(draft) { return Boolean(draft.overlay) && draft.name.value !== (draft.overlay.name || ''); }
  function rtNameBlocked(draft) {
    return rtNameChanged(draft) && !rtSendsShares(draft) && !Object.keys(draft.poolEdits).length &&
      !draft.savedShares && !Object.keys(draft.overlay.pools).length;
  }
  function rtNameInput() {
    var t = RT.text;
    var input = el('input', 'mc-a-rt-field mc-a-rt-name');
    input.setAttribute('type', 'text');
    input.setAttribute('maxlength', '120');
    input.setAttribute('autocomplete', 'off');
    input.setAttribute('data-field', 'mix-name');
    input.setAttribute('aria-label', t.nameAria);
    input.addEventListener('input', function () {
      if (!rtCanEdit() || !rtDraft || rtDraft.name !== input || rtDraft.pending) return;
      rtRefreshDirty();
      rtRedraw();
    });
    return input;
  }
  function rtSavePool(role, data, pool) {
    if (JSON.stringify(data.base) === JSON.stringify(pool)) delete rtDraft.poolEdits[role];
    else rtDraft.poolEdits[role] = {base: data.base, pool: pool};
    rtRefreshDirty();
    reOut(rtDraft, '', '');
    rtRedraw();
  }
  function rtEditPool(role, harness, field, value) {
    if (!rtCanEdit() || !rtLast || !rtDraft || rtDraft.pending || rtDraft.confirm ||
        RT.roles.indexOf(role) < 0) return;
    var editor = rtLast.routing_editor;
    var rolesMap = rtRolesMap(rtLast.routing);
    var data = rtPoolDraft(role, rolesMap, editor);
    if (!data) return;
    var index = data.pool.findIndex(function (cand) { return cand.harness === harness; });
    if (field === 'add') {
      if (index >= 0 || rtAddChoices(data, editor).indexOf(harness) < 0) return;
      var newPool = data.pool.concat({
        harness: harness,
        model: rtUsableModels(editor, harness)[0],
        effort: data.pool[data.pool.length - 1].effort
      });
      if (!rtHasOwn(rtDraft.values, harness)) {
        var existingRow = rtRowByHarness(editor)[harness];
        rtDraft.values[harness] = {difficulty: existingRow && rtHasOwn(RT.lean, existingRow.difficulty) ? existingRow.difficulty : 'any'};
      }
      rtDraft.values[harness][role] = 0;
      delete rtDraft.rawShares[rtRawKey(role, harness)];
      rtDraft.touchedRoles[role] = true;
      rtSavePool(role, data, newPool);
      rtFocusNewRowModel(role, harness);
      return;
    }
    if (index < 0) return;
    var pool = data.pool.slice();
    var cand = pool[index];
    if (field === 'remove') {
      if (pool.length <= 1) return;
      var freed = rtHasOwn(rtDraft.values, harness) ? (rtValidShare(rtDraft.values[harness][role]) || 0) : 0;
      pool.splice(index, 1);
      if (rtHasOwn(rtDraft.values, harness)) delete rtDraft.values[harness][role];
      delete rtDraft.rawShares[rtRawKey(role, harness)];
      if (freed > 0) {
        var best = null;
        var bestShare = -1;
        pool.forEach(function (c) {
          var s = rtHasOwn(rtDraft.values, c.harness) ? (rtValidShare(rtDraft.values[c.harness][role]) || 0) : 0;
          if (s > bestShare) { bestShare = s; best = c.harness; }
        });
        if (best) {
          if (!rtHasOwn(rtDraft.values, best)) rtDraft.values[best] = {difficulty: 'any'};
          rtDraft.values[best][role] = Math.min(100, (rtValidShare(rtDraft.values[best][role]) || 0) + freed);
          delete rtDraft.rawShares[rtRawKey(role, best)];
        }
      }
      rtDraft.touchedRoles[role] = true;
      rtDraft.sharesTouched = true;
      rtSavePool(role, data, pool);
      return;
    }
    if (field === 'move') {
      var next = index + (value === 'up' ? -1 : value === 'down' ? 1 : 0);
      if (next < 0 || next >= pool.length || next === index) return;
      pool[index] = pool[next];
      pool[next] = cand;
    } else if (field === 'model' && data.models[index].indexOf(value) !== -1) {
      pool[index] = {harness: harness, model: value, effort: cand.effort};
    } else if (field === 'effort' && RT.efforts.indexOf(value) !== -1) {
      pool[index] = {harness: harness, model: cand.model, effort: value};
    } else {
      return;
    }
    rtSavePool(role, data, pool);
  }
  function rtFocusNewRowModel(role, harness) {
    var select = rtFind(byId('routing'), function (node) {
      return node.tagName && node.tagName.toLowerCase() === 'select' && node.getAttribute('data-role') === role &&
        node.getAttribute('data-harness') === harness && node.getAttribute('data-field') === 'model';
    });
    if (select) select.focus();
  }
  function rtFocusShareInput(role, harness, selStart, selEnd) {
    var input = rtFind(byId('routing'), function (node) {
      return node.tagName && node.tagName.toLowerCase() === 'input' && node.getAttribute('data-role') === role &&
        node.getAttribute('data-harness') === harness && node.getAttribute('data-field') === 'share';
    });
    if (input) {
      input.focus();
      if (typeof selStart === 'number' && typeof input.setSelectionRange === 'function') {
        try { input.setSelectionRange(selStart, typeof selEnd === 'number' ? selEnd : selStart); } catch (_e) {}
      }
    }
  }
  function rtFind(node, pred) {
    if (!node) return null;
    if (pred(node)) return node;
    for (var i = 0; i < node.children.length; i++) {
      var found = rtFind(node.children[i], pred);
      if (found) return found;
    }
    return null;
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
      rtDraft = {login: GH.login, dirty: false, pending: null, confirm: false, out: el('span', 're-out'),
        name: rtNameInput()};
      rtDraft.out.setAttribute('role', 'status');
    }
    if (rtDraft.pending) return;
    if (rtDraft.dirty) rtRebaseEdits(d);
    if (rtDraft.confirm) return;
    if (!rtDraft.dirty) {
      rtDraft.version = editor.version;
      rtDraft.overlay = rtSavedOverlay(editor);
      rtDraft.poolEdits = Object.create(null);
      rtDraft.rawShares = Object.create(null);
      rtDraft.manualShares = Object.create(null);
      rtDraft.touchedRoles = Object.create(null);
      rtDraft.sharesDirty = false;
      rtDraft.sharesTouched = false;
      rtDraft.sharesDefaults = rtSharesDefaults(editor);
      rtDraft.savedShares = rtIsObj(editor.shares) ? editor.shares : null;
      var seed = rtDraft.overlay ? rtDraft.overlay.name || '' : '';
      if (rtDraft.name.value !== seed) rtDraft.name.value = seed;
    }
    var kept = rtSharesHeld(rtDraft) ? rtDraft.values : null;
    rtDraft.values = rtBuildValues(rtRolesMap(d.routing), editor, kept, rtDraft.manualShares, rtDraft.rawShares);
    if (!rtDraft.sharesDirty) {
      rtDraft.baseValues = rtBuildValues(rtRolesMap(d.routing), editor, kept);
      rtDraft.flows = Object.create(null);
      RT.roles.forEach(function (role) { rtDraft.flows[role] = Object.create(null); });
    }
  }
  function rtRedraw() {
    keepPlace(function () { renderMcRouting(rtLast); });
  }
  function rtBump(role, harness, delta) {
    if (!rtCanEdit() || !rtLast || RT.roles.indexOf(role) < 0) return;
    var editor = rtLast.routing_editor;
    if (!rtIsObj(editor) || editor.state !== 'ok') return;
    var draft = rtDraft;
    if (!draft || draft.pending || draft.confirm) return;
    var ordered = rtOrderedEntries(rtRolesMap(rtLast.routing), editor, role);
    var state = rtRoleShares(ordered, role, draft);
    if (!rtCanBump(state, harness, delta)) return;
    var cur = state.items.find(function (item) { return item.harness === harness; });
    if (!rtHasOwn(draft.values, harness)) draft.values[harness] = {difficulty: 'any'};
    if (state.total === 100) {
      if (delta < 0) {
        var downStep = Math.min(-delta, cur.share);
        var peer = rtLargestPeer(state.items, harness);
        if (!peer || downStep <= 0) return;
        draft.values[harness][role] = cur.share - downStep;
        draft.values[peer.harness][role] = peer.share + downStep;
        rtMove(draft.flows, role, harness, peer.harness, downStep);
      } else {
        var otherTotal = state.total - cur.share;
        var upStep = Math.min(delta, 100 - cur.share, otherTotal);
        if (upStep <= 0) return;
        var peers = state.items.filter(function (item) { return item.harness !== harness && item.share > 0; })
          .sort(function (a, b) { return b.share - a.share; });
        var need = upStep;
        peers.forEach(function (p) {
          if (need <= 0) return;
          var take = Math.min(need, p.share);
          draft.values[p.harness][role] = p.share - take;
          rtMove(draft.flows, role, p.harness, harness, take);
          need -= take;
        });
        draft.values[harness][role] = cur.share + (upStep - need);
      }
    } else {
      draft.values[harness][role] = Math.max(0, Math.min(100, cur.share + delta));
    }
    draft.confirm = false;
    if (state.total === 100 && draft.manualShares) delete draft.manualShares[role];
    draft.touchedRoles[role] = true;
    draft.sharesTouched = true;
    rtRefreshDirty();
    reOut(draft, '', '');
    rtRedraw();
  }
  function rtSetShare(role, harness, rawText, selStart, selEnd) {
    if (!rtCanEdit() || !rtLast || RT.roles.indexOf(role) < 0) return;
    var draft = rtDraft;
    if (!draft || draft.pending || draft.confirm) return;
    if (!rtHasOwn(draft.values, harness)) draft.values[harness] = {difficulty: 'any'};
    var key = rtRawKey(role, harness);
    var trimmed = String(rawText).trim();
    if (/^[0-9]+$/.test(trimmed)) {
      var parsed = Number(trimmed);
      if (parsed >= 0 && parsed <= 100) {
        delete draft.rawShares[key];
        draft.values[harness][role] = parsed;
      } else {
        draft.rawShares[key] = rawText;
        draft.values[harness][role] = null;
      }
    } else {
      draft.rawShares[key] = rawText;
      draft.values[harness][role] = null;
    }
    draft.confirm = false;
    if (!draft.manualShares) draft.manualShares = Object.create(null);
    draft.manualShares[role] = true;
    draft.touchedRoles[role] = true;
    draft.sharesTouched = true;
    rtRefreshDirty();
    reOut(draft, '', '');
    rtRedraw();
    rtFocusShareInput(role, harness, selStart, selEnd);
  }
  function rtSetLean(harness, difficulty) {
    if (!rtCanEdit() || !rtLast || !rtHasOwn(RT.lean, difficulty)) return;
    var editor = rtLast.routing_editor;
    if (!rtIsObj(editor) || editor.state !== 'ok') return;
    var draft = rtDraft;
    if (!draft || draft.pending || draft.confirm) return;
    var eligible = rtEligibleEntries(rtOrderedEntries(rtRolesMap(rtLast.routing), editor, 'build'));
    if (!eligible.some(function (entry) { return entry.harness === harness; })) return;
    if (!rtHasOwn(draft.values, harness)) draft.values[harness] = {difficulty: difficulty};
    else draft.values[harness].difficulty = difficulty;
    draft.confirm = false;
    draft.sharesTouched = true;
    rtRefreshDirty();
    reOut(draft, '', '');
    rtRedraw();
  }
  function rtDrawnRoleView(role, rolesMap, errors, editor) {
    var t = RT.text;
    var qa = role === 'qa';
    var lead = qa ? t.qaLead : t.drawnLeadPrefix + role + t.drawnLeadSuffix;
    var rule = RT.rules[role] || RT.rules.build;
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
    var pool = rtPoolDraft(role, rolesMap, editor);
    var synthOnly = !rtEditorHasRole(editor, role);
    var canEdit = rtCanEdit() && (!synthOnly || Boolean(pool));
    var unlocked = canEdit && rtDraft && !rtDraft.pending;
    var canChange = Boolean(pool && unlocked && !rtDraft.confirm);
    var edit = rtDraft && rtDraft.poolEdits && rtDraft.poolEdits[role];
    var shown = pool ? pool.pool : edit ? edit.pool : null;
    var useDraftLean = Boolean(canEdit && rtDraft && rtSharesHeld(rtDraft));
    var useDraftShares = useDraftLean || Boolean(canEdit && rtDraft && (!rtSharesDefaults(editor) || (role !== 'build' && role !== 'review')));
    var shareState = canEdit ? rtRoleShares(ordered, role, rtDraft) : null;
    var staged = [];
    var segments = [];
    var remaining = 100;
    var trackedDefaults = !useDraftShares && rtSharesDefaults(editor);
    var eligibleCount = rtEligibleEntries(ordered).length;
    ordered.forEach(function (entry) {
      var harness = entry.harness, row = entry.row, seat = entry.seat;
      var listed = Boolean(seat.listed);
      var on = Boolean(seat.on);
      var eligible = listed && on;
      var draftRow = (canEdit && rtDraft && rtHasOwn(rtDraft.values, harness)) ? rtDraft.values[harness] : null;
      var rawKey = rtRawKey(role, harness);
      var hasRaw = Boolean(canEdit && rtDraft && rtDraft.rawShares && rtHasOwn(rtDraft.rawShares, rawKey));
      var share;
      if (useDraftShares && eligible) {
        if (hasRaw) share = null;
        else {
          var dShare = draftRow ? rtValidShare(draftRow[role]) : null;
          share = dShare !== null ? dShare : 0;
        }
      } else {
        share = rtValidShare(seat.share);
      }
      var cand = listed ? rtFindCandidate(cands, harness, seat.model) : null;
      var model = listed
        ? (rtNonEmpty(seat.model) || (cand ? rtNonEmpty(cand.model) : null) || t.harnessDefault)
        : (rtNonEmpty(seat.model) || t.unavailable);
      var effort = cand ? (rtNonEmpty(cand.effort) || t.harnessDefault) : t.unavailable;
      var poolIdx = listed && shown ? shown.findIndex(function (c) { return c.harness === harness; }) : -1;
      if (poolIdx >= 0) {
        model = shown[poolIdx].model;
        effort = shown[poolIdx].effort;
      }
      var difficulty = (useDraftLean && eligible && draftRow) ? draftRow.difficulty : row.difficulty;
      var lean = role === 'build'
        ? (rtHasOwn(RT.lean, difficulty) ? RT.lean[difficulty] : t.unavailable)
        : null;
      var seatKind, value, note, live;
      if (listed && on && share !== null && (share > 0 || trackedDefaults)) {
        seatKind = 'share';
        value = share > 0 ? share + '%' : t.underOneShare;
        note = qa ? t.qaShareNote : share > 0 ? share + t.shareOfPrefix : t.underOneNote;
        live = true;
        if (share > 0 && remaining > 0) {
          var pct = Math.min(share, remaining);
          remaining -= pct;
          segments.push({harness: harness, pct: pct, label: pct >= 20 ? model + ' · ' + share : String(share), kind: 'harness'});
        }
      } else if (listed && on && share === 0) {
        seatKind = 'fallback';
        value = '0%';
        note = qa ? t.qaFallbackNote : t.fallbackOnly;
        live = false;
      } else if (listed && on && hasRaw) {
        seatKind = 'invalid';
        value = rtDraft.rawShares[rawKey];
        note = qa ? t.qaFallbackNote : t.fallbackOnly;
        live = false;
      } else if (listed && on) {
        seatKind = 'list_order';
        value = t.listOrder;
        note = qa ? t.qaListOrderNote : t.byListOrder;
        live = false;
      } else {
        seatKind = 'unlisted';
        value = share !== null ? share + '%' : t.off;
        note = t.unlisted;
        live = false;
      }
      staged.push({
        harness: harness, model: model, effort: effort, lean: lean, difficulty: difficulty,
        value: value, note: note, live: live, seatKind: seatKind, share: share, eligible: eligible,
        rawText: hasRaw ? rtDraft.rawShares[rawKey] : (share !== null ? String(share) : ''),
        inputBad: hasRaw,
        poolIdx: poolIdx,
        poolLen: shown ? shown.length : 0,
        choices: pool && poolIdx >= 0 ? pool.models[poolIdx] : null
      });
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
        rawText: item.rawText,
        inputBad: item.inputBad,
        note: item.note,
        live: item.seatKind === 'list_order' ? remaining > 0 : item.live,
        seatKind: item.seatKind,
        choices: item.choices,
        canChange: canChange,
        canUp: Boolean(canChange && item.poolIdx > 0),
        canDown: Boolean(canChange && item.poolIdx >= 0 && item.poolIdx + 1 < item.poolLen),
        canRemove: Boolean(canChange && item.poolIdx >= 0 && eligibleCount > 1),
        canShareInput: Boolean(unlocked && !rtDraft.confirm && item.eligible),
        canLean: Boolean(unlocked && !rtDraft.confirm && role === 'build' && item.eligible),
        canLess: Boolean(unlocked && !rtDraft.confirm && item.eligible && rtCanBump(shareState, item.harness, -5)),
        canMore: Boolean(unlocked && !rtDraft.confirm && item.eligible && rtCanBump(shareState, item.harness, 5))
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
    return {
      role: role, drawn: true, canEdit: canEdit, summary: summary, lead: lead, rule: rule,
      segments: segments, rows: rows, empty: null, errors: errors,
      shareTotal: shareState ? shareState.total : null,
      shareValid: shareState ? shareState.valid : true,
      add: pool ? rtAddChoices(pool, editor) : null,
      canAdd: Boolean(canChange && eligibleCount > 0),
      addNote: eligibleCount > 0 ? null : t.addNeedsSeatPrefix + role + t.addNeedsSeatSuffix
    };
  }
  function rtQaRunner(runner) {
    var model = rtNonEmpty(runner.model);
    return model ? runner.runner + ' (' + model + ')' : runner.runner;
  }
  function rtQaProjects(projects, rolesMap) {
    var t = RT.text;
    var raw = rtIsObj(rolesMap.qa) ? rolesMap.qa.runners : null;
    var read = Array.isArray(raw);
    var byRepo = Object.create(null);
    (read ? raw : []).forEach(function (runner) {
      if (!rtIsObj(runner) || typeof runner.repo !== 'string' || typeof runner.runner !== 'string') return;
      var key = runner.repo.toLowerCase();
      (byRepo[key] = byRepo[key] || []).push(runner);
    });
    var rows = [];
    var seen = Object.create(null);
    (Array.isArray(projects) ? projects : []).forEach(function (project) {
      var repo = rtIsObj(project) ? project.repo : null;
      if (typeof repo !== 'string' || seen[repo.toLowerCase()]) return;
      seen[repo.toLowerCase()] = true;
      var runners = byRepo[repo.toLowerCase()];
      if (runners) {
        rows.push({repo: repo, state: 'configured', source: t.qaSource, order: t.qaFirst + runners.map(rtQaRunner).join(t.qaThen)});
      } else if (read && project.status === 'ok') {
        rows.push({repo: repo, state: 'disabled', source: t.qaSource, order: t.qaDisabled});
      } else {
        var reason = project.status !== 'ok' ? rtNonEmpty(project.reason) : null;
        rows.push({repo: repo, state: 'unknown', source: t.qaUnknown, order: reason || t.qaNotRead});
      }
    });
    return rows;
  }
  function rtQaPolicyEl(projects) {
    var t = RT.text;
    var box = el('div', 'mc-a-rt-qa');
    add(box, el('p', 'mc-a-rt-qa-head', t.qaPolicyHead));
    if (!projects.length) {
      add(box, el('p', 'empty', t.qaPolicyEmpty));
      return box;
    }
    var list = add(box, el('ul', 'mc-a-rt-qa-rows'));
    projects.forEach(function (p) {
      var item = add(list, el('li', 'mc-a-rt-qa-row'));
      item.setAttribute('data-state', p.state);
      item.setAttribute('data-repo', p.repo);
      add(item, el('b', 'mc-a-rt-qa-repo', p.repo));
      add(item, el('span', 'mc-a-rt-qa-src', p.source));
      add(item, el('span', 'mc-a-rt-qa-order', p.order));
    });
    return box;
  }
  function rtModel(d) {
    var routing = d.routing;
    var editor = d.routing_editor;
    var rolesMap = rtRolesMap(routing);
    var errors = rtErrors(routing);
    var roles = RT.roles.map(function (role) {
      var rv = rtDrawnRoleView(role, rolesMap, errors, editor);
      if (role === 'qa') rv.qaProjects = rtQaProjects(d.projects, rolesMap);
      return rv;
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
  function rtShareInputEl(role, row) {
    var wrap = el('span', 'mc-a-rt-share-wrap');
    var input = el('input', row.inputBad ? 'mc-a-rt-share-input is-bad' : 'mc-a-rt-share-input');
    input.setAttribute('type', 'text');
    input.setAttribute('inputmode', 'numeric');
    input.setAttribute('autocomplete', 'off');
    input.setAttribute('data-field', 'share');
    input.setAttribute('data-role', role);
    input.setAttribute('data-harness', row.harness);
    input.setAttribute('aria-label', row.harness + ' ' + role + RT.text.shareAria);
    input.value = row.rawText;
    input.setAttribute('value', row.rawText);
    rtDisable(input, !row.canShareInput);
    input.addEventListener('input', function () {
      if (input.disabled || !input.isConnected) return;
      rtSetShare(role, row.harness, input.value, input.selectionStart, input.selectionEnd);
    });
    add(wrap, input);
    add(wrap, el('span', 'mc-a-rt-pct', '%'));
    return wrap;
  }
  function rtShareCtlEl(role, row, valEl) {
    var t = RT.text;
    var ctl = el('span', 'mc-a-rt-ctl');
    ctl.setAttribute('data-ctl', 'share');
    ctl.setAttribute('data-role', role);
    ctl.setAttribute('data-harness', row.harness);
    add(ctl, rtStepBtnEl(role, row.harness, -5, t.lessLabel, t.lessAria, row.canLess));
    add(ctl, row.seatKind === 'unlisted' || row.seatKind === 'list_order' ? valEl : rtShareInputEl(role, row));
    add(ctl, rtStepBtnEl(role, row.harness, 5, t.moreLabel, t.moreAria, row.canMore));
    return ctl;
  }
  function rtPoolSelectEl(role, row, field, choices) {
    var select = el('select', 'mc-a-rt-field mc-a-rt-' + field + ' mc-a-rt-select');
    select.setAttribute('data-role', role);
    select.setAttribute('data-harness', row.harness);
    select.setAttribute('data-field', field);
    select.setAttribute('aria-label', row.harness + ' ' + role + ' ' + field);
    choices.forEach(function (value) {
      var opt = add(select, el('option', null, value));
      opt.setAttribute('value', value);
      if (value === row[field]) {
        opt.selected = true;
        opt.setAttribute('selected', '');
      }
    });
    select.value = row[field];
    rtDisable(select, !row.canChange);
    select.addEventListener('change', function () {
      if (!select.disabled && select.isConnected) rtEditPool(role, row.harness, field, select.value);
    });
    return select;
  }
  function rtMoveBtnEl(role, row, direction) {
    var up = direction === 'up';
    var btn = el('button', 'mc-a-rt-btn', up ? '↑' : '↓');
    btn.setAttribute('type', 'button');
    btn.setAttribute('data-role', role);
    btn.setAttribute('data-harness', row.harness);
    btn.setAttribute('data-move', direction);
    btn.setAttribute('aria-label', 'Move ' + row.harness + ' ' + role + ' ' + direction);
    rtDisable(btn, up ? !row.canUp : !row.canDown);
    btn.addEventListener('click', function () {
      if (!btn.disabled && btn.isConnected) rtEditPool(role, row.harness, 'move', direction);
    });
    return btn;
  }
  function rtOrderBtnsEl(role, row) {
    var ctl = el('span', 'mc-a-rt-order');
    ctl.setAttribute('data-ctl', 'order');
    ctl.setAttribute('data-role', role);
    ctl.setAttribute('data-harness', row.harness);
    add(ctl, rtMoveBtnEl(role, row, 'up'));
    add(ctl, rtMoveBtnEl(role, row, 'down'));
    return ctl;
  }
  function rtRemoveBtnEl(role, row) {
    var btn = el('button', 'mc-a-rt-btn mc-a-rt-remove', RT.text.removeLabel);
    btn.setAttribute('type', 'button');
    btn.setAttribute('data-ctl', 'remove');
    btn.setAttribute('data-role', role);
    btn.setAttribute('data-harness', row.harness);
    btn.setAttribute('aria-label', RT.text.removeAria + row.harness + ' from ' + role);
    rtDisable(btn, !row.canRemove);
    btn.addEventListener('click', function () {
      if (!btn.disabled && btn.isConnected) rtEditPool(role, row.harness, 'remove', null);
    });
    return btn;
  }
  function rtRowEl(row, role, canEdit) {
    var div = el('div', 'mc-a-rt-row mc-a-rt-seat-' + row.seatKind);
    div.setAttribute('data-harness', row.harness);
    var pooled = Boolean(row.choices && canEdit);
    if (pooled) add(div, rtOrderBtnsEl(role, row));
    add(div, el('span', 'mc-a-rt-chip mc-a-rt-h-' + row.harnessCls, row.harness));
    add(div, pooled ? rtPoolSelectEl(role, row, 'model', row.choices) : el('span', 'mc-a-rt-field mc-a-rt-model', row.model));
    add(div, pooled ? rtPoolSelectEl(role, row, 'effort', RT.efforts) : el('span', 'mc-a-rt-field mc-a-rt-effort', row.effort));
    if (canEdit && role === 'build') {
      add(div, rtLeanCtlEl(role, row));
    } else if (row.lean !== null) {
      add(div, el('span', 'mc-a-rt-field mc-a-rt-lean', row.lean));
    }
    var valEl = el('b', row.live ? 'mc-a-rt-val mc-a-rt-live' : 'mc-a-rt-val mc-a-rt-dim', row.value);
    add(div, canEdit ? rtShareCtlEl(role, row, valEl) : valEl);
    add(div, el('span', 'mc-a-rt-note', row.note));
    if (pooled) add(div, rtRemoveBtnEl(role, row));
    return div;
  }
  function rtAddEl(role, choices, enabled, note) {
    var t = RT.text;
    var group = el('div', 'mc-a-rt-add');
    group.setAttribute('role', 'group');
    group.setAttribute('data-ctl', 'add');
    group.setAttribute('data-role', role);
    group.setAttribute('aria-label', t.addAria + role);
    add(group, el('span', 'mc-a-rt-add-label', t.addLabel));
    if (!choices.length) add(group, el('p', 'mc-a-rt-add-none', t.addNone));
    else if (note) add(group, el('p', 'mc-a-rt-add-none', note));
    choices.forEach(function (harness) {
      var btn = add(group, el('button', 'mc-a-rt-btn', harness));
      btn.setAttribute('type', 'button');
      btn.setAttribute('data-ctl', 'add');
      btn.setAttribute('data-role', role);
      btn.setAttribute('data-add', harness);
      btn.setAttribute('aria-label', 'Add ' + harness + ' to ' + role);
      rtDisable(btn, !enabled);
      btn.addEventListener('click', function () {
        if (!btn.disabled && btn.isConnected) rtEditPool(role, harness, 'add', null);
      });
    });
    return group;
  }
  function rtDetailEl(rv, editable, allViews) {
    var t = RT.text;
    var detail = el('div', 'mc-a-rt-detail');
    detail.setAttribute('data-detail-role', rv.role);
    var head = add(detail, el('div', 'mc-a-rt-head'));
    add(head, el('b', 'mc-a-rt-title', rv.role));
    add(head, el('span', 'mc-a-rt-lead', rv.lead));
    if (rv.qaProjects) add(detail, rtQaPolicyEl(rv.qaProjects));
    if (rv.segments.length) {
      var bar = add(detail, el('div', 'mc-a-rt-bar mc-a-rt-bar-lg'));
      bar.setAttribute('aria-hidden', 'true');
      rv.segments.forEach(function (seg) { add(bar, rtSegEl(seg, true)); });
    }
    if (rv.rows.length) {
      var rows = add(detail, el('div', 'mc-a-rt-rows'));
      rv.rows.forEach(function (row) { add(rows, rtRowEl(row, rv.role, rv.canEdit)); });
      if (rv.canEdit && !rv.shareValid) {
        var totalText = rv.shareTotal === null
          ? t.totalPrefix + 'invalid' + t.totalBadSuffix
          : t.totalPrefix + rv.shareTotal + '%' + t.totalBadSuffix;
        var totalEl = add(detail, el('p', 'mc-a-rt-total is-bad', totalText));
        totalEl.setAttribute('data-rt-total', 'invalid');
      }
      if (rv.add) add(detail, rtAddEl(rv.role, rv.add, rv.canAdd, rv.addNote));
    } else {
      add(detail, el('p', 'empty mc-a-rt-empty', rv.empty || ''));
    }
    if (rv.errors.length) {
      var ul = add(detail, el('ul', 'mc-a-rt-errors'));
      rv.errors.forEach(function (err) { add(ul, el('li', null, err)); });
    }
    add(detail, el('p', 'mc-a-rt-rule', rv.rule));
    add(detail, el('p', 'mc-a-rt-foot', rv.qaProjects ? t.qaFootApply : t.footApply));
    rtActions(detail, editable, allViews);
    var rep = add(detail, el('p', 'mc-a-rt-foot mc-a-rt-report'));
    add(rep, document.createTextNode(t.footReportBefore));
    var a = add(rep, link(null, t.footReportHref));
    a.textContent = t.footReportLink;
    add(rep, document.createTextNode(t.footReportAfter));
    if (rtCanEdit() && rtIsObj(rtLast.routing_editor) && rtLast.routing_editor.state === 'ok') {
      add(detail, rtSlugEl());
      add(detail, rtCatalogEl(rtLast));
    }
    return detail;
  }
  function rtSendsShares(draft) {
    return rtSharesHeld(draft) || Boolean(draft.poolEdits.build && !draft.sharesDefaults);
  }
  function rtPayloadValues(rolesMap, editor, draft) {
    var payload = Object.create(null);
    RT.roles.forEach(function (role) {
      if (role !== 'build' && role !== 'review' && !rtEditorHasRole(editor, role) && !(draft.touchedRoles && draft.touchedRoles[role])) {
        return;
      }
      var eligible = rtEligibleEntries(rtOrderedEntries(rolesMap, editor, role));
      eligible.forEach(function (entry) {
        var h = entry.harness;
        var v = rtHasOwn(draft.values, h) ? draft.values[h] : null;
        if (!rtHasOwn(payload, h)) {
          payload[h] = {difficulty: v && rtHasOwn(RT.lean, v.difficulty) ? v.difficulty : 'any'};
        }
        payload[h][role] = v && rtValidShare(v[role]) !== null ? v[role] : 0;
      });
    });
    return payload;
  }
  function rtSend(draft, op) {
    var body = {target: 'routing', op: op, expect: draft.version};
    if (op === 'save') {
      var rolesMap = rtRolesMap(rtLast.routing);
      var editor = rtLast.routing_editor;
      var renamed = rtNameChanged(draft);
      body.value = rtSendsShares(draft) ? rtPayloadValues(rolesMap, editor, draft) : null;
      if (Object.keys(draft.poolEdits).length || renamed) {
        var pools = Object.assign(Object.create(null), draft.overlay.pools);
        Object.keys(draft.poolEdits).forEach(function (role) { pools[role] = draft.poolEdits[role].pool; });
        body.pools = pools;
        if (body.value === null && !Object.keys(pools).length) body.value = draft.savedShares;
        var name = renamed ? draft.name.value.trim() || null : draft.overlay.name;
        if (name !== null) body.name = name;
      }
    }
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
  function rtActiveModels(d) {
    var used = Object.create(null);
    var rolesMap = rtRolesMap(d.routing);
    var editor = d.routing_editor;
    if (!rtIsObj(editor) || editor.state !== 'ok') return used;
    RT.roles.forEach(function (role) {
      var pool = rtCurrentPool(role, rolesMap, editor) || [];
      pool.forEach(function (cand) {
        var key = cand.harness + ':' + cand.model;
        if (!used[key]) used[key] = [];
        if (used[key].indexOf(role) < 0) used[key].push(role);
      });
    });
    return used;
  }
  function rtSlugSync(d) {
    if (!rtCanEdit() || (rtSlug && rtSlug.login !== GH.login)) rtSlug = null;
    var flight = rtSlug && rtSlug.flight;
    if (!flight || flight.id === null) return;
    var row = reResultOf(d, flight.id);
    if (!row || (row.field !== 'add-model' && row.field !== 'remove-model')) return;
    rtSlug.flight = null;
    if (row.result === 'applied') {
      var verb = flight.op === 'remove-model' ? ' removed from ' : ' added for ';
      reOut(rtSlug, 'ok', 'applied: ' + flight.model + verb + flight.harness);
    } else {
      reOut(rtSlug, 'bad', row.result + ': ' + reReason(row.error));
    }
  }
  function rtSlugSend(slug, op, harness, model) {
    var reqOp = op || 'add-model';
    var reqHarness = harness || slug.harness.value;
    var reqModel = model !== undefined ? model : slug.input.value;
    var flight = {id: null, op: reqOp, harness: reqHarness, model: reqModel};
    slug.flight = flight;
    reOut(slug, '', 'sending…');
    rtRedraw();
    var body = {target: 'routing', op: reqOp, harness: flight.harness, model: flight.model};
    ghPost('/api/settings', body, true).then(function (res) {
      if (rtSlug !== slug || !rtCanEdit() || GH.login !== slug.login) return;
      if (res.status === 202 && rtNonEmpty(res.data.id)) {
        flight.id = res.data.id;
        reOut(slug, 'ok', RE.QUEUED);
      } else {
        slug.flight = null;
        var reason = res.status === 202 ? 'missing request id' : res.error || 'http-' + res.status;
        reOut(slug, 'bad', 'error: ' + reReason(reason));
      }
      rtRedraw();
    });
  }
  function rtSlugNew() {
    var t = RT.text;
    var slug = {login: GH.login, flight: null, harness: el('select', 'mc-a-rt-field mc-a-rt-select'),
      input: el('input', 'mc-a-rt-field mc-a-rt-slug-model'), button: el('button', 'mc-a-rt-btn', 'Add'),
      out: el('span', 're-out')};
    slug.harness.setAttribute('aria-label', t.addModelHarness);
    RT.harnesses.forEach(function (harness) {
      add(slug.harness, el('option', null, harness)).setAttribute('value', harness);
    });
    slug.harness.value = RT.harnesses[0];
    slug.harness.addEventListener('change', function () {
      if (rtLast) rtRedraw();
    });
    slug.input.setAttribute('type', 'text');
    slug.input.setAttribute('autocomplete', 'off');
    slug.input.setAttribute('data-field', 'add-model');
    slug.input.setAttribute('aria-label', t.addModelSlug);
    slug.input.addEventListener('input', function () { rtSlugButton(slug); });
    slug.button.setAttribute('type', 'button');
    slug.button.setAttribute('data-op', 'add-model');
    slug.button.addEventListener('click', function () {
      if (!slug.button.disabled && slug.button.isConnected && rtCanEdit() && rtSlug === slug && !slug.flight &&
          slug.input.value) rtSlugSend(slug, 'add-model', slug.harness.value, slug.input.value);
    });
    slug.out.setAttribute('role', 'status');
    return slug;
  }
  function rtSlugButton(slug) { rtDisable(slug.button, !slug.input.value || !!slug.flight); }
  function rtSlugEl() {
    if (!rtSlug) rtSlug = rtSlugNew();
    var row = el('div', 'mc-a-rt-slug');
    row.setAttribute('role', 'group');
    row.setAttribute('data-ctl', 'add-model');
    row.setAttribute('aria-label', RT.text.addModelAria);
    add(row, el('span', 'mc-a-rt-add-label', RT.text.addModelLabel));
    [rtSlug.harness, rtSlug.input, rtSlug.button, rtSlug.out].forEach(function (node) { add(row, node); });
    rtSlugButton(rtSlug);
    return row;
  }
  function rtCatalogEl(d) {
    if (!rtSlug) rtSlug = rtSlugNew();
    var t = RT.text;
    var harness = rtSlug.harness.value;
    var editor = d.routing_editor;
    var models = rtUsableModels(editor, harness);
    var active = rtActiveModels(d);
    var box = el('div', 'mc-a-rt-catalog');
    box.setAttribute('role', 'group');
    box.setAttribute('data-ctl', 'catalog-models');
    box.setAttribute('data-harness', harness);
    box.setAttribute('aria-label', t.catalogLabel + harness);
    add(box, el('span', 'mc-a-rt-add-label', t.catalogLabel + harness));
    if (!models.length) {
      add(box, el('span', 'mc-a-rt-add-none', t.catalogEmpty));
      return box;
    }
    models.forEach(function (model) {
      var usedIn = active[harness + ':' + model] || [];
      var inUse = usedIn.length > 0;
      var chip = add(box, el('span', inUse ? 'mc-a-rt-cat-chip is-in-use' : 'mc-a-rt-cat-chip'));
      chip.setAttribute('data-harness', harness);
      chip.setAttribute('data-model', model);
      add(chip, el('span', null, model));
      if (inUse) add(chip, el('span', 'mc-a-rt-cat-use', t.inUseTag));
      var del = add(chip, el('button', 'mc-a-rt-cat-del', '×'));
      del.setAttribute('type', 'button');
      del.setAttribute('data-op', 'remove-model');
      del.setAttribute('data-harness', harness);
      del.setAttribute('data-model', model);
      del.setAttribute('aria-label', t.removeModelAria + model + ' from ' + harness);
      del.setAttribute('title', inUse ? t.inUseTitle + usedIn.join(', ') : t.removeModelAria + model);
      rtDisable(del, inUse || Boolean(rtSlug.flight));
      del.addEventListener('click', function () {
        if (!del.disabled && del.isConnected && rtCanEdit() && rtSlug && !rtSlug.flight) {
          rtSlugSend(rtSlug, 'remove-model', harness, model);
        }
      });
    });
    return box;
  }
  function rtActions(root, editable, allViews) {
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
      var saved = Number.isSafeInteger(draft.version);
      var badRole = (allViews || []).find(function (rv) { return rv.rows.length > 0 && !rv.shareValid; });
      var invalid = (!saved && draft.version !== null) || (rtSendsShares(draft) && Boolean(badRole)) ||
        rtNameBlocked(draft);
      if (draft.overlay) {
        add(foot, el('span', 'mc-a-rt-add-label', RT.text.nameLabel));
        rtDisable(add(foot, draft.name), locked);
      }
      button(foot, 'save', 'Save', locked || !draft.dirty || invalid, function () { rtSend(draft, 'save'); });
      button(foot, 'discard', 'Discard', locked || !draft.dirty, function () {
        draft.dirty = false;
        draft.rawShares = Object.create(null);
        draft.manualShares = Object.create(null);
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
    if (editable && rtNameBlocked(draft)) add(foot, el('p', 'mc-a-rt-hint', RT.text.nameNeedsChange));
  }
  function renderMcRouting(d) {
    rtLast = d;
    if (!byId('routing')) return;
    if (!GH.started) { GH.started = true; ghStart(); }
    rtSyncDraft(d);
    rtSlugSync(d);
    var input = [rtSlug && rtSlug.input, rtDraft && rtDraft.name].find(function (node) {
      return node && document.activeElement === node;
    });
    var caret = input ? {input: input, start: input.selectionStart, end: input.selectionEnd} : null;
    var vnFocus = typeof vnCaptureFocus === 'function' ? vnCaptureFocus(byId('mc-venue')) : null;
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
    add(wrap, rtDetailEl(cur, Boolean(d.routing_editor && d.routing_editor.state === 'ok' && cur.canEdit), view.roles));
    if (typeof renderMcVenue === 'function') renderMcVenue(d, vnFocus);
    mcAccountRestore(caret);
  }
  (MC_SCREENS.accounts = MC_SCREENS.accounts || []).push(renderMcRouting);
