from __future__ import annotations

import json
import subprocess
from pathlib import Path

from lib.dashboard_page import app_css
from lib.dashboard_static import STATIC_DIR
from lib.telemetry import Replay, Scrubber
from tests.dashboard_test_support import NODE, needs_node
from tests.test_dashboard_run_view import SIGNED_IN, _frames, _job_snapshot, _threads

HARNESS = r"""
const fs = require('fs');

class Text {
  constructor(text) {
    this.nodeType = 3;
    this.tagName = '#text';
    this._text = String(text);
    this.parentNode = null;
  }
  get textContent() { return this._text; }
  set textContent(v) { this._text = String(v); }
  toJSON() { return this._text; }
}

class Element {
  constructor(tag) {
    this.nodeType = 1;
    this.tagName = String(tag).toLowerCase();
    this.className = '';
    this.attrs = {};
    this.children = [];
    this.parentNode = null;
  }
  set innerHTML(_v) { throw new Error('innerHTML is forbidden'); }
  set outerHTML(_v) { throw new Error('outerHTML is forbidden'); }
  insertAdjacentHTML() { throw new Error('insertAdjacentHTML is forbidden'); }
  appendChild(child) {
    if (child.parentNode) child.parentNode.removeChild(child);
    this.children.push(child);
    child.parentNode = this;
    return child;
  }
  removeChild(child) {
    this.children = this.children.filter(c => c !== child);
    child.parentNode = null;
    return child;
  }
  replaceChildren(...kids) {
    this.children.forEach(c => { c.parentNode = null; });
    this.children = [];
    kids.forEach(k => this.appendChild(k));
  }
  setAttribute(k, v) {
    const key = String(k).toLowerCase();
    if (key === 'style' || key.startsWith('on')) throw new Error('forbidden attr: ' + key);
    if (key === 'class') { this.className = String(v); return; }
    this.attrs[key] = String(v);
  }
  getAttribute(k) {
    const key = String(k).toLowerCase();
    if (key === 'class') return this.className;
    return Object.prototype.hasOwnProperty.call(this.attrs, key) ? this.attrs[key] : null;
  }
  get textContent() { return this.children.map(c => c.textContent).join(''); }
  set textContent(v) {
    this.replaceChildren();
    if (v !== '' && v !== null && v !== undefined) this.appendChild(new Text(v));
  }
  toJSON() {
    const out = {tag: this.tagName};
    if (this.className) out.cls = this.className;
    if (Object.keys(this.attrs).length) out.attrs = this.attrs;
    out.kids = this.children.map(c => c.toJSON());
    return out;
  }
}

const document = {
  createElement: tag => new Element(tag),
  createTextNode: text => new Text(text),
};

const src = fs.readFileSync(process.argv[2], 'utf8');
const rvMessage = new Function('document', src + '\nreturn rvMessage;')(document);
const records = JSON.parse(fs.readFileSync(process.argv[3], 'utf8'));

function tags(node) {
  if (typeof node === 'string') return [];
  return [node.tag].concat(...node.kids.map(tags));
}

const results = records.map(record => {
  const host = document.createElement('li');
  host.className = 'rv-say';
  rvMessage(host, record);
  const tree = host.toJSON();
  return {tree, text: host.textContent, tags: tags(tree).slice(1)};
});
process.stdout.write(JSON.stringify(results));
"""


