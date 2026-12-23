  var VN = __MC_VENUE__;
  var VN_WORDS = Object.assign(Object.create(null), VN.errors, VN.reasons);
  var vnLast = null;
  var vnDraft = null;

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
    if (!editor || !rtCanEdit()) { vnDraft = null; return; }
    var session = vnSession();
    if (vnDraft && vnDraft.session !== session) vnDraft = null;
    if (vnDraft && vnDraft.pending) {
      var row = vnDraft.pending.row || vnResultOf(snap, vnDraft.pending.id);
      if (row) {
        if (row.result === 'applied') {
          vnDraft.pending.row = row;
          if (vnReconciled(vnDraft.pending, editor, row)) {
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
      var prevOut = vnDraft ? vnDraft.out : el('span', 'mc-a-vn-out');
      vnDraft = vnFreshDraft(editor, session, prevOut);
    }
  }
  function vnRoleDisplay(role, value) {
    if (role === 'fix' && (value === null || value === undefined)) return 'inherit build';
    var n = value === undefined ? 0 : value;
    if (n === 0) return 'local only';
    if (n === 100) return 'cloud only';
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
    if (!active || !container) return null;
    var roleKey = active.getAttribute && active.getAttribute('data-vn-role-input');
    var repoKey = active.getAttribute && active.getAttribute('data-vn-repo-role');
    if (!roleKey && !repoKey) return null;
    return {
      attr: roleKey ? 'data-vn-role-input' : 'data-vn-repo-role',
      val: roleKey || repoKey,
      start: active.selectionStart,
      end: active.selectionEnd,
    };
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
    if (!editor) { vnDraft = null; return; }
    vnSyncDraft(d);
    var box = add(root, el('div', 'mc-a-vn'));
    box.setAttribute('id', 'mc-venue');
    var head = add(box, el('div', 'mc-a-vn-head'));
    add(head, el('b', 'mc-a-vn-title', VN.title));
    add(head, el('span', 'mc-a-vn-meta', vnStatusText(editor)));
    add(box, el('p', 'mc-a-vn-lead', VN.text.lead));
    var routingInvalid = Boolean(
      (d && d.routing && d.routing.state === 'invalid') ||
      (d && d.routing_editor && d.routing_editor.state === 'invalid')
    );
    var canEdit = !routingInvalid && rtCanEdit() && Boolean(vnDraft);

    if (canEdit) {
      var draft = vnDraft;
      var locked = Boolean(draft.pending || draft.confirm);
      var saveBtn = null;
      function syncSaveState() {
        if (saveBtn) rtDisable(saveBtn, locked || !draft.dirty || !vnDraftValid(draft));
      }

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
        syncSaveState();
      });

      var grid = add(box, el('div', 'mc-a-vn-roles'));
      VN.roles.forEach(function (role) {
        var cell = add(grid, el('label', 'mc-a-vn-role'));
        cell.setAttribute('data-vn-role', role);
        add(cell, el('span', 'mc-a-vn-rname', role));
        var inp = add(cell, el('input', 'mc-a-vn-input'));
        inp.setAttribute('type', 'text');
        inp.setAttribute('inputmode', 'numeric');
        inp.setAttribute('data-vn-role-input', role);
        if (role === 'fix') inp.setAttribute('placeholder', 'inherit');
        inp.value = draft.rawRoles[role] || '';
        var roleLocked = locked || role === 'review';
        rtDisable(inp, roleLocked);
        if (role === 'review') add(cell, el('span', 'mc-a-vn-note', VN.text.reviewNote));
        inp.addEventListener('input', function () {
          draft.rawRoles[role] = inp.value;
          draft.roles[role] = vnParseInput(role, inp.value, false).value;
          draft.dirty = true;
          syncSaveState();
        });
      });

      var repoList = vnKnownRepos(d, draft);
      if (repoList.length) {
        var rwrap = add(box, el('div', 'mc-a-vn-repos'));
        add(rwrap, el('p', 'mc-a-vn-sub', VN.text.reposHead));
        repoList.forEach(function (repo) {
          var cfg = draft.repos[repo] || {policy: null, roles: Object.create(null), rawRoles: Object.create(null)};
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
            var next = draft.repos[repo] || (draft.repos[repo] = {
              policy: null, roles: Object.create(null), rawRoles: Object.create(null),
            });
            next.policy = rsel.value || null;
            draft.dirty = true;
            syncSaveState();
          });
          VN.editableRoles.forEach(function (role) {
            var rl = add(rrow, el('label', 'mc-a-vn-rfield', role));
            var ri = add(rl, el('input', 'mc-a-vn-input'));
            ri.setAttribute('type', 'text');
            ri.setAttribute('inputmode', 'numeric');
            ri.setAttribute('placeholder', 'fleet');
            ri.setAttribute('data-vn-repo-role', repo + ':' + role);
            ri.value = Object.prototype.hasOwnProperty.call(cfg.rawRoles, role) ? cfg.rawRoles[role] : '';
            rtDisable(ri, locked);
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
              syncSaveState();
            });
          });
        });
      }

      var foot = add(box, el('div', 'mc-a-vn-actions'));
      saveBtn = reButton(foot, 'venue-save', 'Save venue');
      syncSaveState();
      saveBtn.addEventListener('click', function () {
        if (!saveBtn.disabled) vnSend(draft, 'save');
      });
      var resetBtn = reButton(foot, 'venue-reset', 'Reset venue');
      rtDisable(resetBtn, locked || draft.version === null);
      resetBtn.addEventListener('click', function () {
        if (!resetBtn.disabled) { draft.confirm = true; renderMcVenue(vnLast); }
      });
      if (draft.confirm) {
        var cbox = add(foot, el('span', 'mc-a-vn-confirm'));
        add(cbox, el('span', null, 'Reset venue dials to local dev defaults?'));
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
        add(item, el('dt', null, role));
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
