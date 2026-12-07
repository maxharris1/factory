"""Drive PR #3828's qa-1 and qa-2 scenarios against the local verify-factory lane over CDP."""
import base64, json, sys, time
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from tests.dashboard_test_support import _Chrome

ORIGIN, EVIDENCE = sys.argv[2], Path(sys.argv[3])
A40, B40 = "a" * 40, "b" * 40
WORDS = "Fix header overlap at 600px."
ASK = {
    "answer": "Your answer, in your words. It is posted on the PR for the builder.",
    "request-changes": "Your words for Request changes.",
    "change-criterion": "The new wording of the criterion. The reviewer checks this head against it at the same round.",
}
ROWS = {"acme/app#1": "answer", "acme/app#2": "change-criterion", "other/app#3": "request-changes"}

STUB = r"""
(function () {
  var real = window.fetch.bind(window);
  window.__acts = []; window.__actReplies = [];
  function reply(status, body) {
    return Promise.resolve(new Response(JSON.stringify(body), {status: status, headers: {'Content-Type': 'application/json'}}));
  }
  window.fetch = function (input, init) {
    var url = String(input && input.url || input);
    if (url.indexOf('/api/session') >= 0) return reply(200, {signed_in: true, login: 'qa', csrf: 'qa'});
    if (url.indexOf('/api/head') >= 0) return reply(200, {head: 'AAAA'});
    if (/\/api\/act(\?|$)/.test(url.replace(location.origin, ''))) {
      window.__acts.push(JSON.parse(init.body));
      var r = window.__actReplies.shift() || [201, {url: 'https://github.com/acme/app/pull/7#issuecomment-1'}];
      return reply(r[0], r[1]);
    }
    if (url.indexOf('status.json') >= 0) {
      return real(input, init).then(function (res) { return res.json(); }).then(function (d) {
        d.tickets.forEach(function (t) {
          if (t.record === 'acme/app#1') { t.actions = ['answer', 'close']; t.wait.comment_id = 'C1'; }
          if (t.record === 'acme/app#2') { t.wait.why = 'unsat'; t.wait.comment_id = 'C2'; t.actions = ['change-criterion', 'close']; }
          if (t.record === 'Other/APP#3') { t.wait.why = 'visual-qa-review'; t.pr = 7; t.actions = ['request-changes', 'close']; }
        });
        return reply(200, d);
      });
    }
    return real(input, init);
  };
})();
""".replace("AAAA", A40)

log = []
def say(line):
    log.append(line); print(line, flush=True)

def check(cond, what):
    say(("PASS " if cond else "FAIL ") + what)
    if not cond:
        raise SystemExit(f"failed: {what}")

def shot(c, name):
    data = c.send("Page.captureScreenshot", c.session, format="png")["data"]
    (EVIDENCE / name).write_bytes(base64.b64decode(data)); say(f"saved {name}")

def open_inbox(c, width):
    c.send("Emulation.setDeviceMetricsOverride", c.session, width=width, height=900, deviceScaleFactor=1, mobile=False)
    c.send("Page.enable", c.session)
    c.send("Page.addScriptToEvaluateOnNewDocument", c.session, source=STUB)
    c.send("Page.navigate", c.session, url=f"{ORIGIN}/inbox-repos/inbox.html")
    c.wait_for("document.readyState === 'complete' && document.getElementById('link-text') && document.getElementById('link-text').textContent === 'LIVE'", "LIVE")
    c.run("document.fonts.ready.then(() => true)")

ROW = "document.querySelector('#in-list li[data-key=\"{}\"]')"
TILE = "document.querySelector('#in-card button.in-opt[data-act=\"{}\"]')"
BAR = "document.querySelector('#in-card input[data-note=\"bar\"]')"
LAB = "document.querySelector('#in-card .in-note-lab')"
TOAST_BUTTONS = "Array.from(document.querySelectorAll('#in-toast button')).filter(b => !b.closest('[hidden]')).map(b => b.textContent)"
def toast_click(c, label):
    c.wait_for(f"{TOAST_BUTTONS}.includes({json.dumps(label)})", f"toast {label}")
    c.run(f"Array.from(document.querySelectorAll('#in-toast button')).filter(b => b.textContent === {json.dumps(label)}).pop().click(); true")

def pick(c, key, action):
    c.wait_for(f"!!{ROW.format(key)}", f"row {key}")
    c.run(f"{ROW.format(key)}.click(); true")
    c.wait_for(f"!!{TILE.format(action)} && !{TILE.format(action)}.disabled", f"{action} tile enabled on {key}")

def type_bar(c, text):
    c.run(f"(() => {{ const b = {BAR}; b.focus(); b.value = {json.dumps(text)}; b.dispatchEvent(new Event('input', {{bubbles: true}})); return true; }})()")

