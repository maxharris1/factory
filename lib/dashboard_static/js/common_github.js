
  // The #563 GitHub sign-in every page with actions shares (ticket page, board,
  // settings): present only when the server answers /api/session. The session
  // is an HttpOnly cookie; the page only ever holds the CSRF value.
  var GH = {started: false, on: false, login: null, csrf: null, flow: null, note: '', panels: {},
            accountSignin: false, steer: false, sessionKnown: false, sessionState: 'loading',
            qaDetail: false, waiting: [], replay: true, signOutAll: ''};

  function ghFetch(path, method, body, csrf) {
    var headers = body === null ? {} : {'Content-Type': 'application/json'};
    if (csrf) headers['X-Factory-CSRF'] = GH.csrf || '';
    return fetch(path, {method: method, credentials: 'same-origin', cache: 'no-store', headers: headers,
                        body: body === null ? undefined : JSON.stringify(body)})
      .then(function (res) {
        return res.json().then(function (data) { return data; }, function () { return null; }).then(function (data) {
          data = data && typeof data === 'object' ? data : {};
          return {status: res.status, ok: res.ok, data: data, error: res.ok ? null : String(data.error || 'http-' + res.status)};
        });
      }, function () { return {status: 0, ok: false, data: {}, error: 'network'}; });
  }
  function ghPost(path, body, csrf) { return ghFetch(path, 'POST', body, csrf); }
  function ghGet(path) { return ghFetch(path, 'GET', null, true); }
  function ghSet(signedIn, data) {
    GH.login = signedIn ? String(data.login || '') : null;
    GH.csrf = signedIn ? String(data.csrf || '') : null;
    GH.steer = signedIn && data.steer === true;
    if (!signedIn) GH.signOutAll = '';
    ghRedraw();
  }
  function ghRedraw() {
    if (latest) render(latest);
    else if (GH.login) poll();
  }
  // GitHub no longer takes the token: offer a new sign-in, with the reason beside it.
  function ghEnded(note) {
    GH.note = note;
    ghSet(false, {});
  }
  var SHA = /^[0-9a-f]{40}$/;
  var GH_WEB = 'https://github.com/';
  function ghOut(parent, url, text) {
    url = url === null || url === undefined ? '' : String(url);
    if (url.indexOf(GH_WEB) !== 0) return null;
    var a = add(parent, link(null, url));
    a.setAttribute('rel', 'noopener noreferrer');
    a.setAttribute('target', '_blank');
    a.textContent = text;
    return a;
  }
  function ghResult(out, res, text) {
    out.replaceChildren();
    var url = res.ok ? String(res.data.url || '') : '';
    if (url.indexOf(GH_WEB) === 0) {
      add(out, document.createTextNode(text + ' '));
      ghOut(out, url, url);
    } else if (!res.ok && typeof res.data.github_status === 'number') {
      out.textContent = 'error: github ' + res.data.github_status +
        (typeof res.data.hint === 'string' ? ' (' + res.data.hint + ')' : '');
    } else out.textContent = res.ok ? text : 'error: ' + res.error;
  }
  var GH_LABEL_REFUSAL = {
    'not-approver': "Only the factory's approver can apply this label.",
    'not-trusted': 'This project has not authorized your account to apply its ready label.',
    'closed': 'This issue is closed.',
    'linear-ref': 'This ticket uses Linear.',
    'bad-ref': 'The dashboard could not identify this GitHub issue.',
    'pull-request': 'This target is a pull request. The label requires an open issue.',
    'not-in-snapshot': 'This issue is no longer eligible in the latest snapshot.',
    'snapshot-unavailable': 'The dashboard could not read the latest snapshot.',
    'no-ready-label': 'This project has no ready label configured.',
    'no-such-label': 'This label does not exist in the GitHub repository.',
    'linear-ticket': 'This ticket uses Linear.',
    'not-github': 'This project does not track issues in GitHub.',
    'no-session': 'Your GitHub session has ended. Sign in again.',
    'csrf': 'Refresh the page to renew your session before trying again.',
    'not-found': 'Label actions are unavailable on this dashboard.',
    'rate-limited': 'GitHub is limiting label requests. Try again later.',
    'read-only': 'This dashboard is read-only.'
  };
  function ghLabelMessage(res) {
    if (res.status === 201 && res.data.result === 'labelled') {
      return 'Labelled. The factory acts on its next poll, usually within 4 minutes.';
    }
    if (res.status === 200 && res.data.result === 'already') return 'Already labelled.';
    if (res.error === 'github') {
      if (res.data.github_status === 429) return GH_LABEL_REFUSAL['rate-limited'];
      return typeof res.data.github_status === 'number'
        ? 'GitHub returned HTTP ' + res.data.github_status + ' for this label request.'
        : 'GitHub could not complete the label request.';
    }
    if (Object.prototype.hasOwnProperty.call(GH_LABEL_REFUSAL, res.error)) return GH_LABEL_REFUSAL[res.error];
    return 'The dashboard could not confirm whether the label was applied.';
  }
  function ghWake() {
    GH.waiting.splice(0).forEach(function (fn) { fn(); });
  }
  function ghApplySession(data) {
    GH.on = true;
    GH.accountSignin = data.account_signin === true;
    GH.qaDetail = data.qa_detail === true;
    GH.replay = data.replay !== false;
    GH.sessionState = 'ok';
    GH.sessionKnown = true;
    GH.waiting = [];
    ghSet(data.signed_in, data);
  }
  /* A closed run stream: the sign-in may have ended elsewhere, and then the run itself has not. */
  function ghStreamClosed(mine, ended) {
    ghSession(function (data) {
      if (mine() && !data.signed_in) ghEnded('Your sign-in has ended.');
    }, function () { if (mine()) ended(); });
  }
  function ghSession(then, settled) {
    var request;
    try { request = fetch('/api/session', {cache: 'no-store', credentials: 'same-origin'}); } catch (err) {
      if (settled) settled('error');
      return;
    }
    var outcome = 'error';
    request.then(function (res) {
      if (res.status === 404 || res.status === 405 || res.status === 501) {
        outcome = 'static';
        return null;
      }
      if (res.status !== 200) return null;
      return res.json();
    }).then(function (data) {
      if (data && typeof data.signed_in === 'boolean') {
        outcome = 'ok';
        then(data);
      }
    }, function () {}).then(function () {
      if (settled) settled(outcome);
    });
  }
  function ghStart() {
    GH.sessionState = 'loading';
    ghSession(ghApplySession, function (outcome) {
      if (GH.sessionKnown) return;
      GH.sessionState = outcome === 'static' ? 'static' : 'error';
      GH.sessionKnown = true;
      ghWake();
    });
  }
  function ghRetrySession() {
    if (GH.sessionState === 'loading') return;
    GH.sessionState = 'loading';
    GH.sessionKnown = false;
    if (latest) render(latest);
    else ghWake();
    ghSession(ghApplySession, function (outcome) {
      if (GH.sessionKnown) return;
      GH.sessionState = outcome === 'static' ? 'static' : 'error';
      GH.sessionKnown = true;
      if (latest) { GH.waiting = []; render(latest); }
      else ghWake();
    });
  }
  function ghRefreshSteer() {
    ghSession(function (data) {
      var steer = !!GH.login && data.signed_in && data.steer === true;
      if (steer === GH.steer) return;
      GH.steer = steer;
      if (latest) render(latest);
    });
  }
  function ghSignIn() {
    GH.note = '';
    ghPost('/api/signin', {}, false).then(function (res) {
      if (!res.ok) { GH.note = 'sign-in failed: ' + res.error; ghRedraw(); return; }
      var d = res.data;
      GH.flow = {code: String(d.user_code || ''), uri: String(d.verification_uri || ''),
                 interval: Math.max(1, Number(d.interval) || 5)};
      ghRedraw();
      setTimeout(ghPoll, GH.flow.interval * 1000);
    });
  }
  function ghPoll() {
    if (!GH.flow) return;
    ghPost('/api/signin/poll', {}, false).then(function (res) {
      var state = res.ok ? res.data.state : null;
      if (state === 'pending') { setTimeout(ghPoll, GH.flow.interval * 1000); return; }
      GH.flow = null;
      GH.note = state === 'signed-in' ? '' : 'sign-in ' + (state || 'failed: ' + res.error);
      if (state !== 'signed-in') { ghRedraw(); return; }
      ghSet(true, res.data);
      ghRefreshSteer();
    });
  }
  var GH_SIGNOUT_REFUSAL = {
    'csrf': 'reload the page and try again',
    'network': 'no answer from the dashboard',
    'session-store': 'the dashboard could not remove every session'
  };
  function ghSignOut(row, all) {
    ghPost('/api/signout', all ? {all: true} : {}, true).then(function (res) {
      GH.signOutAll = '';
      if (res.ok || res.status === 401) {
        GH.note = res.ok || !all ? '' : 'other devices were not signed out: this session had already ended';
        ghSet(false, {});
        return;
      }
      GH.note = 'sign-out failed: ' + (GH_SIGNOUT_REFUSAL[res.error] || res.error);
      ghAuth(row);
      ghRedraw();
    });
  }
  // state is '' (closed), 'ask' or 'busy'. It lives in GH because a poll redraws the row.
  function ghSignOutAll(row, state) {
    GH.signOutAll = state;
    GH.note = '';
    ghAuth(row);
    if (state === 'busy') ghSignOut(row, true);
    else row.children[row.children.length - 1].focus();
  }
  function ghButton(parent, text, onClick, cls) {
    var b = add(parent, el('button', cls || null, text));
    b.setAttribute('type', 'button');
    b.addEventListener('click', onClick);
    return b;
  }
  // `again` offers a new GitHub sign-in while the dashboard session goes on.
  function ghAuth(row, again) {
    row.replaceChildren();
    if (GH.login && !again) {
      add(row, el('span', null, 'signed in as ' + GH.login));
      if (GH.signOutAll === 'busy') add(row, el('span', null, 'Signing out all devices…'));
      else if (GH.signOutAll) {
        add(row, el('span', 'warn', 'Sign out of this dashboard on every phone and computer, this one too?'));
        ghButton(row, 'Confirm sign-out', function () { ghSignOutAll(row, 'busy'); });
        ghButton(row, 'Cancel', function () { ghSignOutAll(row, ''); });
      } else {
        ghButton(row, 'Sign out', function () { ghSignOut(row, false); });
        ghButton(row, 'Sign out all devices', function () { ghSignOutAll(row, 'ask'); });
      }
    } else if (GH.flow) {
      add(row, el('span', null, 'Code'));
      add(row, el('code', null, GH.flow.code));
      ghOut(row, GH.flow.uri, GH.flow.uri);
      add(row, el('span', null, 'Enter only this code on github.com.'));
    } else ghButton(row, 'Sign in with GitHub', ghSignIn);
    if (GH.note) add(row, el('span', 'warn', GH.note));
  }