def _render(tmp_path: Path, *records: dict | None) -> list[dict]:
    (tmp_path / "harness.js").write_text(HARNESS, encoding="utf-8")
    (tmp_path / "records.json").write_text(json.dumps(list(records)), encoding="utf-8")
    result = subprocess.run(
        [NODE, str(tmp_path / "harness.js"), str(STATIC_DIR / "js" / "run_message.js"), str(tmp_path / "records.json")],
        capture_output=True, text=True, timeout=30, check=False,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


@needs_node
def test_plain_text_and_paragraphs(tmp_path: Path) -> None:
    plain, multi, crlf, empty = _render(
        tmp_path,
        {"text": "Reading the drawer code."},
        {"text": "First paragraph.\nLine two.\n\nSecond paragraph.\n\n\nThird."},
        {"text": "One\r\n\r\nTwo"},
        {"text": ""},
    )
    assert plain["tree"]["kids"] == [{"tag": "p", "cls": "rm-p", "kids": ["Reading the drawer code."]}]
    assert plain["text"] == "Reading the drawer code."
    assert multi["tree"]["kids"] == [
        {"tag": "p", "cls": "rm-p", "kids": ["First paragraph.\nLine two."]},
        {"tag": "p", "cls": "rm-p", "kids": ["Second paragraph."]},
        {"tag": "p", "cls": "rm-p", "kids": ["Third."]},
    ]
    assert crlf["tree"]["kids"] == [
        {"tag": "p", "cls": "rm-p", "kids": ["One"]},
        {"tag": "p", "cls": "rm-p", "kids": ["Two"]},
    ]
    assert empty["tree"]["kids"] == []


@needs_node
def test_inline_code_bold_and_italic(tmp_path: Path) -> None:
    (out,) = _render(
        tmp_path,
        {"text": "Check **f-1.** in `claim_account` and *careful* math 2 * 3 * 4 with `**raw**`."},
    )
    assert out["tree"]["kids"] == [{
        "tag": "p",
        "cls": "rm-p",
        "kids": [
            "Check ",
            {"tag": "strong", "kids": ["f-1."]},
            " in ",
            {"tag": "code", "cls": "rm-code", "kids": ["claim_account"]},
            " and ",
            {"tag": "em", "kids": ["careful"]},
            " math 2 * 3 * 4 with ",
            {"tag": "code", "cls": "rm-code", "kids": ["**raw**"]},
            ".",
        ],
    }]
    assert "**" not in out["text"].replace("**raw**", "")
    assert "`" not in out["text"]


@needs_node
def test_nested_bold_italic_and_code(tmp_path: Path) -> None:
    nested, triple, snake = _render(
        tmp_path,
        {"text": "**see `run_message.js` and *italic***"},
        {"text": "***both***"},
        {"text": "keep claim_account_name as text"},
    )
    assert nested["tree"]["kids"] == [{
        "tag": "p",
        "cls": "rm-p",
        "kids": [{
            "tag": "strong",
            "kids": [
                "see ",
                {"tag": "code", "cls": "rm-code", "kids": ["run_message.js"]},
                " and ",
                {"tag": "em", "kids": ["italic"]},
            ],
        }],
    }]
    assert triple["tree"]["kids"] == [{
        "tag": "p",
        "cls": "rm-p",
        "kids": [{"tag": "strong", "kids": [{"tag": "em", "kids": ["both"]}]}],
    }]
    assert snake["tree"]["kids"] == [{"tag": "p", "cls": "rm-p", "kids": ["keep claim_account_name as text"]}]


@needs_node
def test_https_links_bare_urls_and_image_alt_text(tmp_path: Path) -> None:
    valid, wiki, bare, img = _render(
        tmp_path,
        {"text": "Read [the spec](https://example.com/docs?a=1#top) and [up](HTTPS://EXAMPLE.ORG/x)."},
        {"text": "See [wiki](https://en.wikipedia.org/wiki/Foo_(bar))."},
        {"text": "Bare https://example.com/path stays text."},
        {"text": "Diagram: ![flow chart](https://example.com/flow.png) and ![](local.png)."},
    )
    assert valid["tree"]["kids"] == [{
        "tag": "p",
        "cls": "rm-p",
        "kids": [
            "Read ",
            {
                "tag": "a",
                "cls": "rm-link",
                "attrs": {
                    "href": "https://example.com/docs?a=1#top",
                    "target": "_blank",
                    "rel": "noopener noreferrer",
                },
                "kids": ["the spec"],
            },
            " and ",
            {
                "tag": "a",
                "cls": "rm-link",
                "attrs": {
                    "href": "HTTPS://EXAMPLE.ORG/x",
                    "target": "_blank",
                    "rel": "noopener noreferrer",
                },
                "kids": ["up"],
            },
            ".",
        ],
    }]
    assert wiki["tree"]["kids"] == [{
        "tag": "p",
        "cls": "rm-p",
        "kids": [
            "See ",
            {
                "tag": "a",
                "cls": "rm-link",
                "attrs": {
                    "href": "https://en.wikipedia.org/wiki/Foo_(bar)",
                    "target": "_blank",
                    "rel": "noopener noreferrer",
                },
                "kids": ["wiki"],
            },
            ".",
        ],
    }]
    assert bare["tags"] == ["p"]
    assert bare["text"] == "Bare https://example.com/path stays text."
    assert "img" not in img["tags"] and "a" not in img["tags"]
    assert img["text"] == "Diagram: flow chart and ."


@needs_node
def test_untrusted_html_and_non_https_links_render_as_visible_text(tmp_path: Path) -> None:
    payload = "`<img src=x onerror=alert(1)>` and [x](javascript:alert(1))"
    raw_html = "<img src=x onerror=alert(1)> [a](http://example.com) [b](data:text/html,hi) [c](https://)"
    (ac3, extra) = _render(tmp_path, {"text": payload}, {"text": raw_html})
    assert "<img src=x onerror=alert(1)>" in ac3["text"]
    assert "[x](javascript:alert(1))" in ac3["text"]
    assert "img" not in ac3["tags"] and "a" not in ac3["tags"]
    assert ac3["tree"]["kids"] == [{
        "tag": "p",
        "cls": "rm-p",
        "kids": [
            {"tag": "code", "cls": "rm-code", "kids": ["<img src=x onerror=alert(1)>"]},
            " and [x](javascript:alert(1))",
        ],
    }]
    assert extra["tags"] == ["p"]
    assert extra["text"] == raw_html


@needs_node
def test_cut_flag_appends_message_cut_line_only_when_true(tmp_path: Path) -> None:
    cut_msg, empty_cut, not_cut, omitted, string_cut = _render(
        tmp_path,
        {"text": "Truncated output", "cut": True},
        {"text": "", "cut": True},
        {"text": "Complete output", "cut": False},
        {"text": "Complete output"},
        {"text": "Complete output", "cut": "true"},
    )
    assert cut_msg["tree"]["kids"][-1] == {"tag": "p", "cls": "rm-cut", "kids": ["message cut"]}
    assert empty_cut["tree"]["kids"] == [{"tag": "p", "cls": "rm-cut", "kids": ["message cut"]}]
    for item in (not_cut, omitted, string_cut):
        assert all(kid.get("cls") != "rm-cut" for kid in item["tree"]["kids"])


@needs_node
def test_multi_backtick_inline_code_preserves_contents(tmp_path: Path) -> None:
    js_snippet = "const msg = `Hi ${name}`;"
    double, padded, triple, in_bold, in_italic, in_link, unclosed_in_bold, html_in_double = _render(
        tmp_path,
        {"text": f"Use ``{js_snippet}`` here."},
        {"text": "Wrap `` `Hi ${name}` `` and `  ` and ` a`."},
        {"text": "Nested ```const x = ``a `b` c``;``` ok."},
        {"text": "**``const x = `a**b`;``**"},
        {"text": "*``const x = `a*b`;``*"},
        {"text": "[``const x = `a]b`;``](https://example.com/code)"},
        {"text": "**foo ``bar `baz**` qux**"},
        {"text": "``<img src=x onerror=alert(1)> `safe` ``"},
    )
    assert js_snippet in double["text"]
    assert double["tree"]["kids"] == [{
        "tag": "p",
        "cls": "rm-p",
        "kids": [
            "Use ",
            {"tag": "code", "cls": "rm-code", "kids": [js_snippet]},
            " here.",
        ],
    }]
    assert padded["tree"]["kids"] == [{
        "tag": "p",
        "cls": "rm-p",
        "kids": [
            "Wrap ",
            {"tag": "code", "cls": "rm-code", "kids": ["`Hi ${name}`"]},
            " and ",
            {"tag": "code", "cls": "rm-code", "kids": ["  "]},
            " and ",
            {"tag": "code", "cls": "rm-code", "kids": [" a"]},
            ".",
        ],
    }]
    assert triple["tree"]["kids"] == [{
        "tag": "p",
        "cls": "rm-p",
        "kids": [
            "Nested ",
            {"tag": "code", "cls": "rm-code", "kids": ["const x = ``a `b` c``;"]},
            " ok.",
        ],
    }]
    assert in_bold["tree"]["kids"] == [{
        "tag": "p",
        "cls": "rm-p",
        "kids": [{"tag": "strong", "kids": [{"tag": "code", "cls": "rm-code", "kids": ["const x = `a**b`;"]}]}],
    }]
    assert in_italic["tree"]["kids"] == [{
        "tag": "p",
        "cls": "rm-p",
        "kids": [{"tag": "em", "kids": [{"tag": "code", "cls": "rm-code", "kids": ["const x = `a*b`;"]}]}],
    }]
    assert in_link["tree"]["kids"] == [{
        "tag": "p",
        "cls": "rm-p",
        "kids": [{
            "tag": "a",
            "cls": "rm-link",
            "attrs": {
                "href": "https://example.com/code",
                "target": "_blank",
                "rel": "noopener noreferrer",
            },
            "kids": [{"tag": "code", "cls": "rm-code", "kids": ["const x = `a]b`;"]}],
        }],
    }]
    assert unclosed_in_bold["tree"]["kids"] == [{
        "tag": "p",
        "cls": "rm-p",
        "kids": [{
            "tag": "strong",
            "kids": [
                "foo ``bar ",
                {"tag": "code", "cls": "rm-code", "kids": ["baz**"]},
                " qux",
            ],
        }],
    }]
    assert "img" not in html_in_double["tags"]
    assert html_in_double["tree"]["kids"] == [{
        "tag": "p",
        "cls": "rm-p",
        "kids": [{"tag": "code", "cls": "rm-code", "kids": ["<img src=x onerror=alert(1)> `safe` "]}],
    }]


@needs_node
def test_unclosed_and_malformed_delimiters_fall_back_to_literal_text(tmp_path: Path) -> None:
    sample = "Stray ` tick, **unclosed bold, 2 * 3 * 4, `` empty, **** stars, and [link](https://"
    (out,) = _render(tmp_path, {"text": sample, "cut": True})
    assert out["tree"]["kids"] == [
        {"tag": "p", "cls": "rm-p", "kids": [sample]},
        {"tag": "p", "cls": "rm-cut", "kids": ["message cut"]},
    ]


def _walk_nodes(node):
    if isinstance(node, str):
        return
    yield node
    for kid in node.get("kids", []):
        yield from _walk_nodes(kid)


@needs_node
def test_heading_list_fence_code_bold_link_render_as_six_elements(tmp_path: Path) -> None:
    msg = (
        "# What I changed\n\n"
        "- Fix **f-1** in `claim_account`.\n"
        "- See [the spec](https://example.com/spec) and <img src=x onerror=alert(1)>.\n\n"
        "```python\n"
        "assert cap == 2  # <script>alert(1)</script>\n"
        "```"
    )
    (out,) = _render(tmp_path, {"text": msg})
    kids = out["tree"]["kids"]
    assert kids == [
        {"tag": "h3", "cls": "rm-h rm-h1", "kids": ["What I changed"]},
        {
            "tag": "ul",
            "cls": "rm-list",
            "kids": [
                {
                    "tag": "li",
                    "kids": [
                        "Fix ",
                        {"tag": "strong", "kids": ["f-1"]},
                        " in ",
                        {"tag": "code", "cls": "rm-code", "kids": ["claim_account"]},
                        ".",
                    ],
                },
                {
                    "tag": "li",
                    "kids": [
                        "See ",
                        {
                            "tag": "a",
                            "cls": "rm-link",
                            "attrs": {
                                "href": "https://example.com/spec",
                                "target": "_blank",
                                "rel": "noopener noreferrer",
                            },
                            "kids": ["the spec"],
                        },
                        " and <img src=x onerror=alert(1)>.",
                    ],
                },
            ],
        },
        {
            "tag": "pre",
            "cls": "rm-pre",
            "kids": [{"tag": "code", "kids": ["assert cap == 2  # <script>alert(1)</script>"]}],
        },
    ]
    forbidden_tags = {"script", "style", "iframe", "img"}
    for node in _walk_nodes(out["tree"]):
        assert node["tag"] not in forbidden_tags
        for attr in node.get("attrs", {}):
            assert not attr.lower().startswith("on")
            assert attr.lower() != "style"


@needs_node
def test_headings_levels_one_to_three_and_non_headings(tmp_path: Path) -> None:
    (out,) = _render(
        tmp_path,
        {
            "text": (
                "# One\n"
                "## Two with `code`\n"
                "### Three ##\n"
                "#5644 stays text\n"
                "#### Four stays text"
            ),
        },
    )
    assert out["tree"]["kids"] == [
        {"tag": "h3", "cls": "rm-h rm-h1", "kids": ["One"]},
        {"tag": "h4", "cls": "rm-h rm-h2", "kids": ["Two with ", {"tag": "code", "cls": "rm-code", "kids": ["code"]}]},
        {"tag": "h5", "cls": "rm-h rm-h3", "kids": ["Three"]},
        {"tag": "p", "cls": "rm-p", "kids": ["#5644 stays text\n#### Four stays text"]},
    ]


@needs_node
def test_bullet_numbered_and_one_level_nested_lists(tmp_path: Path) -> None:
    bullet_nested, ordered_nested, mixed = _render(
        tmp_path,
        {
            "text": (
                "Findings:\n"
                "- **f-1.** Cap check\n"
                "  - Move lock inside `claim_account`\n"
                "  * Keep signature\n"
                "- **f-2.** Concurrency test"
            ),
        },
        {
            "text": (
                "1. Reproduce failure\n"
                "   - Run two lanes\n"
                "   - Check count\n"
                "2. Apply fix"
            ),
        },
        {
            "text": (
                "- Bullet one\n"
                "1. Ordered one\n"
                "   1. Nested ordered"
            ),
        },
    )
    assert bullet_nested["tree"]["kids"] == [
        {"tag": "p", "cls": "rm-p", "kids": ["Findings:"]},
        {
            "tag": "ul",
            "cls": "rm-list",
            "kids": [
                {
                    "tag": "li",
                    "kids": [
                        {"tag": "strong", "kids": ["f-1."]},
                        " Cap check",
                        {
                            "tag": "ul",
                            "cls": "rm-list",
                            "kids": [
                                {"tag": "li", "kids": ["Move lock inside ", {"tag": "code", "cls": "rm-code", "kids": ["claim_account"]}]},
                                {"tag": "li", "kids": ["Keep signature"]},
                            ],
                        },
                    ],
                },
                {"tag": "li", "kids": [{"tag": "strong", "kids": ["f-2."]}, " Concurrency test"]},
            ],
        },
    ]
    assert ordered_nested["tree"]["kids"] == [
        {
            "tag": "ol",
            "cls": "rm-list",
            "kids": [
                {
                    "tag": "li",
                    "kids": [
                        "Reproduce failure",
                        {
                            "tag": "ul",
                            "cls": "rm-list",
                            "kids": [
                                {"tag": "li", "kids": ["Run two lanes"]},
                                {"tag": "li", "kids": ["Check count"]},
                            ],
                        },
                    ],
                },
                {"tag": "li", "kids": ["Apply fix"]},
            ],
        },
    ]
    assert mixed["tree"]["kids"] == [
        {"tag": "ul", "cls": "rm-list", "kids": [{"tag": "li", "kids": ["Bullet one"]}]},
        {
            "tag": "ol",
            "cls": "rm-list",
            "kids": [
                {
                    "tag": "li",
                    "kids": [
                        "Ordered one",
                        {"tag": "ol", "cls": "rm-list", "kids": [{"tag": "li", "kids": ["Nested ordered"]}]},
                    ],
                },
            ],
        },
    ]


@needs_node
def test_fenced_code_quotes_rules_and_tables_as_mono_source(tmp_path: Path) -> None:
    fences, quote_hr, table_msg = _render(
        tmp_path,
        {
            "text": (
                "````markdown\n"
                "```js\n"
                "const x = **not bold**;\n"
                "```\n"
                "````\n\n"
                "~~~sh\n"
                "pytest -q\n"
                "~~~"
            ),
        },
        {
            "text": (
                "> Keep **signature** intact.\n"
                ">\n"
                "> Second quoted line.\n\n"
                "---\n\n"
                "* * *\n\n"
                "After rule."
            ),
        },
        {
            "text": (
                "| Col A | Col B |\n"
                "| --- | --- |\n"
                "| <img src=x> | **raw** |"
            ),
        },
    )
    assert fences["tree"]["kids"] == [
        {"tag": "pre", "cls": "rm-pre", "kids": [{"tag": "code", "kids": ["```js\nconst x = **not bold**;\n```"]}]},
        {"tag": "pre", "cls": "rm-pre", "kids": [{"tag": "code", "kids": ["pytest -q"]}]},
    ]
    assert quote_hr["tree"]["kids"] == [
        {
            "tag": "blockquote",
            "cls": "rm-quote",
            "kids": [
                {"tag": "p", "cls": "rm-p", "kids": ["Keep ", {"tag": "strong", "kids": ["signature"]}, " intact."]},
                {"tag": "p", "cls": "rm-p", "kids": ["Second quoted line."]},
            ],
        },
        {"tag": "hr", "cls": "rm-hr", "kids": []},
        {"tag": "hr", "cls": "rm-hr", "kids": []},
        {"tag": "p", "cls": "rm-p", "kids": ["After rule."]},
    ]
    assert table_msg["tree"]["kids"] == [
        {
            "tag": "pre",
            "cls": "rm-src",
            "kids": ["| Col A | Col B |\n| --- | --- |\n| <img src=x> | **raw** |"],
        },
    ]
    for forbidden in ("table", "tr", "td", "th", "img", "strong"):
        assert forbidden not in table_msg["tags"]


@needs_node
def test_malformed_blocks_fall_back_to_plain_text(tmp_path: Path) -> None:
    unclosed_fence, deep_list, deep_quote, blank_markers, missing_record = _render(
        tmp_path,
        {"text": "Before.\n\n```js\nconst x = <script>1</script>;", "cut": True},
        {"text": "- level 1\n  - level 2\n    - level 3\n\n## Still renders"},
        {"text": "> one\n> > two\n> > > three"},
        {"text": "##   \n-   "},
        None,
    )
    assert unclosed_fence["tree"]["kids"] == [
        {"tag": "p", "cls": "rm-p", "kids": ["Before."]},
        {"tag": "p", "cls": "rm-p", "kids": ["```js\nconst x = <script>1</script>;"]},
        {"tag": "p", "cls": "rm-cut", "kids": ["message cut"]},
    ]
    assert "pre" not in unclosed_fence["tags"] and "script" not in unclosed_fence["tags"]
    assert deep_list["tree"]["kids"] == [
        {"tag": "p", "cls": "rm-p", "kids": ["- level 1\n  - level 2\n    - level 3"]},
        {"tag": "h4", "cls": "rm-h rm-h2", "kids": ["Still renders"]},
    ]
    assert "ul" not in deep_list["tags"]
    assert "three" in deep_quote["text"]
    assert blank_markers["tags"] == ["p"]
    assert missing_record["tree"]["kids"] == []


def test_renderer_source_has_no_html_sinks() -> None:
    src = (STATIC_DIR / "js" / "run_message.js").read_text(encoding="utf-8")
    for sink in ("innerHTML", "outerHTML", "insertAdjacentHTML", "eval(", "new Function", ".style"):
        assert sink not in src


def test_run_message_css_is_bundled_without_raw_hex_or_radius() -> None:
    css = (STATIC_DIR / "css" / "run_message.css").read_text(encoding="utf-8")
    assert css in app_css()
    for selector in (".rm-p", ".rm-code", ".rm-link", ".rm-cut", ".rm-h", ".rm-list", ".rm-pre", ".rm-src", ".rm-quote", ".rm-hr"):
        assert selector in css
    for decl in ("overflow-x:auto", "white-space:pre", "max-width:100%", "list-style:disc", "list-style:decimal"):
        assert decl in css
    assert "#" not in css
    assert "border-radius" not in css


@needs_node
def test_run_view_renders_assistant_messages_via_run_message(tmp_path: Path) -> None:
    frames = _frames(
        {"seq": 1, "ts": 100.0, "kind": "assistant", "text": "Reading the drawer code."},
        {
            "seq": 2,
            "ts": 101.0,
            "kind": "assistant",
            "text": "**Done** in `run_message.js` with [spec](https://example.com/spec).",
            "cut": True,
        },
        {
            "seq": 3,
            "ts": 102.0,
            "kind": "assistant",
            "text": "`<img src=x onerror=alert(1)>` and [x](javascript:alert(1))",
        },
        {
            "seq": 4,
            "ts": 103.0,
            "kind": "assistant",
            "text": "## Summary\n\n- Item one\n- Item two\n\n```py\nprint(1)\n```",
        },
    )
    _, out = _threads(tmp_path, _job_snapshot(tmp_path), SIGNED_IN, actions=frames)
    html = out["html"]["storyview"]
    assert '<p class="rm-p">Reading the drawer code.</p>' in html
    assert '<strong>Done</strong> in <code class="rm-code">run_message.js</code>' in html
    assert '<a class="rm-link" href="https://example.com/spec" target="_blank" rel="noopener noreferrer">spec</a>' in html
    assert '<p class="rm-cut">message cut</p>' in html
    assert '<code class="rm-code">&lt;img src=x onerror=alert(1)&gt;</code> and [x](javascript:alert(1))' in html
    assert '<h4 class="rm-h rm-h2">Summary</h4>' in html
    assert '<ul class="rm-list"><li>Item one</li><li>Item two</li></ul>' in html
    assert '<pre class="rm-pre"><code>print(1)</code></pre>' in html
    assert "<img " not in html
    assert 'href="javascript:' not in html


@needs_node
def test_recorded_assistant_message_preserves_markdown_blocks_and_redaction(tmp_path: Path) -> None:
    msg = (
        "# Build results\n\n"
        "- First\n"
        "  - Nested detail\n"
        "- Second\n\n"
        "```py\n"
        "def run():\n"
        "    return 1\n"
        "```\n\n"
        "> Quoted note\n\n"
        "---\n\n"
        "`check` **passed** with secret-val-99 [details](https://example.org/run)"
    )
    scrub = Scrubber({"DEPLOY_SECRET": "secret-val-99"})
    direct_record = Replay(None, scrub).assistant_text(msg)

    streamed = Replay(None, Scrubber({"DEPLOY_SECRET": "secret-val-99"}))
    emitted: list[dict] = []
    streamed.emit = lambda now, kind, **fields: emitted.append({"seq": 1, "ts": now, "kind": kind, **fields}) or 1
    for cut in (14, 24, 34, 60, len(msg)):
        prev = 0 if cut == 14 else {24: 14, 34: 24, 60: 34, len(msg): 60}[cut]
        streamed.assistant(100.0, "assistant", msg[prev:cut], done=cut == len(msg))
    assert len(emitted) == 1
    streamed_record = emitted[0]

    for rec in (direct_record, streamed_record):
        assert "secret-val-99" not in rec["text"]
        assert "https://example.org/run" not in rec["text"]
        assert "[redacted-env]" in rec["text"]
        assert "[redacted-url]" in rec["text"]

    recorded_direct, recorded_streamed = _render(tmp_path, direct_record, streamed_record)
    expected_tags = ["h3", "ul", "li", "ul", "li", "li", "pre", "code", "blockquote", "p", "hr", "p", "code", "strong"]
    for out in (recorded_direct, recorded_streamed):
        assert out["tags"] == expected_tags
        kids = out["tree"]["kids"]
        assert kids[0] == {"tag": "h3", "cls": "rm-h rm-h1", "kids": ["Build results"]}
        assert kids[2] == {"tag": "pre", "cls": "rm-pre", "kids": [{"tag": "code", "kids": ["def run():\n    return 1"]}]}
        for node in _walk_nodes(out["tree"]):
            assert node["tag"] not in {"script", "style", "iframe", "img"}
            for attr in node.get("attrs", {}):
                assert not attr.lower().startswith("on")
                assert attr.lower() != "style"

    _, view_out = _threads(tmp_path, _job_snapshot(tmp_path), SIGNED_IN, actions=_frames(streamed_record))
    html = view_out["html"]["storyview"]
    assert '<h3 class="rm-h rm-h1">Build results</h3>' in html
    assert '<ul class="rm-list"><li>First<ul class="rm-list"><li>Nested detail</li></ul></li><li>Second</li></ul>' in html
    assert '<pre class="rm-pre"><code>def run():\n    return 1</code></pre>' in html
    assert '<blockquote class="rm-quote"><p class="rm-p">Quoted note</p></blockquote>' in html
    assert '<hr class="rm-hr">' in html
    assert '<code class="rm-code">check</code> <strong>passed</strong> with [redacted-env]' in html
    assert "secret-val-99" not in html
    assert "https://example.org/run" not in html
