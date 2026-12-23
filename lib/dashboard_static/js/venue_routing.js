  var VN = __MC_VENUE__;
  var VN_WORDS = Object.assign(Object.create(null), VN.errors, VN.reasons);
  var vnLast = null;
  var vnDraft = null;

  function vnReason(code) { return (code && VN_WORDS[code]) || String(code || 'unknown'); }
  function vnOut(d, tone, text) {
    d.out.className = tone ? 're-out ' + tone : 're-out';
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
  function vnStatusText(editor) {
    if (!rtIsObj(editor)) return VN.text.unavailable;
    var ver = vnVersion(editor);
    var saved = rtUtc(editor.saved_at);
    var policy = typeof editor.policy === 'string' ? editor.policy : VN.defaultPolicy;
    var base = ver !== null ? (VN.text.versionPrefix + ver) : VN.text.defaults;
    return base + ' · ' + policy + (saved ? ' · saved ' + saved : '');
  }
  function vnCloneRepos(raw) {
    var out = Object.create(null);
    if (!rtIsObj(raw)) return out;
    Object.keys(raw).forEach(function (repo) {
      var cfg = raw[repo];
      if (!rtIsObj(cfg)) return;
      var roles = Object.create(null);
      if (rtIsObj(cfg.roles)) {
        VN.roles.forEach(function (r) {
          if (Object.prototype.hasOwnProperty.call(cfg.roles, r)) roles[r] = cfg.roles[r];
        });
      }
      out[repo.toLowerCase()] = {policy: typeof cfg.policy === 'string' ? cfg.policy : null, roles: roles};
    });
    return out;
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
  function vnSyncDraft(snap) {
    var editor = rtIsObj(snap && snap.venue_editor) ? snap.venue_editor : null;
    if (!editor) { vnDraft = null; return; }
    var ver = vnVersion(editor);
    if (vnDraft && vnDraft.pending) {
      var row = vnResultOf(snap, vnDraft.pending.id);
      if (row) {
        if (row.result === 'applied') {
          var targetVer = typeof row.new === 'string' && /^v[0-9]+$/.test(row.new) ? Number(row.new.slice(1)) : null;
          if (row.new === 'defaults' ? (ver === null || ver > (vnDraft.pending.expect || 0))
              : (targetVer === null || (ver !== null && ver >= targetVer))) {
            vnDraft.pending = null;
            vnDraft.dirty = false;
            vnOut(vnDraft, 'ok', row.new === 'defaults' ? 'applied: defaults' : 'applied: ' + row.new);
          }
        } else {
          vnDraft.pending = null;
          vnOut(vnDraft, 'bad', row.result + ': ' + vnReason(row.error));
        }
      }
    }
    if (!vnDraft || (!vnDraft.dirty && !vnDraft.pending)) {
      var out = vnDraft ? vnDraft.out : el('span', 're-out');
      var roles = Object.create(null);
      VN.roles.forEach(function (r) {
        var val = rtIsObj(editor.roles) ? editor.roles[r] : undefined;
        roles[r] = val === undefined ? VN.defaults[r] : val;
      });
      vnDraft = {
        version: ver,
        policy: typeof editor.policy === 'string' ? editor.policy : VN.defaultPolicy,
        roles: roles,
        repos: vnCloneRepos(editor.repos),
        dirty: false,
        confirm: false,
        pending: vnDraft ? vnDraft.pending : null,
        out: out,
      };
    } else {
      vnDraft.version = ver;
    }
  }
  function vnRoleDisplay(role, value) {
    if (role === 'fix' && (value === null || value === undefined)) return 'inherit build';
    return String(value === undefined ? 0 : value) + '% cloud';
  }
  function vnBuildPayload(draft) {
    var roles = {};
    VN.roles.forEach(function (r) {
      var v = draft.roles[r];
      if (r === 'fix' && (v === null || v === '')) roles[r] = null;
      else roles[r] = Number(v);
    });
    var repos = {};
    Object.keys(draft.repos).forEach(function (repo) {
      var cfg = draft.repos[repo];
      if (!cfg) return;
      var entry = {};
      if (cfg.policy) entry.policy = cfg.policy;
      var rmap = {};
      var hasRole = false;
      VN.editableRoles.forEach(function (r) {
        if (Object.prototype.hasOwnProperty.call(cfg.roles, r) && cfg.roles[r] !== '') {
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
    var body = op === 'save'
      ? {target: 'venue', op: 'save', expect: draft.version, value: vnBuildPayload(draft)}
      : {target: 'venue', op: 'reset', expect: draft.version};
    draft.confirm = false;
    draft.pending = {id: null, expect: draft.version, op: op};
    vnOut(draft, '', 'saving...');
    if (vnLast) renderMcVenue(vnLast);
    ghPost('/api/settings', body, true).then(function (res) {
      if (vnDraft !== draft) return;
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
  function vnShareValid(role, v) {
    if (role === 'fix' && (v === null || v === '')) return true;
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
      for (var k = 0; k < VN.editableRoles.length; k++) {
        var r = VN.editableRoles[k];
        if (Object.prototype.hasOwnProperty.call(cfg.roles, r) && cfg.roles[r] !== '' && !vnShareValid(r, cfg.roles[r])) {
          return false;
        }
      }
    }
    return true;
  }
  function renderMcVenue(d) {
    vnLast = d;
    var root = byId('routing');
    if (!root) return;
    var editor = rtIsObj(d && d.venue_editor) ? d.venue_editor : null;
    var old = byId('mc-venue');
    if (old && old.parentNode) old.parentNode.removeChild(old);
    if (!editor) return;
    vnSyncDraft(d);
    var draft = vnDraft;
    var box = add(root, el('div', 'mc-a-vn'));
    box.setAttribute('id', 'mc-venue');
    var head = add(box, el('div', 'mc-a-vn-head'));
    add(head, el('b', 'mc-a-vn-title', VN.title));
    add(head, el('span', 'mc-a-vn-meta', vnStatusText(editor)));
    add(box, el('p', 'mc-a-vn-lead', VN.text.lead));
    var canEdit = rtCanEdit();
    var locked = Boolean(draft.pending || draft.confirm);

    if (canEdit) {
      var polRow = add(box, el('div', 'mc-a-vn-pol'));
      var polLabel = add(polRow, el('label', 'mc-a-vn-label', 'Spillover policy'));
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
        renderMcVenue(vnLast);
      });

      var grid = add(box, el('div', 'mc-a-vn-roles'));
      VN.roles.forEach(function (role) {
        var cell = add(grid, el('label', 'mc-a-vn-role'));
        cell.setAttribute('data-vn-role', role);
        add(cell, el('span', 'mc-a-vn-rname', role));
        var inp = add(cell, el('input', 'mc-a-vn-input'));
        inp.setAttribute('type', 'number');
        inp.setAttribute('min', '0');
        inp.setAttribute('max', '100');
        inp.setAttribute('step', '10');
        inp.setAttribute('data-vn-role-input', role);
        if (role === 'fix') inp.setAttribute('placeholder', 'inherit');
        var cur = draft.roles[role];
        inp.value = (cur === null || cur === undefined) ? '' : String(cur);
        var roleLocked = locked || role === 'review';
        rtDisable(inp, roleLocked);
        if (role === 'review') add(cell, el('span', 'mc-a-vn-note', VN.text.reviewNote));
        inp.addEventListener('input', function () {
          var raw = inp.value.trim();
          if (role === 'fix' && raw === '') draft.roles[role] = null;
          else if (/^[0-9]+$/.test(raw)) draft.roles[role] = Number(raw);
          else draft.roles[role] = NaN;
          draft.dirty = true;
          renderMcVenue(vnLast);
        });
      });

      var repoList = vnKnownRepos(d, draft);
      if (repoList.length) {
        var rwrap = add(box, el('div', 'mc-a-vn-repos'));
        add(rwrap, el('p', 'mc-a-vn-sub', VN.text.reposHead));
        repoList.forEach(function (repo) {
          var cfg = draft.repos[repo] || {policy: null, roles: Object.create(null)};
          var rrow = add(rwrap, el('div', 'mc-a-vn-rrow'));
          rrow.setAttribute('data-vn-repo', repo);
          add(rrow, el('b', 'mc-a-vn-rname', repo));
          var rsel = add(rrow, el('select', 'mc-a-rt-select mc-a-vn-rpol'));
          rsel.setAttribute('aria-label', repo + ' policy');
          var inh = add(rsel, el('option', null, 'inherit policy'));
          inh.setAttribute('value', '');
          VN.policies.forEach(function (p) {
            var o = add(rsel, el('option', null, p));
            o.setAttribute('value', p);
            if (cfg.policy === p) o.setAttribute('selected', '');
          });
          rsel.value = cfg.policy || '';
          rtDisable(rsel, locked);
          rsel.addEventListener('change', function () {
            var next = draft.repos[repo] || (draft.repos[repo] = {policy: null, roles: Object.create(null)});
            next.policy = rsel.value || null;
            draft.dirty = true;
            renderMcVenue(vnLast);
          });
          VN.editableRoles.forEach(function (role) {
            var rl = add(rrow, el('label', 'mc-a-vn-rfield', role));
            var ri = add(rl, el('input', 'mc-a-vn-input'));
            ri.setAttribute('type', 'number');
            ri.setAttribute('min', '0');
            ri.setAttribute('max', '100');
            ri.setAttribute('step', '10');
            ri.setAttribute('placeholder', 'fleet');
            ri.setAttribute('data-vn-repo-role', repo + ':' + role);
            var rv = Object.prototype.hasOwnProperty.call(cfg.roles, role) ? cfg.roles[role] : '';
            ri.value = (rv === null || rv === '' || rv === undefined) ? '' : String(rv);
            rtDisable(ri, locked);
            ri.addEventListener('input', function () {
              var next = draft.repos[repo] || (draft.repos[repo] = {policy: null, roles: Object.create(null)});
              var raw = ri.value.trim();
              if (raw === '') delete next.roles[role];
              else if (/^[0-9]+$/.test(raw)) next.roles[role] = Number(raw);
              else next.roles[role] = NaN;
              draft.dirty = true;
              renderMcVenue(vnLast);
            });
          });
        });
      }

      var foot = add(box, el('div', 're-form mc-a-rt-actions mc-a-vn-actions'));
      var saveBtn = reButton(foot, 'venue-save', 'Save venue');
      rtDisable(saveBtn, locked || !draft.dirty || !vnDraftValid(draft));
      saveBtn.addEventListener('click', function () {
        if (!saveBtn.disabled) vnSend(draft, 'save');
      });
      var resetBtn = reButton(foot, 'venue-reset', 'Reset venue');
      rtDisable(resetBtn, locked || draft.version === null);
      resetBtn.addEventListener('click', function () {
        if (!resetBtn.disabled) { draft.confirm = true; renderMcVenue(vnLast); }
      });
      if (draft.confirm) {
        var cbox = add(foot, el('span', 're-confirm'));
        add(cbox, el('span', null, 'Reset venue dials to 0% cloud dev?'));
        var yes = reButton(cbox, 'venue-confirm-reset', 'Confirm reset');
        yes.addEventListener('click', function () { vnSend(draft, 'reset'); });
        var no = reButton(cbox, 'venue-cancel-reset', 'Cancel');
        no.addEventListener('click', function () { draft.confirm = false; renderMcVenue(vnLast); });
      }
      add(foot, draft.out);
    } else {
      var dl = add(box, el('dl', 'mc-a-vn-summary'));
      VN.roles.forEach(function (role) {
        var item = add(dl, el('div'));
        add(item, el('dt', null, role));
        add(item, el('dd', null, vnRoleDisplay(role, draft.roles[role])));
      });
    }
    var overrides = Array.isArray(editor.ticket_overrides) ? editor.ticket_overrides : [];
    if (overrides.length) {
      var owrap = add(box, el('p', 'mc-a-vn-note', 'Active ticket overrides: ' + overrides.map(function (o) {
        return o.repo + '#' + o.ticket_id + ' (' + o.override + ')';
      }).join(', ')));
      owrap.setAttribute('data-vn-overrides', String(overrides.length));
    }
  }
  (MC_SCREENS.accounts = MC_SCREENS.accounts || []).push(renderMcVenue);