def qa1(width):
    c = _Chrome(Path(sys.argv[4]) / f"p1-{width}")
    try:
        open_inbox(c, width)
        say(f"== qa-1 at {width}px")
        for key, action in ROWS.items():
            pick(c, key, action)
            before = c.run("window.__acts.length")
            c.run(f"{TILE.format(action)}.click(); true")
            time.sleep(0.3)
            got = c.run(f"({{acts: window.__acts.length, focused: document.activeElement === {BAR}, lab: {LAB}.textContent, ph: {BAR}.getAttribute('placeholder'), over: document.documentElement.scrollWidth - document.documentElement.clientWidth}})")
            say(f"{key} blank {action}: {json.dumps(got)}")
            check(got["acts"] == before, f"{key} {action}: 0 /api/act POSTs")
            check(got["focused"], f"{key} {action}: focus on input[data-note=bar]")
            check(got["lab"] == ASK[action] and got["ph"] == ASK[action], f"{key} {action}: label and placeholder read the ask")
            check(got["over"] == 0, f"{key} {action}: no horizontal overflow")
        pick(c, "acme/app#1", "answer")
        c.run(f"{TILE.format('close')}.click(); true")
        c.wait_for(f"{TOAST_BUTTONS}.includes('Undo')", "held Close toast")
        say("card after Close: " + json.dumps(c.run("(document.querySelector('#in-card .in-card-title') || {}).textContent || null")))
        c.run(f"{ROW.format('acme/app#1')}.click(); true")
        c.wait_for(f"!!{TILE.format('answer')}", "answer tile on acme/app#1 with Close held")
        c.run(f"{TILE.format('answer')}.click(); true")
        time.sleep(0.3)
        got = c.run(f"({{acts: window.__acts.length, buttons: {TOAST_BUTTONS}, focused: document.activeElement === {BAR}, lab: {LAB}.textContent}})")
        say(f"held Close then blank answer: {json.dumps(got)}")
        check(got["acts"] == 0, "held Close + blank answer: 0 /api/act POSTs")
        check("Undo" in got["buttons"] and "Send now" in got["buttons"], "held Close toast still shows Undo and Send now")
        shot(c, f"blank-ask-{width}.png")
        toast_click(c, "Undo")
        time.sleep(0.3)
        say(f"after Undo of Close, POSTs: {c.run('window.__acts.length')}")
    finally:
        c.close()

def qa2():
    c = _Chrome(Path(sys.argv[4]) / "p2")
    try:
        open_inbox(c, 1080)
        say("== qa-2 at 1080px")
        for key, action in ROWS.items():
            pick(c, key, action)
            type_bar(c, WORDS)
            c.run(f"{TILE.format(action)}.click(); true")
            c.wait_for(f"{TOAST_BUTTONS}.includes('Send now')", "queued toast")
            got = c.run(f"({{buttons: {TOAST_BUTTONS}, bar: {BAR}.value, lab: {LAB}.textContent, acts: window.__acts.length}})")
            say(f"{key} {action} queued: {json.dumps(got)}")
            check("Undo" in got["buttons"] and "Send now" in got["buttons"], f"{key}: toast shows Undo and Send now")
            check(got["bar"] == "" and got["lab"] == "Optional note", f"{key}: bar blank, label Optional note")
            if key == "acme/app#1":
                shot(c, "queued-toast.png")
            toast_click(c, "Undo")
            c.wait_for(f"{BAR}.value === {json.dumps(WORDS)}", "Undo restores the words")
            check(True, f"{key}: Undo restores the bar text")
            c.run(f"{TILE.format(action)}.click(); true")
            toast_click(c, "Send now")
            c.wait_for(f"window.__acts.length === {got['acts'] + 1}", "one POST")
            say(f"{key} sent body: {json.dumps(c.run('window.__acts[window.__acts.length - 1]'))}")
            c.wait_for(f"!{TOAST_BUTTONS}.includes('Send now')", "toast settled")
        c.run(f"window.__actReplies.push([409, {{error: 'head-changed', head: {json.dumps(B40)}}}]); true")
        pick(c, "other/app#3", "request-changes")
        type_bar(c, WORDS)
        c.run(f"{TILE.format('request-changes')}.click(); true")
        toast_click(c, "Send now")
        c.wait_for(f"{TOAST_BUTTONS}.includes('Open')", "moved toast with Open")
        say(f"409 body: {json.dumps(c.run('window.__acts[window.__acts.length - 1]'))}")
        say(f"moved toast: {json.dumps(c.run('document.querySelector(\"#in-toast\").innerText'))}")
        toast_click(c, "Open")
        c.wait_for(f"{BAR}.value === {json.dumps(WORDS)}", "Open gives the words back")
        check(True, "Other/APP#3: Open puts the words back in the bar")
        c.wait_for(f"!!{TILE.format('request-changes')} && !{TILE.format('request-changes')}.disabled", "tile enabled")
        shot(c, "moved-resend.png")
        n = c.run("window.__acts.length")
        c.run(f"{TILE.format('request-changes')}.click(); true")
        toast_click(c, "Send now")
        c.wait_for(f"window.__acts.length === {n + 1}", "resend POST")
        acts = c.run("window.__acts")
        say("all /api/act bodies: " + json.dumps(acts))
        (EVIDENCE / "api-act-posts.json").write_text(json.dumps(acts, indent=2))
        by = lambda a: [x for x in acts if x.get("action") == a]
        for a in acts:
            check(a.get("words") == WORDS, f"{a.get('action')}: words is the bar text")
        check(all(x.get("expect_comment_id") == "C1" for x in by("answer")), "answer keeps expect_comment_id C1")
        check(all(x.get("expect_comment_id") == "C2" for x in by("change-criterion")), "change-criterion keeps expect_comment_id C2")
        heads = [x.get("head") for x in by("request-changes")]
        check(heads == [A40, A40, B40], f"request-changes heads first a*40 then b*40 after the move: {[h[:4] + '...' if h else h for h in heads]}")
    finally:
        c.close()

try:
    qa1(640); qa1(1080); qa2()
    say("RESULT: PASS")
finally:
    (EVIDENCE / "pass-test-output.txt").write_text("\n".join(log) + "\n")
