(function () {
  var EFFORTS = ['max', 'xhigh', 'high', 'medium', 'low'];
  var OUTCOMES = {
    'qa-bad-model-http': {status: 400, error: 'bad-model'},
    'qa-mismatch-http': {status: 400, error: 'model-family-mismatch'},
    'qa-bad-model-apply': {result: 'refused', error: 'bad-model'},
    'qa-mismatch-apply': {result: 'refused', error: 'model-family-mismatch'},
    'qa-failed': {result: 'failed', error: 'routing-db'},
    'qa-held-slug': {result: 'applied', error: null, held: true}
  };
  var APPLIED = {result: 'applied', error: null};
  var realFetch = window.fetch.bind(window);
  var queued = [];
  var results = [];
  var added = [];
  var polls = 0;
  var seq = 0;

  function reply(status, body) {
    return Promise.resolve({ok: status >= 200 && status < 300, status: status,
                            json: function () { return Promise.resolve(body); }});
  }
  function settings(body) {
    seq += 1;
    if (body.op !== 'add-model') return reply(202, {id: 'qa-mix-' + seq});
    var outcome = OUTCOMES[body.model] || APPLIED;
    if (outcome.status) return reply(outcome.status, {error: outcome.error});
    queued.push({id: 'qa-slug-' + seq, harness: body.harness, model: body.model, outcome: outcome,
                 due: outcome.held ? Infinity : polls + 2});
    return reply(202, {id: 'qa-slug-' + seq});
  }
  function resultRow(req) {
    var applied = req.outcome.result === 'applied';
    return {id: req.id, actor: 'qa-fixture', requested_at: null, applied_at: null, device: null,
            field: 'add-model', previous: 'v7', new: applied ? 'v7' : null, result: req.outcome.result,
            error: req.outcome.error, backup: null, restarted: [], pending: [], version: null,
            target: 'routing', account: null};
  }
  function patch(d) {
    polls += 1;
    queued = queued.filter(function (req) {
      if (req.due > polls) return true;
      results.push(resultRow(req));
      if (req.outcome.result === 'applied') added.push(req);
      return false;
    });
    var copy = JSON.parse(JSON.stringify(d));
    if (copy.routing_editor && copy.routing_editor.version === null) copy.routing_editor.version = 7;
    if (!results.length) return copy;
    copy.generated_at_epoch = Number(d.generated_at_epoch) + results.length;
    copy.settings = Object.assign({}, copy.settings, {
      results: ((copy.settings && copy.settings.results) || []).concat(results)
    });
    var catalog = copy.routing_editor && copy.routing_editor.catalog;
    if (catalog) added.forEach(function (req) {
      catalog[req.harness] = (catalog[req.harness] || []).concat([{model: req.model, efforts: EFFORTS.slice()}]);
    });
    return copy;
  }

  window.qaFixtureRelease = function () {
    queued.forEach(function (req) { req.due = Math.min(req.due, polls + 1); });
  };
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
