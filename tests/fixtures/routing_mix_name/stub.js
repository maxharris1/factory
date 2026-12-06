(function () {
  var OUTCOMES = {
    'qa-bad-name-http': {status: 400, error: 'bad-name'},
    'qa-bad-effort-http': {status: 400, error: 'bad-effort'},
    'qa-duplicate-harness-http': {status: 400, error: 'duplicate-harness'},
    'qa-bad-name-apply': {result: 'refused', error: 'bad-name'},
    'qa-bad-effort-apply': {result: 'refused', error: 'bad-effort'},
    'qa-duplicate-harness-apply': {result: 'refused', error: 'duplicate-harness'}
  };
  var APPLIED = {result: 'applied', error: null};
  var DEFAULTS = {version: null, name: null, shares: null, pools: {}};
  var realFetch = window.fetch.bind(window);
  var mix = null;
  var next = 7;
  var queued = [];
  var results = [];
  var bumps = 0;
  var polls = 0;
  var seq = 0;
  var posts = window.qaFixturePosts = [];

  function reply(status, body) {
    return Promise.resolve({ok: status >= 200 && status < 300, status: status,
                            json: function () { return Promise.resolve(body); }});
  }
  function label(state) {
    return state && state.version !== null ? 'v' + state.version : 'defaults';
  }
  function settings(body) {
    seq += 1;
    posts.push(body);
    var outcome = OUTCOMES[body.name] || APPLIED;
    if (outcome.status) return reply(outcome.status, {error: outcome.error});
    queued.push({id: 'qa-mix-' + seq, body: body, outcome: outcome, due: polls + 2});
    return reply(202, {id: 'qa-mix-' + seq});
  }
  function saved(body) {
    var kept = mix || DEFAULTS;
    if (body.op === 'reset') return DEFAULTS;
    if (!('pools' in body)) return {version: next++, name: kept.name, shares: body.value, pools: kept.pools};
    return {version: next++, name: 'name' in body ? body.name : null,
            shares: body.value === null ? kept.shares : body.value, pools: body.pools};
  }
  function apply(req) {
    var previous = label(mix);
    var applied = req.outcome.result === 'applied';
    if (applied) mix = Object.assign({saved_at: Math.floor(Date.now() / 1000)}, saved(req.body));
    results.push({id: req.id, actor: 'qa-fixture', requested_at: null, applied_at: null, device: null,
                  field: req.body.op, previous: previous, new: applied ? label(mix) : null,
                  result: req.outcome.result, error: req.outcome.error, backup: null, restarted: [], pending: [],
                  version: null, target: 'routing', account: null});
  }
  function patch(d) {
    polls += 1;
    queued = queued.filter(function (req) {
      if (req.due > polls) return true;
      apply(req);
      return false;
    });
    if (!mix && !results.length && !bumps) return d;
    var copy = JSON.parse(JSON.stringify(d));
    copy.generated_at_epoch = Number(d.generated_at_epoch) + results.length + bumps;
    copy.settings = Object.assign({}, copy.settings, {
      results: ((copy.settings && copy.settings.results) || []).concat(results)
    });
    var editor = copy.routing_editor;
    if (mix && editor) {
      editor.version = mix.version;
      editor.name = mix.name;
      editor.pools = mix.pools;
      delete editor.shares;
      delete editor.shares_defaults;
      if (mix.shares) editor.shares = mix.shares;
      else if (mix.version !== null) editor.shares_defaults = true;
      copy.mix = Object.assign({}, copy.mix, {version: mix.version, name: mix.name, saved_at: mix.saved_at});
    }
    return copy;
  }

  window.qaFixtureBump = function () { bumps += 1; };
  window.fetch = function (url, opts) {
    var path = String(url).split('?')[0];
    if (path === '/api/session') return reply(200, {signed_in: true, login: 'qa-fixture', csrf: 'qa-fixture'});
    if (path === '/api/settings') return settings(JSON.parse(opts.body));
    if (!/(^|\/)status\.json$/.test(path)) return realFetch(url, opts);
    return realFetch(url, opts).then(function (res) {
      if (!res.ok) return res;
      return res.json().then(function (d) {
        var patched = patch(d);
        return {ok: true, status: 200, json: function () { return Promise.resolve(patched); }};
      });
    });
  };
})();
