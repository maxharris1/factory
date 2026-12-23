  var VN = __MC_VENUE__;
  var VN_WORDS = Object.assign(Object.create(null), VN.errors, VN.reasons);
  var vnLast = null;
  var vnDraft = null;
  var vnReposOpen = null;

  function vnSession() { return (GH.login || '') + '|' + (GH.csrf || ''); }
  function vnReason(code) { return (code && VN_WORDS[code]) || String(code || 'unknown'); }
  function vnOut(d, tone, text) {
    d.out.className = tone ? 'mc-a-vn-out ' + tone : 'mc-a-vn-out';
    d.out.textContent = text;
  }
  function vnResultOf(snap, id) {
    var rows = (snap && snap.settings && snap.settings.results) || [];
    for (var i = rows.length - 1; i >= 0; i--) {
      var row = rows[i];
      if (row && row.target === 'venue' && row.id === id && row.result !== 'pending') return row;
    }
    return null;
  }
  function vnVersion(editor) {
    if (!rtIsObj(editor)) return null;
    return typeof editor.version === 'number' && Number.isSafeInteger(editor.version) ? editor.version : null;
  }
  function vnInt(v, fallback) {
    return typeof v === 'number' && Number.isSafeInteger(v) && v >= 0 && v <= 100 ? v : fallback;
  }
  function vnRolesValid(roles) {
    if (!rtIsObj(roles)) return true;
    var planOk = roles.plan === undefined || vnShareValid('plan', roles.plan);
    var buildOk = roles.build === undefined || vnShareValid('build', roles.build);
    var fixOk = roles.fix === undefined || vnShareValid('fix', roles.fix);
    return planOk && buildOk && fixOk;
  }
  function vnPctPhrase(n) {
    if (n === 0) return 'all local';
    if (n === 100) return 'all cloud';
    return String(n) + '% cloud / ' + String(100 - n) + '% local';
  }
  function vnBadgeText(n) {
    if (typeof n !== 'number' || !Number.isSafeInteger(n) || n < 0 || n > 100) return 'enter 0–100';
    if (n === 0) return 'All local';
    if (n === 100) return 'All cloud';
    return String(n) + '% cloud';
  }
  function vnModeLabel(policy, roles) {
    if (policy === 'local-only') return 'Paused (Local only)';
    if (!vnRolesValid(roles)) return 'Invalid input';
    var plan = vnInt(roles && roles.plan, 0);
    var build = vnInt(roles && roles.build, 0);
    var rawFix = roles ? roles.fix : null;
    var fix = (rawFix === null || rawFix === undefined) ? build : vnInt(rawFix, build);
    if (plan === 0 && build === 0 && fix === 0) return 'All Local';
    if (plan === 100 && build === 0 && fix === 0) return 'Plan in Cloud';
    if (plan === 50 && build === 50 && fix === 50) return '50 / 50 Split';
    if (plan === 100 && build === 100 && fix === 100) return 'Cloud First';
    return 'Custom Mix';
  }
  function vnPlainSummary(policy, roles) {
    if (policy === 'local-only') {
      return 'All cloud development is paused — every dev job runs on your local machines. QA still runs in the cloud.';
    }
    if (!vnRolesValid(roles)) {
      return 'Enter whole numbers from 0 to 100 for each stage to preview changes.';
    }
    var plan = vnInt(roles && roles.plan, 0);
    var build = vnInt(roles && roles.build, 0);
    var rawFix = roles ? roles.fix : null;
    var fix = (rawFix === null || rawFix === undefined) ? build : vnInt(rawFix, build);
    if (plan === 0 && build === 0 && fix === 0) {
      return 'All development runs on your local machines. QA runs in the cloud. ' +
        '(You can still send a single ticket to the cloud from its ticket page.)';
    }
    var fallback = policy === 'cloud-first-local-fallback'
      ? 'If cloud slots are full or unavailable, jobs fall back to your local machines.'
      : policy === 'cloud-only'
      ? 'If cloud slots are full, jobs wait in the cloud queue instead of running locally.'
      : policy === 'local-first-cloud-overflow'
      ? 'Local machines fill first, then extra jobs overflow to the cloud.'
      : '';
    var tail = fallback ? ' ' + fallback : '';
    if (plan === 100 && build === 100 && fix === 100) {
      return 'All development (plan, build, fix) runs in the cloud.' + tail;
    }
    if (plan === 100 && build === 0 && fix === 0) {
      return 'Planning runs in the cloud (100%). Building and fixing run on your local machines.' + tail;
    }
    if (build === fix) {
      return 'Plan: ' + vnPctPhrase(plan) + ' · Build & Fix: ' + vnPctPhrase(build) + '.' + tail;
    }
    return 'Plan: ' + vnPctPhrase(plan) + ' · Build: ' + vnPctPhrase(build) + ' · Fix: ' + vnPctPhrase(fix) + '.' + tail;
  }
  function vnActivePreset(draft) {
    if (!draft || draft.policy === 'local-only') return null;
    var fixFollows = draft.roles.fix === null || draft.roles.fix === undefined;
    for (var i = 0; i < VN.presets.length; i++) {
      var p = VN.presets[i];
      var fixMatch = p.fix === null ? (fixFollows || draft.roles.fix === p.build) : draft.roles.fix === p.fix;
      if (draft.roles.plan === p.plan && draft.roles.build === p.build && fixMatch) return p.id;
    }
    return null;
  }
  function vnReconciled(pending, editor, row) {
    if (!rtIsObj(editor)) return false;
    var ver = vnVersion(editor);
    if (row.new === 'defaults') {
      return ver === null || (typeof pending.expect === 'number' && ver > pending.expect);
    }
    if (typeof row.new === 'string' && /^v[0-9]+$/.test(row.new)) {
      var target = Number(row.new.slice(1));
      return (ver !== null && ver >= target) ||
        (ver === null && Array.isArray(editor.audit) && editor.audit.some(function (a) {
          return a && typeof a.id === 'number' && a.id >= target;
        }));
    }
    return true;
  }
  function vnStatusText(editor, livePolicy, liveRoles) {
    if (!rtIsObj(editor)) return VN.text.unavailable;
    var ver = vnVersion(editor);
    var saved = rtUtc(editor.saved_at);
    var policy = typeof livePolicy === 'string'
      ? livePolicy
      : (typeof editor.policy === 'string' ? editor.policy : VN.defaultPolicy);
    var roles = rtIsObj(liveRoles) ? liveRoles : (rtIsObj(editor.roles) ? editor.roles : VN.defaults);
    var mode = vnModeLabel(policy, roles);
    var base = ver !== null ? (mode + ' · ' + VN.text.versionPrefix + ver) : (mode + ' · ' + VN.text.defaults);
    return base + (saved ? ' · saved ' + saved : '');
  }
  function vnCloneRepos(raw) {
    var out = Object.create(null);
    if (!rtIsObj(raw)) return out;
    Object.keys(raw).forEach(function (repo) {
      var cfg = raw[repo];
      if (!rtIsObj(cfg)) return;
      var roles = Object.create(null);
      var rawRoles = Object.create(null);
      if (rtIsObj(cfg.roles)) {
        VN.roles.forEach(function (r) {
          if (Object.prototype.hasOwnProperty.call(cfg.roles, r)) {
            var val = cfg.roles[r];
            roles[r] = val;
            rawRoles[r] = (val === null || val === undefined) ? '' : String(val);
          }
        });
      }
      out[repo.toLowerCase()] = {
        policy: typeof cfg.policy === 'string' ? cfg.policy : null,
        roles: roles,
        rawRoles: rawRoles,
      };
    });
    return out;
  }
  function vnCustomRepoCount(repos) {
    var count = 0;
    if (!rtIsObj(repos)) return 0;
    Object.keys(repos).forEach(function (repo) {
      var cfg = repos[repo];
      if (!cfg) return;
      var hasRole = VN.editableRoles.some(function (r) {
        return Object.prototype.hasOwnProperty.call(cfg.roles, r);
      });
      if (cfg.policy || hasRole) count += 1;
    });
    return count;
  }
  function vnKnownRepos(snap, draft) {
    var seen = Object.create(null);
    var order = [];
    function push(repo) {
      if (typeof repo !== 'string') return;
      var key = repo.trim().toLowerCase();
      if (!key || seen[key]) return;
      seen[key] = 1;
      order.push(key);
    }
    (VN.targetRepos || []).forEach(push);
    ((snap && snap.projects) || []).forEach(function (p) { if (rtIsObj(p)) push(p.repo); });
    if (draft && draft.repos) Object.keys(draft.repos).forEach(push);
    return order;
  }
  function vnFreshDraft(editor, session, out) {
    var roles = Object.create(null);
    var rawRoles = Object.create(null);
    VN.roles.forEach(function (r) {
      var val = rtIsObj(editor.roles) ? editor.roles[r] : undefined;
      var resolved = val === undefined ? VN.defaults[r] : val;
      roles[r] = resolved;
      rawRoles[r] = (resolved === null || resolved === undefined) ? '' : String(resolved);
    });
    return {
      session: session,
      version: vnVersion(editor),
      policy: typeof editor.policy === 'string' ? editor.policy : VN.defaultPolicy,
      roles: roles,
      rawRoles: rawRoles,
      repos: vnCloneRepos(editor.repos),
      dirty: false,
      confirm: false,
      pending: null,
      out: out || el('span', 'mc-a-vn-out'),
    };
  }
  function vnSyncDraft(snap) {
    var editor = rtIsObj(snap && snap.venue_editor) ? snap.venue_editor : null;
    if (!editor || !rtCanEdit()) { vnDraft = null; vnReposOpen = null; return; }
    var session = vnSession();
    if (vnDraft && vnDraft.session !== session) { vnDraft = null; vnReposOpen = null; }
    if (vnDraft && vnDraft.pending) {
      var row = vnDraft.pending.row || vnResultOf(snap, vnDraft.pending.id);
      if (row) {
        if (row.result === 'applied') {
          vnDraft.pending.row = row;
          if (vnReconciled(vnDraft.pending, editor, row)) {
            vnDraft.pending = null;
            vnDraft.dirty = false;
            if (row.new === 'defaults') vnReposOpen = null;
            vnOut(vnDraft, 'ok', row.new === 'defaults' ? 'Saved: reset to all local' : 'Saved (' + row.new + ')');
          }
        } else {
          vnDraft.pending = null;
          vnOut(vnDraft, 'bad', row.result + ': ' + vnReason(row.error));
        }
      }
    }
    if (!vnDraft || (!vnDraft.dirty && !vnDraft.pending)) {
      var prevOut = vnDraft ? vnDraft.out : el('span', 'mc-a-vn-out');
      vnDraft = vnFreshDraft(editor, session, prevOut);
    }
  }
  function vnRoleDisplay(role, value) {
    if (role === 'review') return 'Local only';
    if (role === 'qa' && value === 100) return 'Always cloud';
    if (role === 'fix' && (value === null || value === undefined)) return 'Same as Build';
    var n = value === undefined ? 0 : value;
    if (n === 0) return 'All local';
    if (n === 100) return 'All cloud';
    return String(n) + '% cloud';
  }
  function vnParseInput(role, raw, allowEmptyDelete) {
    var trimmed = String(raw || '').trim();
    if (trimmed === '') {
      if (allowEmptyDelete) return {deleted: true, value: undefined};
      if (role === 'fix') return {deleted: false, value: null};
      return {deleted: false, value: NaN};
    }
    if (/^[0-9]+$/.test(trimmed)) return {deleted: false, value: Number(trimmed)};
    return {deleted: false, value: NaN};
  }
  function vnShareValid(role, v) {
    if (role === 'fix' && v === null) return true;
    return typeof v === 'number' && isFinite(v) && Math.floor(v) === v && v >= 0 && v <= 100;
  }
  function vnDraftValid(draft) {
    if (!draft || VN.policies.indexOf(draft.policy) < 0) return false;
    for (var i = 0; i < VN.roles.length; i++) {
      if (!vnShareValid(VN.roles[i], draft.roles[VN.roles[i]])) return false;
    }
    var repoKeys = Object.keys(draft.repos);
    for (var j = 0; j < repoKeys.length; j++) {
      var cfg = draft.repos[repoKeys[j]];
      if (!cfg) continue;
      if (cfg.policy && VN.policies.indexOf(cfg.policy) < 0) return false;
      for (var k = 0; k < VN.roles.length; k++) {
        var r = VN.roles[k];
        if (Object.prototype.hasOwnProperty.call(cfg.roles, r) && !vnShareValid(r, cfg.roles[r])) {
          return false;
        }
      }
    }
    return true;
  }
  function vnBuildPayload(draft) {
    var roles = {};
    VN.roles.forEach(function (r) {
      var v = draft.roles[r];
      roles[r] = (r === 'fix' && v === null) ? null : Number(v);
    });
    var repos = {};
    Object.keys(draft.repos).forEach(function (repo) {
      var cfg = draft.repos[repo];
      if (!cfg) return;
      var entry = {};
      if (cfg.policy) entry.policy = cfg.policy;
      var rmap = {};
      var hasRole = false;
      VN.roles.forEach(function (r) {
        if (Object.prototype.hasOwnProperty.call(cfg.roles, r)) {
          rmap[r] = cfg.roles[r] === null ? null : Number(cfg.roles[r]);
          hasRole = true;
        }
      });
      if (hasRole) entry.roles = rmap;
      if (entry.policy || hasRole) repos[repo] = entry;
    });
    return {policy: draft.policy, roles: roles, repos: repos};
  }
  function vnSend(draft, op) {
    if (!draft || draft.pending || !rtCanEdit()) return;
    var session = vnSession();
    var body = op === 'save'
      ? {target: 'venue', op: 'save', expect: draft.version, value: vnBuildPayload(draft)}
      : {target: 'venue', op: 'reset', expect: draft.version};
    draft.confirm = false;
    draft.pending = {id: null, expect: draft.version, op: op, row: null};
    vnOut(draft, '', 'saving...');
    if (vnLast) renderMcVenue(vnLast);
    ghPost('/api/settings', body, true).then(function (res) {
      if (vnDraft !== draft || !rtCanEdit() || draft.session !== session || vnSession() !== session) return;
      if (res.status === 202 && res.data && res.data.id) {
        draft.pending.id = res.data.id;
        vnOut(draft, '', VN.queued);
      } else {
        draft.pending = null;
        vnOut(draft, 'bad', vnReason(res.error || 'network'));
      }
      if (vnLast) renderMcVenue(vnLast);
    });
  }
  function vnCaptureFocus(container) {
    var active = document.activeElement;
    if (!active || !container || !active.getAttribute) return null;
    var attrs = [
      'data-vn-role-input', 'data-vn-range', 'data-vn-repo-role',
      'data-vn-fix-follow', 'data-vn-field', 'data-vn-repo-policy', 'data-vn-preset',
    ];
    for (var i = 0; i < attrs.length; i++) {
      var val = active.getAttribute(attrs[i]);
      if (val) {
        return {attr: attrs[i], val: val, start: active.selectionStart, end: active.selectionEnd};
      }
    }
    return null;
  }
  function vnFindByAttr(node, attr, val) {
    if (!node) return null;
    if (node.getAttribute && node.getAttribute(attr) === val) return node;
    var kids = node.children || [];
    for (var i = 0; i < kids.length; i++) {
      var found = vnFindByAttr(kids[i], attr, val);
      if (found) return found;
    }
    return null;
  }
  function vnRestoreFocus(container, saved) {
    if (!saved || !container) return;
    var target = vnFindByAttr(container, saved.attr, saved.val);
    if (!target || target.disabled) return;
    target.focus();
    if (typeof saved.start === 'number' && typeof target.setSelectionRange === 'function') {
      try { target.setSelectionRange(saved.start, saved.end); } catch (_err) { /* ignore */ }
    }
  }
  function renderMcVenue(d, savedFocus) {
    vnLast = d;
    var root = byId('routing');
    if (!root) return;
    var editor = rtIsObj(d && d.venue_editor) ? d.venue_editor : null;
    var old = byId('mc-venue');
    var focusState = savedFocus || vnCaptureFocus(old);
    if (old && old.parentNode) old.parentNode.removeChild(old);
    if (!editor) { vnDraft = null; vnReposOpen = null; return; }
    vnSyncDraft(d);
    var routingInvalid = Boolean(
      (d && d.routing && d.routing.state === 'invalid') ||
      (d && d.routing_editor && d.routing_editor.state === 'invalid')
    );
    var canEdit = !routingInvalid && rtCanEdit() && Boolean(vnDraft);
    var livePolicy = canEdit ? vnDraft.policy : (typeof editor.policy === 'string' ? editor.policy : VN.defaultPolicy);
    var liveRoles = canEdit ? vnDraft.roles : (rtIsObj(editor.roles) ? editor.roles : VN.defaults);

    var box = add(root, el('div', 'mc-a-vn'));
    box.setAttribute('id', 'mc-venue');
    var head = add(box, el('div', 'mc-a-vn-head'));
    var heading = add(head, el('div', 'mc-a-vn-heading'));
    add(heading, el('b', 'mc-a-vn-title', VN.title));
    add(heading, el('span', 'mc-a-vn-tag', VN.subtitle));
    var metaEl = add(head, el('span', 'mc-a-vn-meta', vnStatusText(editor, livePolicy, liveRoles)));
    var sayEl = add(box, el('p', 'mc-a-vn-say', vnPlainSummary(livePolicy, liveRoles)));

    if (canEdit) {
      var draft = vnDraft;
      var locked = Boolean(draft.pending || draft.confirm);
      var saveBtn = null;
      var presetBtns = [];
      var fixNoteEl = null;
      var pausedEl = null;
      var reposSummaryBadge = null;

      function syncLiveUi() {
        metaEl.textContent = vnStatusText(editor, draft.policy, draft.roles);
        sayEl.textContent = vnPlainSummary(draft.policy, draft.roles);
        var activePreset = vnActivePreset(draft);
        presetBtns.forEach(function (item) {
          item.btn.setAttribute('aria-pressed', String(item.id === activePreset));
        });
        if (fixNoteEl) {
          var b = vnInt(draft.roles.build, 0);
          fixNoteEl.textContent = 'Follows Build (' + vnBadgeText(b).toLowerCase() + ')';
        }
        if (pausedEl) pausedEl.hidden = draft.policy !== 'local-only';
        if (reposSummaryBadge) {
          var n = vnCustomRepoCount(draft.repos);
          reposSummaryBadge.textContent = n ? (n + (n === 1 ? ' project customized' : ' projects customized')) : VN.text.reposEmpty;
        }
        if (saveBtn) rtDisable(saveBtn, locked || !draft.dirty || !vnDraftValid(draft));
      }

      // 1. One-click Quick Mode presets
      var presetRow = add(box, el('div', 'mc-a-vn-presets'));
      presetRow.setAttribute('role', 'group');
      presetRow.setAttribute('aria-label', 'Quick cloud routing presets');
      add(presetRow, el('span', 'mc-a-vn-group-label', 'Quick mode'));
      var presetGroup = add(presetRow, el('div', 'mc-a-vn-preset-btns'));
      var currentPreset = vnActivePreset(draft);
      VN.presets.forEach(function (preset) {
        var btn = add(presetGroup, el('button', 'mc-a-vn-preset', preset.label));
        btn.setAttribute('type', 'button');
        btn.setAttribute('data-vn-preset', preset.id);
        btn.setAttribute('aria-pressed', String(preset.id === currentPreset));
        rtDisable(btn, locked);
        btn.addEventListener('click', function () {
          if (btn.disabled) return;
          draft.roles.plan = preset.plan;
          draft.rawRoles.plan = String(preset.plan);
          draft.roles.build = preset.build;
          draft.rawRoles.build = String(preset.build);
          draft.roles.fix = preset.fix;
          draft.rawRoles.fix = preset.fix === null ? '' : String(preset.fix);
          if (draft.policy === 'local-only' || preset.id === 'all-local') {
            draft.policy = preset.policy;
          }
          draft.dirty = true;
          renderMcVenue(vnLast);
        });
        presetBtns.push({id: preset.id, btn: btn});
      });

      pausedEl = add(box, el('p', 'mc-a-vn-paused', VN.text.pausedBanner));
      pausedEl.hidden = draft.policy !== 'local-only';

      // 2. Stage-by-stage visual Local <-> Cloud controls
      var stages = add(box, el('div', 'mc-a-vn-stages'));
      function addStageSlider(role, container) {
        var meta = VN.roleMeta[role];
        var val = draft.roles[role];
        var sliderVal = vnShareValid(role, val) && typeof val === 'number' ? val : 0;
        var ctrl = add(container, el('div', 'mc-a-vn-slider-wrap'));
        add(ctrl, el('span', 'mc-a-vn-end', 'Local'));
        var range = add(ctrl, el('input', 'mc-a-vn-range'));
        range.setAttribute('type', 'range');
        range.setAttribute('min', '0');
        range.setAttribute('max', '100');
        range.setAttribute('step', '5');
        range.setAttribute('data-vn-range', role);
        range.setAttribute('aria-label', meta.label + ' cloud percentage');
        range.value = String(sliderVal);
        rtDisable(range, locked);
        add(ctrl, el('span', 'mc-a-vn-end', 'Cloud'));
        var numWrap = add(ctrl, el('span', 'mc-a-vn-num'));
        var inp = add(numWrap, el('input', 'mc-a-vn-input'));
        inp.setAttribute('type', 'text');
        inp.setAttribute('inputmode', 'numeric');
        inp.setAttribute('data-vn-role-input', role);
        inp.setAttribute('aria-label', meta.label + ' percent cloud');
        inp.value = draft.rawRoles[role] !== undefined ? draft.rawRoles[role] : String(sliderVal);
        rtDisable(inp, locked);
        add(numWrap, el('span', 'mc-a-vn-pct', '%'));
        var badge = add(ctrl, el('span', 'mc-a-vn-badge', vnBadgeText(val)));
        range.addEventListener('input', function () {
          var n = Number(range.value);
          draft.roles[role] = n;
          draft.rawRoles[role] = String(n);
          inp.value = String(n);
          badge.textContent = vnBadgeText(n);
          draft.dirty = true;
          syncLiveUi();
        });
        inp.addEventListener('input', function () {
          draft.rawRoles[role] = inp.value;
          var parsed = vnParseInput(role, inp.value, false).value;
          draft.roles[role] = parsed;
          if (typeof parsed === 'number' && Number.isSafeInteger(parsed) && parsed >= 0 && parsed <= 100) {
            range.value = String(parsed);
          }
          badge.textContent = vnBadgeText(parsed);
          draft.dirty = true;
          syncLiveUi();
        });
      }

      ['plan', 'build'].forEach(function (role) {
        var meta = VN.roleMeta[role];
        var row = add(stages, el('div', 'mc-a-vn-stage'));
        row.setAttribute('data-vn-role', role);
        var info = add(row, el('div', 'mc-a-vn-stage-info'));
        add(info, el('b', 'mc-a-vn-rname', meta.label));
        add(info, el('span', 'mc-a-vn-hint', meta.hint));
        addStageSlider(role, row);
      });

      // Fix stage with clean "Same as Build" toggle
      var fixRow = add(stages, el('div', 'mc-a-vn-stage'));
      fixRow.setAttribute('data-vn-role', 'fix');
      var fixInfo = add(fixRow, el('div', 'mc-a-vn-stage-info'));
      add(fixInfo, el('b', 'mc-a-vn-rname', VN.roleMeta.fix.label));
      add(fixInfo, el('span', 'mc-a-vn-hint', VN.roleMeta.fix.hint));
      var fixBody = add(fixRow, el('div', 'mc-a-vn-fix-body'));
      var fixFollows = draft.roles.fix === null || draft.roles.fix === undefined;
      var fixLabel = add(fixBody, el('label', 'mc-a-vn-check'));
      var fixCheck = add(fixLabel, el('input'));
      fixCheck.setAttribute('type', 'checkbox');
      fixCheck.setAttribute('data-vn-fix-follow', '1');
      if (fixFollows) fixCheck.setAttribute('checked', '');
      fixCheck.checked = fixFollows;
      rtDisable(fixCheck, locked);
      add(fixLabel, el('span', null, 'Same as Build'));
      fixCheck.addEventListener('change', function () {
        if (fixCheck.checked) {
          draft.roles.fix = null;
          draft.rawRoles.fix = '';
        } else {
          var b = vnInt(draft.roles.build, 0);
          draft.roles.fix = b;
          draft.rawRoles.fix = String(b);
        }
        draft.dirty = true;
        renderMcVenue(vnLast);
      });
      if (fixFollows) {
        var bVal = vnInt(draft.roles.build, 0);
        fixNoteEl = add(fixBody, el('span', 'mc-a-vn-hint', 'Follows Build (' + vnBadgeText(bVal).toLowerCase() + ')'));
      } else {
        addStageSlider('fix', fixBody);
      }

      // Read-only fixed roles strip (Review & QA)
      var fixedStrip = add(box, el('div', 'mc-a-vn-fixed'));
      add(fixedStrip, el('span', null, 'Review: ' + VN.text.reviewNote));
      add(fixedStrip, el('span', null, 'QA: ' + VN.text.qaNote));

      // 3. Plain-English Fallback selector
      var polRow = add(box, el('div', 'mc-a-vn-pol'));
      var polLabel = add(polRow, el('label', 'mc-a-vn-label', VN.text.policyHeading));
      var polSel = add(polLabel, el('select', 'mc-a-rt-select mc-a-vn-select'));
      polSel.setAttribute('data-vn-field', 'policy');
      VN.policies.forEach(function (p) {
        var opt = add(polSel, el('option', null, VN.policyLabels[p] || p));
        opt.setAttribute('value', p);
        if (p === draft.policy) opt.setAttribute('selected', '');
      });
      polSel.value = draft.policy;
      rtDisable(polSel, locked);
      polSel.addEventListener('change', function () {
        draft.policy = polSel.value;
        draft.dirty = true;
        syncLiveUi();
      });

      // 4. Collapsible per-project overrides drawer
      var repoList = vnKnownRepos(d, draft);
      if (repoList.length) {
        var customCount = vnCustomRepoCount(draft.repos);
        if (vnReposOpen === null) vnReposOpen = customCount > 0;
        var details = add(box, el('details', 'mc-a-vn-repos-fold'));
        if (vnReposOpen) details.setAttribute('open', '');
        details.open = Boolean(vnReposOpen);
        details.addEventListener('toggle', function () { vnReposOpen = details.open; });
        var sum = add(details, el('summary', 'mc-a-vn-repos-sum'));
        add(sum, el('b', null, VN.text.reposHead));
        reposSummaryBadge = add(
          sum,
          el('span', 'mc-a-vn-hint', customCount ? (customCount + (customCount === 1 ? ' project customized' : ' projects customized')) : VN.text.reposEmpty)
        );
        var rwrap = add(details, el('div', 'mc-a-vn-repos'));
        repoList.forEach(function (repo) {
          var cfg = draft.repos[repo] || {policy: null, roles: Object.create(null), rawRoles: Object.create(null)};
          var rrow = add(rwrap, el('div', 'mc-a-vn-rrow'));
          rrow.setAttribute('data-vn-repo', repo);
          add(rrow, el('b', 'mc-a-vn-rname', repo));
          var rsel = add(rrow, el('select', 'mc-a-rt-select mc-a-vn-rpol'));
          rsel.setAttribute('data-vn-repo-policy', repo);
          rsel.setAttribute('aria-label', repo + ' fallback rule');
          var inh = add(rsel, el('option', null, 'Follow fleet setting'));
          inh.setAttribute('value', '');
          VN.policies.forEach(function (p) {
            var o = add(rsel, el('option', null, (VN.repoPolicyLabels && VN.repoPolicyLabels[p]) || p));
            o.setAttribute('value', p);
            if (cfg.policy === p) o.setAttribute('selected', '');
          });
          rsel.value = cfg.policy || '';
          rtDisable(rsel, locked);
          rsel.addEventListener('change', function () {
            var next = draft.repos[repo] || (draft.repos[repo] = {
              policy: null, roles: Object.create(null), rawRoles: Object.create(null),
            });
            next.policy = rsel.value || null;
            draft.dirty = true;
            syncLiveUi();
          });
          VN.editableRoles.forEach(function (role) {
            var rl = add(rrow, el('label', 'mc-a-vn-rfield', VN.roleMeta[role].label));
            var ri = add(rl, el('input', 'mc-a-vn-input'));
            ri.setAttribute('type', 'text');
            ri.setAttribute('inputmode', 'numeric');
            ri.setAttribute('placeholder', 'fleet');
            ri.setAttribute('data-vn-repo-role', repo + ':' + role);
            ri.value = Object.prototype.hasOwnProperty.call(cfg.rawRoles, role) ? cfg.rawRoles[role] : '';
            rtDisable(ri, locked);
            add(rl, el('span', 'mc-a-vn-pct', '%'));
            ri.addEventListener('input', function () {
              var next = draft.repos[repo] || (draft.repos[repo] = {
                policy: null, roles: Object.create(null), rawRoles: Object.create(null),
              });
              next.rawRoles[role] = ri.value;
              var parsed = vnParseInput(role, ri.value, true);
              if (parsed.deleted) {
                delete next.roles[role];
                delete next.rawRoles[role];
              } else {
                next.roles[role] = parsed.value;
              }
              draft.dirty = true;
              syncLiveUi();
            });
          });
        });
      }

      // 5. Actions
      var foot = add(box, el('div', 'mc-a-vn-actions'));
      saveBtn = reButton(foot, 'venue-save', 'Save changes');
      saveBtn.classList.add('mc-a-vn-save');
      syncLiveUi();
      saveBtn.addEventListener('click', function () {
        if (!saveBtn.disabled) vnSend(draft, 'save');
      });
      var resetBtn = reButton(foot, 'venue-reset', 'Reset to all local');
      rtDisable(resetBtn, locked || draft.version === null);
      resetBtn.addEventListener('click', function () {
        if (!resetBtn.disabled) { draft.confirm = true; renderMcVenue(vnLast); }
      });
      if (draft.confirm) {
        var cbox = add(foot, el('span', 'mc-a-vn-confirm'));
        add(cbox, el('span', null, 'Reset all projects back to local-only defaults?'));
        var yes = reButton(cbox, 'venue-confirm-reset', 'Confirm reset');
        yes.addEventListener('click', function () { vnSend(draft, 'reset'); });
        var no = reButton(cbox, 'venue-cancel-reset', 'Cancel');
        no.addEventListener('click', function () { draft.confirm = false; renderMcVenue(vnLast); });
      }
      add(foot, draft.out);
    } else {
      var dl = add(box, el('dl', 'mc-a-vn-summary'));
      var serverRoles = rtIsObj(editor.roles) ? editor.roles : {};
      VN.roles.forEach(function (role) {
        var item = add(dl, el('div'));
        add(item, el('dt', null, VN.roleMeta[role].label));
        var val = Object.prototype.hasOwnProperty.call(serverRoles, role) ? serverRoles[role] : VN.defaults[role];
        add(item, el('dd', null, vnRoleDisplay(role, val)));
      });
    }
    var overrides = Array.isArray(editor.ticket_overrides) ? editor.ticket_overrides : [];
    if (overrides.length) {
      var owrap = add(box, el('p', 'mc-a-vn-note', 'Active ticket overrides: ' + overrides.map(function (o) {
        return o.repo + '#' + o.ticket_id + ' (' + o.override + ')';
      }).join(', ')));
      owrap.setAttribute('data-vn-overrides', String(overrides.length));
    }
    vnRestoreFocus(box, focusState);
  }
