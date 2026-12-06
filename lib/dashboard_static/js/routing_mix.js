  var RT = __MC_ROUTING__;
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
  function rtSeatEntries(rolesMap, editor, role) {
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
  function rtAdded(edit) {
    return edit ? edit.pool.filter(function (cand) {
      return !edit.base.some(function (b) { return b.harness === cand.harness; });
    }) : [];
  }
  function rtOrderedEntries(rolesMap, editor, role) {
    var ordered = rtSeatEntries(rolesMap, editor, role);
    var edit = rtDraft && rtDraft.poolEdits && rtDraft.poolEdits[role];
    if (!edit) return ordered;
    var rawRows = rtIsObj(editor) && Array.isArray(editor.rows) ? editor.rows : [];
    var added = rtAdded(edit);
    function seated(harness) {
      return ordered.find(function (e) { return e.harness === harness; }) || null;
    }
    var pooled = edit.pool.map(function (cand) {
      if (added.indexOf(cand) < 0) return seated(cand.harness);
      var row = rawRows.find(function (r) { return rtIsObj(r) && r.harness === cand.harness; });
      return {harness: cand.harness, row: row || {harness: cand.harness, difficulty: 'any'}, added: true,
              seat: {model: cand.model, listed: true, on: true, share: 0, flag: null}};
    }).filter(Boolean);
    return pooled.concat(ordered.filter(function (entry) {
      return !edit.pool.some(function (cand) { return cand.harness === entry.harness; });
    }));
  }
  function rtIncumbent(eligible) {
    return eligible.find(function (entry) { return !entry.added; }) || null;
  }
  function rtSeated(rolesMap, editor, role) {
    return Boolean(rtIncumbent(rtEligibleEntries(rtOrderedEntries(rolesMap, editor, role))));
  }
  function rtSharesHeld(draft) {
    return Boolean(draft.sharesDirty || RT.drawnRoles.some(function (role) {
      return rtAdded(draft.poolEdits[role]).length > 0;
    }));
  }
  function rtEligibleEntries(ordered) {
    return ordered.filter(function (entry) {
      return Boolean(entry.seat.listed) && Boolean(entry.seat.on);
    });
  }
  function rtKeptLean(kept, row) {
    var old = kept && rtHasOwn(kept, row.harness) ? kept[row.harness] : null;
    return old && rtHasOwn(RT.lean, old.difficulty) ? old.difficulty
      : rtHasOwn(RT.lean, row.difficulty) ? row.difficulty : 'any';
  }
  function rtBuildValues(rolesMap, editor, kept) {
    var values = Object.create(null);
    var rawRows = rtIsObj(editor) && Array.isArray(editor.rows) ? editor.rows : [];
    rawRows.forEach(function (row) {
      if (!rtRowListed(row) || rtHasOwn(values, row.harness)) return;
      values[row.harness] = {difficulty: rtKeptLean(kept, row)};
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
      var incumbent = rtIncumbent(eligible);
      if (incumbent && remaining > 0) shares[incumbent.harness] += remaining;
      eligible.forEach(function (entry) {
        if (!rtHasOwn(values, entry.harness)) values[entry.harness] = {difficulty: rtKeptLean(kept, entry.row)};
        values[entry.harness][role] = shares[entry.harness];
      });
    });
    return values;
  }
  function rtSameValues(a, b) {
    var harnesses = Object.keys(a).sort();
    return harnesses.join(' ') === Object.keys(b).sort().join(' ') && harnesses.every(function (harness) {
      return ['difficulty'].concat(RT.drawnRoles).every(function (field) { return a[harness][field] === b[harness][field]; });
    });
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
  function rtSharesDefaults(editor) {
    return editor.version === null || editor.shares_defaults === true;
  }
  function rtMatchesSaved(rolesMap, editor, values) {
    if (!rtIsObj(editor) || editor.state !== 'ok' || rtSharesDefaults(editor)) return false;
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
    return tracked && latest ? latest.pools[role] || tracked : null;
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
    var ranked = (mine === was ? now : mine).split(' ');
    var next = 0;
    var pool = current.map(function (cand) {
      if (!find(edit.base, cand.harness)) return cand;
      var harness = ranked[next++];
      var base = find(edit.base, harness), edited = find(edit.pool, harness), latest = find(current, harness);
      return {harness: harness,
              model: edited.model !== base.model ? edited.model : latest.model,
              effort: edited.effort !== base.effort ? edited.effort : latest.effort};
    });
    edit.pool.forEach(function (cand, index) {
      if (!find(edit.base, cand.harness) && !find(pool, cand.harness)) {
        pool.splice(Math.min(index, pool.length), 0, cand);
      }
    });
    return pool;
  }
  function rtApplyOp(values, op) {
    [op.harness, op.to, op.from].forEach(function (harness) {
      if (harness && !rtHasOwn(values, harness)) values[harness] = {difficulty: 'any'};
    });
    if (!op.role) {
      values[op.harness].difficulty = op.difficulty;
      return;
    }
    values[op.to][op.role] = (rtValidShare(values[op.to][op.role]) || 0) + op.amount;
    values[op.from][op.role] = (rtValidShare(values[op.from][op.role]) || 0) - op.amount;
  }
  function rtMove(flows, role, from, to, amount) {
    [[from, to, amount], [to, from, -amount]].forEach(function (edge) {
      var out = flows[role][edge[0]] = flows[role][edge[0]] || Object.create(null);
      out[edge[1]] = (out[edge[1]] || 0) + edge[2];
    });
  }
  function rtReturnLostShares(rolesMap, editor) {
    if (!rtDraft.sharesDirty || rtDraft.version !== editor.version) return;
    var base = rtBuildValues(rolesMap, editor, rtDraft.baseValues);
    rtDraft.baseValues = base;
    var values = Object.create(null);
    Object.keys(rtDraft.values).forEach(function (harness) { values[harness] = Object.assign({}, rtDraft.values[harness]); });
    var lost = false;
    RT.drawnRoles.forEach(function (role) {
      var flows = rtDraft.flows[role];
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
    rtDraft.dirty = rtDraft.sharesDirty || Object.keys(rtDraft.poolEdits).length > 0;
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
  function rtEditPool(role, harness, field, value) {
    if (!rtCanEdit() || !rtLast || !rtDraft || rtDraft.pending || rtDraft.confirm ||
        (field === 'move' && RT_DRAWN[role]) || RT.roles.indexOf(role) < 0) return;
    var editor = rtLast.routing_editor;
    var data = rtPoolDraft(role, rtRolesMap(rtLast.routing), editor);
    if (!data) return;
    var index = data.pool.findIndex(function (cand) { return cand.harness === harness; });
    if (field === 'add') {
      if (index >= 0 || rtAddChoices(data, editor).indexOf(harness) < 0 ||
          (RT_DRAWN[role] && !rtSeated(rtRolesMap(rtLast.routing), editor, role))) return;
      rtSavePool(role, data, data.pool.concat({harness: harness, model: rtUsableModels(editor, harness)[0],
                                               effort: data.pool[data.pool.length - 1].effort}));
      rtFocusNewRowModel(role, harness);
      return;
    }
    if (index < 0) return;
    var pool = data.pool.slice();
    var cand = pool[index];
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
  function rtSavePool(role, data, pool) {
    if (JSON.stringify(data.base) === JSON.stringify(pool)) delete rtDraft.poolEdits[role];
    else rtDraft.poolEdits[role] = {base: data.base, pool: pool};
    rtDraft.dirty = rtDraft.sharesDirty || Object.keys(rtDraft.poolEdits).length > 0;
    reOut(rtDraft, '', '');
    rtRedraw();
  }
  function rtFocusNewRowModel(role, harness) {
    var select = rtFind(byId('routing'), function (node) {
      return node.tagName && node.tagName.toLowerCase() === 'select' && node.getAttribute('data-role') === role &&
        node.getAttribute('data-harness') === harness && node.getAttribute('data-field') === 'model';
    });
    if (select) select.focus();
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
      rtDraft = {login: GH.login, dirty: false, pending: null, confirm: false, out: el('span', 're-out')};
      rtDraft.out.setAttribute('role', 'status');
    }
    if (rtDraft.pending) return;
    if (rtDraft.dirty) rtRebaseEdits(d);
    if (rtDraft.confirm) return;
    if (!rtDraft.dirty) {
      rtDraft.version = editor.version;
      rtDraft.overlay = rtSavedOverlay(editor);
      rtDraft.poolEdits = Object.create(null);
      rtDraft.sharesDirty = false;
      rtDraft.sharesDefaults = rtSharesDefaults(editor);
    }
    var kept = rtSharesHeld(rtDraft) ? rtDraft.values : null;
    rtDraft.values = rtBuildValues(rtRolesMap(d.routing), editor, kept);
    if (!rtDraft.sharesDirty) {
      rtDraft.baseValues = rtBuildValues(rtRolesMap(d.routing), editor, kept);
      rtDraft.flows = Object.create(null);
      RT.drawnRoles.forEach(function (role) { rtDraft.flows[role] = Object.create(null); });
    }
  }
  function rtRedraw() {
    keepPlace(function () { renderMcRouting(rtLast); });
  }
  function rtApplyEdit(op) {
    if (!rtDraft || rtDraft.pending || !rtCanEdit()) return;
    rtApplyOp(rtDraft.values, op);
    if (op.role) rtMove(rtDraft.flows, op.role, op.from, op.to, op.amount);
    rtDraft.confirm = false;
    var editor = rtLast.routing_editor;
    rtDraft.sharesDirty = rtDraft.version !== editor.version || !rtMatchesSaved(rtRolesMap(rtLast.routing), editor, rtDraft.values);
    rtDraft.dirty = rtDraft.sharesDirty || Object.keys(rtDraft.poolEdits).length > 0;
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
    rtApplyEdit({role: role, from: peer.harness, to: harness, amount: delta});
  }
  function rtSetLean(harness, difficulty) {
    if (!rtCanEdit() || !rtLast || !rtHasOwn(RT.lean, difficulty)) return;
    var editor = rtLast.routing_editor;
    if (!rtIsObj(editor) || editor.state !== 'ok') return;
    var rolesMap = rtRolesMap(rtLast.routing);
    var eligible = rtEligibleEntries(rtOrderedEntries(rolesMap, editor, 'build'));
    if (!eligible.some(function (entry) { return entry.harness === harness; })) return;
    rtApplyEdit({harness: harness, difficulty: difficulty});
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
    var pool = rtPoolDraft(role, rolesMap, editor);
    var canChange = Boolean(pool && unlocked && !rtDraft.confirm);
    var edit = rtDraft && rtDraft.poolEdits && rtDraft.poolEdits[role];
    var shown = pool ? pool.pool : edit ? edit.pool : null;
    var useDraftLean = Boolean(canEdit && rtDraft && rtSharesHeld(rtDraft));
    var useDraftShares = useDraftLean || Boolean(canEdit && rtDraft && !rtSharesDefaults(editor));
    var effectiveShares = canEdit ? rtEligibleShares(ordered, role, rtDraft ? rtDraft.values : null) : [];
    var staged = [];
    var segments = [];
    var remaining = 100;
    var trackedDefaults = !useDraftShares && rtSharesDefaults(editor);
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
                   value: value, note: note, live: live, seatKind: seatKind, share: share, eligible: eligible,
                   choices: pool && poolIdx >= 0 ? pool.models[poolIdx] : null});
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
        choices: item.choices,
        canChange: canChange,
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
    var seated = rtSeated(rolesMap, editor, role);
    return {role: role, drawn: true, canEdit: canEdit, summary: summary, lead: lead, rule: rule,
            segments: segments, rows: rows, empty: null, errors: errors,
            add: pool ? rtAddChoices(pool, editor) : null, canAdd: canChange && seated,
            addNote: seated ? null : t.addNeedsSeatPrefix + role + t.addNeedsSeatSuffix};
  }
  function rtOrderedRoleView(role, routingState, rolesMap, errors, editor) {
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
    var edit = rtDraft && rtDraft.poolEdits && rtDraft.poolEdits[role];
    if (!entry && !edit) {
      return {role: role, drawn: false, canEdit: false, summary: t.unavailable, lead: lead, rule: rule,
              segments: [], rows: [], empty: t.emptyMissingRolePrefix + role + '.', errors: []};
    }
    var cands = entry && Array.isArray(entry.candidates)
      ? entry.candidates.filter(function (c) { return rtIsObj(c) && typeof c.harness === 'string'; })
      : [];
    if (!cands.length && !edit) {
      return {role: role, drawn: false, canEdit: false, summary: t.noCandidates, lead: lead, rule: rule,
              segments: [], rows: [], empty: t.emptyOrderedPrefix + role + '.', errors: []};
    }
    var draft = rtPoolDraft(role, rolesMap, editor);
    if (draft) cands = draft.pool;
    else if (edit) cands = edit.pool;
    var unlocked = draft && !rtDraft.pending && !rtDraft.confirm;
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
        choices: draft ? draft.models[idx] : null,
        canChange: Boolean(unlocked),
        canUp: Boolean(unlocked && idx > 0),
        canDown: Boolean(unlocked && idx + 1 < cands.length),
        canLean: false,
        canLess: false,
        canMore: false
      };
    });
    var first = rows[0];
    var segments = [{harness: first.harness, pct: 100, label: first.model + t.first, kind: 'harness'}];
    var summary = rows.map(function (r) { return r.harness; }).join(' › ');
    return {role: role, drawn: false, canEdit: Boolean(draft), summary: summary, lead: lead, rule: rule,
            segments: segments, rows: rows, empty: null, errors: [],
            add: draft ? rtAddChoices(draft, editor) : null, canAdd: Boolean(unlocked)};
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
        : rtOrderedRoleView(role, routingState, rolesMap, errors, editor);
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
  function rtOrderCtlEl(role, row, valEl) {
    var ctl = el('span', 'mc-a-rt-ctl');
    ctl.setAttribute('data-ctl', 'order');
    ctl.setAttribute('data-role', role);
    ctl.setAttribute('data-harness', row.harness);
    add(ctl, rtMoveBtnEl(role, row, 'up'));
    add(ctl, valEl);
    add(ctl, rtMoveBtnEl(role, row, 'down'));
    return ctl;
  }
  function rtRowEl(row, role, canEdit) {
    var div = el('div', 'mc-a-rt-row mc-a-rt-seat-' + row.seatKind);
    div.setAttribute('data-harness', row.harness);
    add(div, el('span', 'mc-a-rt-chip mc-a-rt-h-' + row.harnessCls, row.harness));
    var pooled = row.choices && canEdit;
    add(div, pooled ? rtPoolSelectEl(role, row, 'model', row.choices) : el('span', 'mc-a-rt-field mc-a-rt-model', row.model));
    add(div, pooled ? rtPoolSelectEl(role, row, 'effort', RT.efforts) : el('span', 'mc-a-rt-field mc-a-rt-effort', row.effort));
    if (canEdit && role === 'build') {
      add(div, rtLeanCtlEl(role, row));
    } else if (row.lean !== null) {
      add(div, el('span', 'mc-a-rt-field mc-a-rt-lean', row.lean));
    }
    var valEl = el('b', row.live ? 'mc-a-rt-val mc-a-rt-live' : 'mc-a-rt-val mc-a-rt-dim', row.value);
    var ordered = pooled && row.seatKind === 'ordered';
    add(div, ordered ? rtOrderCtlEl(role, row, valEl) : canEdit ? rtShareCtlEl(role, row, valEl) : valEl);
    add(div, el('span', 'mc-a-rt-note', row.note));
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
      if (rv.add) add(detail, rtAddEl(rv.role, rv.add, rv.canAdd, rv.addNote));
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
    if (rtCanEdit() && rtIsObj(rtLast.routing_editor) && rtLast.routing_editor.state === 'ok') add(detail, rtSlugEl());
    return detail;
  }
  function rtSendsShares(draft) {
    return rtSharesHeld(draft) || Boolean(draft.poolEdits.build && !draft.sharesDefaults);
  }
  function rtSend(draft, op) {
    var body = {target: 'routing', op: op, expect: draft.version};
    if (op === 'save') {
      body.value = rtSendsShares(draft) ? draft.values : null;
      if (Object.keys(draft.poolEdits).length) {
        var pools = Object.assign(Object.create(null), draft.overlay.pools);
        Object.keys(draft.poolEdits).forEach(function (role) { pools[role] = draft.poolEdits[role].pool; });
        body.pools = pools;
        if (draft.overlay.name !== null) body.name = draft.overlay.name;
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
  function rtSlugSync(d) {
    if (!rtCanEdit() || (rtSlug && rtSlug.login !== GH.login)) rtSlug = null;
    var flight = rtSlug && rtSlug.flight;
    if (!flight || flight.id === null) return;
    var row = reResultOf(d, flight.id);
    if (!row || row.field !== 'add-model') return;
    rtSlug.flight = null;
    if (row.result === 'applied') reOut(rtSlug, 'ok', 'applied: ' + flight.model + ' added for ' + flight.harness);
    else reOut(rtSlug, 'bad', row.result + ': ' + reReason(row.error));
  }
  function rtSlugSend(slug) {
    var flight = {id: null, harness: slug.harness.value, model: slug.input.value};
    slug.flight = flight;
    reOut(slug, '', 'sending…');
    rtRedraw();
    var body = {target: 'routing', op: 'add-model', harness: flight.harness, model: flight.model};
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
    slug.input.setAttribute('type', 'text');
    slug.input.setAttribute('autocomplete', 'off');
    slug.input.setAttribute('data-field', 'add-model');
    slug.input.setAttribute('aria-label', t.addModelSlug);
    slug.input.addEventListener('input', function () { rtSlugButton(slug); });
    slug.button.setAttribute('type', 'button');
    slug.button.setAttribute('data-op', 'add-model');
    slug.button.addEventListener('click', function () {
      if (!slug.button.disabled && slug.button.isConnected && rtCanEdit() && rtSlug === slug && !slug.flight &&
          slug.input.value) rtSlugSend(slug);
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
      var rows = rtIsObj(rtLast.routing_editor) && Array.isArray(rtLast.routing_editor.rows) ? rtLast.routing_editor.rows : [];
      var invalid = (!saved && draft.version !== null) || (rtSendsShares(draft) && RT.drawnRoles.some(function (role) {
        return totals[role].error && rows.some(function (row) { return rtIsObj(row) && rtIsObj(row[role]) && row[role].listed; });
      }));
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
    rtSlugSync(d);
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
    add(wrap, rtDetailEl(cur, Boolean(d.routing_editor && d.routing_editor.state === 'ok' && (cur.drawn || cur.canEdit))));
  }
  (MC_SCREENS.accounts = MC_SCREENS.accounts || []).push(renderMcRouting);
