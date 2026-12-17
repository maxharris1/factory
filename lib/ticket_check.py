"""Read-only preview of what the feeder will do with a ticket draft (#4867, P00-07B).

Composes parse_intake, parse_gate_lines, and plan_mode_for without network calls,
dispatch, disk I/O, or fixture-existence checks.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Collection, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Literal

from markdown_it import MarkdownIt
from markdown_it.token import Token

from lib import journeys as qa_journeys
from lib.dispatcher import Comment
from lib.evidence.criteria import (
    TEXT_LIMIT,
    Criterion,
    criteria_evidence,
    issue_criteria,
    numbered,
    quoted_ticket,
)
from lib.evidence.scenarios import EditedTag, LiveScenarios, from_plan, qa_scenarios
from lib.factory_md import FactoryConfig
from lib.feeder.gates import PlanMode, plan_mode_for
from lib.feeder.template import (
    _OPS_ACTION,
    _OPS_TAG,
    BODY_LIMIT,
    _has_design_heading,
    _section_items,
    _unfenced,
    parse_intake,
    ui_surface_warnings,
)
from lib.feeder_gates import (
    Progress,
    Ref,
    github_refs,
    is_main_fix,
    linear_status,
    parse_gate_lines,
    unfenced_lines,
)
from lib.followups import split_parent
from lib.journeys import (
    _QA_TAG,
    NO_VERIFY,
    FeatureMap,
    Journey,
    QaPlan,
    map_problems,
    match_pr_surface,
    qa_plan,
    qa_tag,
)
from lib.split_coverage import _extract_req_tags

CriterionOwner = Literal["review", "qa", "operator"]
CriterionAssignment = Literal[
    "qa-tag",
    "review-mapped",
    "review-default",
    "ops-tag",
    "ops-inferred",
]
QaGateStatus = Literal["covered", "uncovered", "unreachable", "not-applicable"]
QaGateMode = Literal["block", "report", "off"]
FindingSeverity = Literal["error", "warning"]
StartState = Literal["building", "planning"]
BriefTagKind = Literal["qa-tag-changed", "qa-tag-added", "qa-tag-removed", "qa-criterion-removed"]

TITLE_LIMIT = 180
CRITERIA_TEXT_LIMIT = TEXT_LIMIT

_MARKDOWN = MarkdownIt("commonmark").enable("strikethrough")
_AC_PREFIX = re.compile(r"^(ac-\d+)\s*:\s*", re.IGNORECASE)
_SPLIT_MARKER_LINE = re.compile(r"<!-- orch-split plan=(\S+) part=(\d+) -->")

_DEFECT_FIELD: dict[str, str] = {
    "no-criteria": "Acceptance criteria",
    "other-prs-criterion": "Acceptance criteria",
    "no-risk": "Risk",
    "no-plan-first": "Plan first",
    "no-depends-on": "Depends on",
    "bad-type": "Type",
    "bad-target-branch": "Target branch",
    "stack-without-depends": "Depends on",
    "bad-design-ref": "Design ref",
    "features-unknown": "Features",
    "features-exists": "Features",
    "features-no-verify": "Features",
    "qa-no-features": "Features",
    "features-unbound": "Acceptance criteria",
}

_HEADER_NAMES: dict[str, str] = {
    "risk": "Risk",
    "plan first": "Plan first",
    "depends on": "Depends on",
    "blocked by": "Blocked by",
    "conflicts with": "Conflicts with",
    "touches": "Touches",
    "type": "Type",
    "target branch": "Target branch",
    "features": "Features",
    "design ref": "Design ref",
}

_HEADER_LINE = re.compile(
    r"^\s*(?:[-*+]\s+|\d+[.)]\s+)?"
    r"(?P<open>\*\*|__)?\s*"
    r"(?P<kind>risk|plan\s+first(?:\s*\(yes\s*/\s*no\))?|depends\s+on|blocked\s+by|"
    r"conflicts\s+with|touches|type|target\s+branch|features|design\s+ref)"
    r"(?:\s*(?P<close>\*\*|__))?"
    r"(?:"
    r"\s*(?P<colon>:)(?(open)(?(close)|(?P<after>(?P=open))?))\s*(?P<colon_val>.*)"
    r"|\s+(?P<bare_val>.*)"
    r")$",
    re.IGNORECASE,
)
_WRAPPED_EMPHASIS = re.compile(r"^(\*\*|__)(?P<inner>.+)\1$")
_STANDALONE_NONE = re.compile(r"^[`'\"]?none[`'\"]?\.?$", re.IGNORECASE)
_LINEAR_KEY = re.compile(r"\b[A-Z][A-Z0-9]*-\d+\b")
_URL_BODY = r"https?://[^\s,;()\[\]<>`'\"]+"
_URL_CANDIDATE = re.compile(_URL_BODY, re.IGNORECASE)
_URL_TRAIL = ".:!?*_~"
_GH_ISSUE_URL_PREFIX = re.compile(
    r"^https?://github\.com/[\w.-]+/[\w.-]+/(?:issues|pull)/",
    re.IGNORECASE,
)
_GH_ISSUE_URL = re.compile(
    r"^https?://github\.com/[\w.-]+/[\w.-]+/(?:issues|pull)/(?P<num>\d+)(?:[/?#].*)?$",
    re.IGNORECASE,
)
_LINEAR_ISSUE_URL = re.compile(
    r"^https?://linear\.app/[^/\s()]+/issue/[A-Z][A-Z0-9]*-\d+(?:[/?#].*)?$",
    re.IGNORECASE,
)
_MD_LINK = re.compile(
    rf"\[(?P<label>[^\]\n]*)\]\(\s*<?(?P<url>{_URL_BODY})>?"
    r"(?:\s+(?:\"[^\"\n]*\"|'[^'\n]*'))?\s*\)",
    re.IGNORECASE,
)
_GATE_ENTRY_PART = re.compile(
    rf"{_MD_LINK.pattern}"
    r"|\([^()\n]*\)"
    r"|(?P<delim>[,;]+|\s+(?:and|or|&)\s+)",
    re.IGNORECASE,
)
_EDGE_CONJUNCTION = re.compile(
    r"^(?:(?:and|or|&)\s+)+|(?:\s+(?:and|or|&))+$",
    re.IGNORECASE,
)
_VALID_HASH_REF = re.compile(r"^(?:[\w.-]+/[\w.-]+)?#\d{1,18}$")
_OVERSIZED_HASH_REF = re.compile(r"^(?:[\w.-]+/[\w.-]+)?#\d{19,}$")
_HASH_ENTRY = re.compile(
    r"(?:(?:(?:open|draft)\s+)?(?:PRs?|pull\s+requests?|issues?)\s+)?[^\s,;()\[\]]*#[^\s,;()\[\]]*",
    re.IGNORECASE,
)
_SCHEMELESS_REF_URL = re.compile(
    r"^(?:(?:www\.)?(?:github\.com|linear\.app)/|[\w.-]+/[\w.-]+/(?:issues|pull)/)",
    re.IGNORECASE,
)
_PREFIXED_NUMBER_REF = re.compile(
    r"(?:^|(?<=[\s,;()\[\]]))[`'\"*_~<]*"
    r"(?:(?:open|draft)\s+)?"
    r"(?P<prefix>(?:PRs?|pull\s+requests?|issues?)(?:\s*:\s*|\s+|-|(?=\d)))"
    r"[`*_~]*"
    r"(?P<target>\d[^\s,;()\[\]`'\"<>]*"
    r"(?:\s*(?:-|–|—|/|\.\.)\s*\d[^\s,;()\[\]`'\"<>]*)*)",
    re.IGNORECASE,
)
_BARE_NUMBER_RANGE = re.compile(
    r"^(?:(?:-|–|—|/|\.\.)\s*)?\d+(?:\s*(?:-|–|—|/|\.\.)\s*\d*)*$"
)
_BARE_NUMBER_TOKEN = re.compile(r"^\d+(?:(?:-|–|—|/|\.\.)\d*)*$")
_ENTRY_LEAD = "`'\"*_~<"
_ENTRY_TRAIL = "`'\"*_~>.:!?"
_PARENS = re.compile(r"\([^)]*\)")
_LINE_SUFFIX = re.compile(r":\d+(?:-\d+)?$")
_URI_SCHEME = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*:")
_PATH_LEAD = "`'\"([<*"
_PATH_TRAIL = "`'\")]>,;:.!?*"
_PATH_WORDS = frozenset({"and", "or", "&", "none"})

_CUT_MARKER = re.compile(
    r"\[cut at \d+(?: of \d+)? characters[^\]]*\]"
    r"|\[cut \d+ characters and \d+ criteria from the end\]",
    re.IGNORECASE,
)

_INLINE_CODE = re.compile(r"(`+)(?:(?!\1).)*?\1")
_REPLACE_WITH = re.compile(r"\bREPLACE_WITH_[A-Z0-9_]+\b")
_MUSTACHE = re.compile(r"\{\{[^{}\n]+\}\}")
_BRACKET_PLACEHOLDER = re.compile(
    r"\[\s*(?:Ground\s+in\s+repo[^\]]*|TBD|TODO|FIXME|XXX"
    r"|(?:insert|fill\s+in|add|replace|placeholder)\b[^\]]*)\s*\]",
    re.IGNORECASE,
)
_WORD_PLACEHOLDER = re.compile(r"\b(?:TODO|TBD|FIXME|XXX)\b")
_ANGLE_CANDIDATE = re.compile(r"<(?![!/\s])([^<>\n]{1,64})>")

_HTML_TAGS = frozenset({
    "a", "abbr", "b", "blockquote", "br", "code", "dd", "del", "details", "div", "dl", "dt",
    "em", "h1", "h2", "h3", "h4", "h5", "h6", "hr", "i", "img", "input", "ins", "issue", "kbd",
    "li", "mark", "ol", "p", "pre", "q", "s", "samp", "script", "section", "small", "span",
    "strong", "style", "sub", "summary", "sup", "table", "tbody", "td", "textarea", "tfoot",
    "th", "thead", "tr", "u", "ul", "var",
})
_ANGLE_PLACEHOLDER_WORDS = frozenset({
    "branch", "command", "description", "feature", "field", "file", "id", "issue", "journey",
    "key", "n", "name", "number", "output", "owner", "path", "placeholder", "pr", "ref", "repo",
    "scope", "sha", "slug", "target", "tbd", "text", "ticket", "todo", "url", "value",
})

_REVIEW_TAG = re.compile(r"^(?:review\s*:|\(review\)|\[review\])\s*", re.IGNORECASE)
_PROOF_SECTION_HEADING = re.compile(
    r"^(?:proof(?:\s+(?:mapping|plan|ownership))?|verification(?:\s+(?:mapping|plan))?"
    r"|criterion\s*(?:->|→)\s*(?:work\s*(?:->|→)\s*)?proof|verify,\s*live)\s*:?$",
    re.IGNORECASE,
)
_NOT_LIVE_LINE = re.compile(r"^(?:[-*+]\s+)?not\s+live\s*:\s*(?P<rest>.+)$", re.IGNORECASE)
_NOT_LIVE_AC = re.compile(r"\b(ac-\d+)\b", re.IGNORECASE)
_PROOF_LINE_AC = re.compile(
    r"^(?:[-*+]\s+|\|\s*)?(?:\*\*|__|`)?(?P<id>ac-\d+)(?:\*\*|__|`)?"
    r"(?:\s*(?::|->|→|\||—|–|-|\(|\[))(?P<rest>.*)$",
    re.IGNORECASE,
)
_PROOF_OWNER_QA = re.compile(
    r"^\s*(?:qa\b|(?:\(|\[)\s*qa\b|\|\s*qa\s*\||owner\s*[:=]\s*qa\b)",
    re.IGNORECASE,
)
_PROOF_OWNER_REVIEW = re.compile(
    r"(?:^\s*(?:review\b|(?:\(|\[)\s*review\b|\|\s*review\s*\||owner\s*[:=]\s*review\b)"
    r"|\b(?:not\s+live|unit\s+tests?|automated\s+(?:browser\s+)?tests?|browser\s+tests?|"
    r"integration\s+tests?|contract\s+tests?|snapshot\s+tests?|pytest|vitest|jest|"
    r"verified\s+by\s+(?:review|test|pytest)|::test_|\btest_[A-Za-z0-9_]+)\b)",
    re.IGNORECASE,
)

_UI_VIEWPORT_DIMS = re.compile(r"\b\d{3,4}\s*(?:x|×|by)\s*\d{3,4}\b", re.IGNORECASE)
_UI_PX = re.compile(r"\b\d+(?:\.\d+)?\s*(?:css\s+)?px\b", re.IGNORECASE)
_UI_AMBIGUOUS_METRIC = re.compile(r"\baspect\s+ratio\b", re.IGNORECASE)
_UI_VISIBLE = re.compile(r"\bvisible\b", re.IGNORECASE)
_SEQUENCE_WORD = r"(?:(?:then|now|still|also|again|immediately|finally)\s+)?"
_UI_VIEWPORT_LAYOUT = re.compile(
    r"(?:\bat\s+(?:a\s+)?\d{3,4}\s*(?:css\s+)?px\s+(?:wide|viewport|width|screen)\b"
    r"|\b(?:viewport|breakpoint|touch\s+targets?|horizontal\s+scroll|sideways\s+scroll|"
    r"scrolls?\s+sideways|horizontal\s+overflow|visual\s+regression|visual\s+parity|"
    r"pixel[- ]exact|above\s+the\s+fold|sticky\s+(?:header|bar|frame|screen|footer))\b"
    r"|\b(?:on\s+(?:a\s+)?(?:phone|mobile|desktop|tablet)\b"
    r"(?![\s-]+(?:networks?|networking|cellular|carriers?|roaming|data|connections?|connectivity|"
    r"bandwidth|latency|timeouts?|outages?|disconnects?|failovers?|signals?|links?|sockets?|"
    r"modems?|hotspots?|tethering|vpns?|prox(?:y|ies)|traffic|requests?|apis?|backends?|servers?|"
    r"services?|webhooks?|sync|3g|4g|5g|lte|tcp|udp|tls|dns|sms|calls?|numbers?|verification|"
    r"auth|tokens?|billing|plans?|sim)\b)"
    r"|at\s+(?:phone|mobile|desktop|tablet)\s+(?:(?:portrait|landscape)\s+)?"
    r"(?:width|viewport|size|screens?|breakpoints?)\b"
    r"|(?:phone|mobile|desktop|tablet)\s+(?:(?:portrait|landscape)\s+)?"
    r"(?:layout|views?|appearance|screens?|breakpoints?)\b))",
    re.IGNORECASE,
)
_UI_INTERACTION = re.compile(
    r"(?:\b(?:clicking|tapping|hovering|scrolling|dragging|focusing)\s+"
    r"(?:the|a|an|on|to|in|through|past|down|up)\b"
    r"|\b(?:click|tap|hover|drag|focus|scroll)\s+(?:the|a|an|on)\s+"
    r"(?:[a-z0-9-]+\s+){0,3}(?:button|link|tab|row|card|item|chip|cell|toggle|checkbox|"
    r"input|menu|drawer|modal|dialog|icon|control|scrubber|thumbnail|bar|area|page|panel|view|list)\b"
    r"|\b(?:opens?\s+(?:(?:the|a|an)\s+)?(?:(?:[a-z0-9-]+\s+)?(?:drawer|modal|dialog|dropdown|popover|tooltip|sidebar)|"
    r"(?:lane\s+)?(?:page|view)|tab)|"
    r"closes?\s+(?:(?:the|a|an)\s+)?(?:[a-z0-9-]+\s+)?(?:drawer|modal|dialog|dropdown|popover))\b"
    r"|\b(?:sign(?:s|ed|ing)?\s+in\s+(?:with|as|via|on)|after\s+reloading\s+the\s+page|"
    r"page\s+reload|in\s+the\s+browser|in\s+headless\s+chrom(?:e|ium))\b)",
    re.IGNORECASE,
)
_UI_VISUAL_STATE = re.compile(
    r"(?:\b(?:visual\s+state|visually\s+(?:matches?|identical|unchanged|distinct)|"
    r"both\s+lane\s+views|lane\s+views?\s+(?:are|stay|remain))\b"
    r"|\bscreenshots?\b(?![\s-]+(?:round[- ]?trips?|storage|uploads?|downloads?|objects?|keys?|urls?|"
    r"buckets?|blobs?|bytes?|hashes?|digests?|receipts?|manifests?|metadata|retention|cleanup|"
    r"prun(?:e|ing)|purg(?:e|ing)|expir(?:y|ation|ing)|ttl|presign(?:ed)?|s3|r2|gcs)\b)"
    r"|\b(?:stays?\s+visible|remains?\s+visible|"
    r"leaves?\s+(?:the\s+)?\w+(?:\s+\w+){0,3}\s+visible|"
    r"visible\s+(?:on\s+(?:the\s+)?(?:page|screen)|in\s+the\s+(?:ui|browser|viewport|page))|"
    r"(?:shows?|displays?|appears?)\s+(?:a\s+|an\s+|the\s+)?visible|"
    rf"(?:ui|page|screen)\s+{_SEQUENCE_WORD}(?:shows?|displays?|renders?|updates?|stays?|remains?)|"
    r"does\s+not\s+scroll|no\s+(?:horizontal|sideways)\s+(?:scroll|overflow)|"
    r"spans?\s+the\s+(?:full\s+)?width|"
    r"measures?\s+at\s+least\s+\d+(?:\.\d+)?\s*(?:css\s+)?px)\b)",
    re.IGNORECASE,
)
_UI_VIEW_RESULT = re.compile(
    r"\bat\s+\d{3,4}\s+wide\b"
    rf"|\b(?:panels?|views?)\s+{_SEQUENCE_WORD}(?:shows?|displays?|renders?|hides?)\b"
    rf"|\bnotices?\s+{_SEQUENCE_WORD}(?:appears?|disappears?|is\s+(?:visible|hidden|shown))\b"
    r"|\b(?:shows?|displays?|renders?)\s+(?:[\w-]+\s+){0,3}notices?\b",
    re.IGNORECASE,
)
_REQ_TAG_GROUP = re.compile(r"\([^()]*\breq\s*:[^()]*\)", re.IGNORECASE)
_UI_WIDGET = re.compile(
    r"\b(?:modals?|dialogs?|drawers?|toasts?|tooltips?|dropdowns?|popovers?|sidebars?|navbars?|breadcrumbs?|"
    r"scrubbers?|thumbnails?|carousels?|banners?|empty\s+states?|loading\s+spinners?|skeletons?|buttons?|"
    r"checkbox(?:es)?|badges?)\b"
    r"(?!\s+(?:fields?|keys?|columns?|values?|counts?|propert(?:y|ies)|attributes?|flags?|params?|parameters?|"
    r"settings?|ids?|entry|entries)\b)",
    re.IGNORECASE,
)
_UI_COLOUR_WORD = r"(?:red|green|orange|amber|yellow|blue|cyan|teal|purple|violet|magenta|pink|grey|gray)"
_UI_COLOUR_TARGET = (
    r"(?:text|outlines?|borders?|lines?|backgrounds?|tints?|highlights?|underlines?|stripes?|strips?|"
    r"dots?|squares?|fills?)"
)
_UI_COLOUR = re.compile(
    rf"\b(?:{_UI_COLOUR_WORD}\s+{_UI_COLOUR_TARGET}"
    rf"|{_UI_COLOUR_TARGET}\s+(?:is|are|turns?|stays?|remains?|becomes?)\s+{_UI_COLOUR_WORD}"
    rf"|(?:in|tinted)\s+{_UI_COLOUR_WORD})\b(?!-)",
    re.IGNORECASE,
)
_UI_DISPLAY_VERB = re.compile(
    r"\b(?:show(?:s|n)?|display(?:s|ed)?|renders?|appears?|visible|hidden|hides?|disappears?|opens?|closes?|stays?|"
    r"remains?|spans?|fits?|stacks?|stacked|collaps(?:es?|ed)|expands?|expanded|align(?:s|ed)?|"
    r"wraps?|truncat(?:es?|ed)|clips?|clipped|overlaps?|overflows?|center(?:s|ed)?|pins?|pinned|unchanged)\b",
    re.IGNORECASE,
)
_COORDINATED_OBJECT = re.compile(
    r"[\s,]*(?:(?:and|or)\s+)?"
    rf"(?![^.;!?]*(?:{_UI_DISPLAY_VERB.pattern}|\b(?:is|are|was|were|has|have|had|does|do|did|returns?|"
    r"contains?|includes?|writes?|sends?|emits?|stores?|refuses?|rejects?|accepts?|responds?|fails?|exits?|"
    r"raises?|matches?|must|should|will|can|cannot|may)\b))[^.;!?]*",
    re.IGNORECASE,
)
_RELATIVE_CLAUSE = re.compile(r"\b(?:that|which|who|whose)\b[^.;!?]*", re.IGNORECASE)
_DATA_ASSERTION = re.compile(
    r"\b(?:logs?|records?|payloads?|responses?|json|output|stdout|stderr|events?|traces?)(?:\s+entr(?:y|ies))?\s+"
    rf"{_SEQUENCE_WORD}{_UI_DISPLAY_VERB.pattern}.*?(?=[.;!?](?:\s|$)|,\s+(?:and|but|while|then)\b|"
    r"(?:,\s+|\s+(?:and|but|while|then)\s+)(?:the|a|an|each|every|its|their)\s+(?:[\w-]+\s+){0,3}?"
    rf"{_SEQUENCE_WORD}{_UI_DISPLAY_VERB.pattern}|$)",
    re.IGNORECASE,
)
_SENTENCE = re.compile(r"[^.;!?]+")
_API_CONTEXT = re.compile(r"\b(?:apis?|endpoints?|json|responses?|payloads?)\b", re.IGNORECASE)
_API_PAGE = re.compile(
    r"(?:\b(?P<owner>[\w-]+)'s\s+|\b(?P<pronoun>its|their)\s+)?\b(?P<ordinal>first|last|next|previous|prior|final|\d+(?:st|nd|rd|th)?)\s+page\b",
    re.IGNORECASE,
)
_API_FRAME = re.compile(r"^\s*(?:in|within|from|for|across|of)\b", re.IGNORECASE)
_PAGINATION = re.compile(r"\b(?:paginat\w*|paged|pages)\b", re.IGNORECASE)
_UI_LABEL_NOUN = (
    r"(?:error\s+(?:messages?|texts?|copy|notices?|alerts?|banners?|toasts?|cards?|summaries?|labels?|badges?|dialogs?|modals?|states?)|"
    r"messages?|warnings?|notices?|alerts?|texts?|labels?|badges?|cards?|forms?|"
    r"previews?|panels?|views?|viewers?|panes?|pages?|banners?|toasts?|modals?|dialogs?|"
    r"drawers?|tooltips?|buttons?|links?|icons?|tabs?|summaries?)"
)
_UI_LAYOUT_SUBJECT = (
    rf"(?:{_UI_LABEL_NOUN}|"
    r"headers?|footers?|nav(?:igation)?|menus?|toolbars?|sidebars?|navbars?|"
    r"layouts?|grids?|columns?|rows?|containers?|sections?|"
    r"titles?|headings?|subheadings?|captions?|copy|paragraphs?|"
    r"(?:input|form|text|search|key)\s+fields?|inputs?|controls?|actions?|chips?|cells?|"
    r"checkboxes?|toggles?|avatars?|thumbnails?|carousels?|scrubber|spinners?|skeletons?)"
)
_UI_WRAPPED_GUARD = (
    r"(?!\s+in\s+(?:a\s+|an\s+|the\s+)?(?:json|xml|yaml|http|envelope|response|payload|object)\b)"
)
_LINE_COUNT = r"(?:a\s+(?:single|second|new|next)|the\s+next|one|two|three|four|multiple|several|\d+)"
_COL_COUNT = r"(?:a\s+single|one|two|three|four|\d+)"
_UI_LAYOUT_WITH_METRIC = re.compile(
    rf"\b(?:fits?\s+(?:on(?:to)?\s+{_LINE_COUNT}\s+lines?|in(?:to)?\s+{_COL_COUNT}\s+columns?|"
    r"within\s+(?:the\s+)?(?:\d+(?:\.\d+)?\s*(?:css\s+)?px|viewport|container|card|frame|screen|bounds?)|"
    r"inside\s+(?:the\s+)?(?:viewport|container|card|frame|box|screen|bounds?)|"
    r"without\s+(?:wrapping|truncating|clipping|overlapping|overflowing|scrolling))|"
    rf"(?:(?:word|line)[- ])?(?:wraps?|wrapped|wrapping)\s+(?:(?:\S+\s+){{0,4}}(?:on(?:to)?|to|into|across|over)\s+{_LINE_COUNT}\s+lines?|"
    r"(?:cleanly|properly|correctly|gracefully|naturally|nicely|without\s+\w+))|"
    rf"(?:breaks?|splits?|spans?)\s+(?:(?:on(?:to)?|to|into|across|over)\s+)?{_LINE_COUNT}\s+lines?|"
    r"(?:does\s+not|doesn['’]t|do\s+not|don['’]t|never|without)\s+"
    r"(?:wrap|wrapping|truncate|truncating|clip|clipping|overlap|overlapping|overflow|overflowing)|"
    r"truncat(?:es?|ed|ing)\s+(?:with\s+(?:an?\s+)?ellipsis|cleanly|properly|correctly)|"
    r"with\s+(?:an?\s+)?ellipsis|"
    r"(?:stacks?|stacked|stacking)\s+(?:vertically|horizontally|cleanly|properly|"
    rf"in(?:to)?\s+{_COL_COUNT}\s+(?:columns?|rows?))|"
    rf"(?:collaps(?:es?|ed|ing)|reflows?|switches?|shifts?)\s+(?:in)?to\s+(?:{_COL_COUNT}[- ]columns?|"
    r"(?:a\s+)?(?:stacked|compact|vertical|accordion|hamburger|menu|icon|drawer|dropdown)\b)|"
    rf"(?:uses?|using)\s+{_COL_COUNT}[- ]columns?|"
    rf"(?:is|are|stays?|remains?)\s+on\s+{_LINE_COUNT}\s+lines?|"
    rf"(?:stays?|remains?)\s+(?:aligned|centered|pinned|sticky|readable|legible|wrapped|stacked|collapsed|"
    rf"single[- ]line|in(?:to)?\s+{_COL_COUNT}\s+columns?|"
    r"(?:within|inside)\s+(?:the\s+)?(?:viewport|container|card|frame|box|screen|bounds?))|"
    r"(?:left|right|center|top|bottom|horizontally|vertically)[- ]aligned|"
    r"(?:horizontally|vertically)\s+centered|"
    r"aligns?\s+(?:left|right|center|cleanly|properly|vertically|horizontally)|"
    rf"{_COL_COUNT}[- ]column\s+(?:layout|grid|view|mode)|"
    r"(?:wraps?|truncat(?:es?|ed)|clips?|clipped|overlaps?|overflows?|stacks?|collaps(?:es?|ed)|align(?:s|ed)?|center(?:s|ed)?)"
    r"(?:\s+(?:cleanly|properly|correctly|without\s+\w+))?\s+at\s+(?:a\s+)?(?:\d+(?:\.\d+)?\s*(?:css\s+)?px|\d{3,4}\s*(?:x|×|by)\s*\d{3,4})|"
    r"\d+(?:\.\d+)?\s*(?:css\s+)?px\s+(?:padding|margins?|gaps?|gutters?|font(?:\s+size)?|line[- ]height|border[- ]radius)|"
    r"(?:padding|margins?|gaps?|gutters?|font[- ]size|line[- ]height|border[- ]radius)\s+"
    r"(?:of\s+|is\s+|at\s+least\s+|<=?\s*|>=?\s*)?\d+(?:\.\d+)?\s*(?:css\s+)?px|"
    rf"{_UI_LAYOUT_SUBJECT}\s+(?:(?:that|which)\s+)?(?:(?:(?:does|do|will|must|should|can|may)\s+(?:not\s+)?|"
    r"(?:doesn['’]t|don['’]t|won['’]t|can['’]t|cannot)\s+)?"
    r"(?:(?:word|line)[- ])?(?:wraps?|truncates?|clips?|overlaps?|overflows?|stacks?|collapses?|expands?|shrinks?|reflows?|aligns?|centers?|pins?|fits?)"
    rf"|(?:is|are|stays?|remains?)\s+(?:not\s+)?(?:wrapped{_UI_WRAPPED_GUARD}|"
    r"truncated|clipped|stacked|collapsed|expanded|aligned|centered|pinned|readable|legible)))\b",
    re.IGNORECASE,
)
_UI_SHARED_METRIC_SURFACE = re.compile(rf"\b{_UI_LAYOUT_SUBJECT}\b", re.IGNORECASE)
_UI_SHARED_METRIC_LAYOUT_VERB = re.compile(
    rf"\b(?:(?:word|line)[- ])?(?:wraps?|wrapped{_UI_WRAPPED_GUARD}|truncat(?:es?|ed)|clips?|clipped|"
    r"overlaps?|overflows?|stacks?|stacked|collaps(?:es?|ed)|expands?|expanded|shrinks?|reflows?|"
    r"align(?:s|ed)?|center(?:s|ed)?|pins?|pinned|fits?)\b",
    re.IGNORECASE,
)
_UI_SHARED_METRIC_DISPLAY_SURFACE = re.compile(
    rf"\b(?:{_UI_LABEL_NOUN}|"
    r"titles?|headings?|subheadings?|captions?|copy|nav(?:igation)?|menus?|toolbars?|sidebars?|navbars?|"
    r"footers?|layouts?|grids?|containers?|(?:input|form|text|search|key)\s+fields?|inputs?|controls?|"
    r"avatars?|thumbnails?|carousels?|scrubber|spinners?|skeletons?)\b",
    re.IGNORECASE,
)
_UI_SHARED_METRIC_DISPLAY_VERB = re.compile(
    r"\b(?:show(?:s|n)?|display(?:s|ed)?|renders?|rendered|appears?|disappears?|hides?|hidden)\b",
    re.IGNORECASE,
)
_BACKEND_ASSERTION = re.compile(
    r"\b(?:rendered\s+html\s+contains|html\s+string|"
    r"(?:return(?:s|ing)?|respond(?:s|ing)?\s+with)\s+(?:(?:an?|the)\s+)?(?:http\b|(?:status(?:\s+code)?\s+)?[1-5]\d{2}\b)|"
    rf"(?:http|status(?:\s+code)?)\s+[1-5]\d{{2}}\b(?!\s+{_UI_LABEL_NOUN}\b)|"
    r"(?:(?:api|endpoint|backend|server|worker)\s+(?:returns|returning|rejects|rejecting|accepts|accepting|responds|responding)"
    r"|(?:apis|endpoints|backends|servers|workers)\s+(?:return|returning|reject|rejecting|accept|accepting|respond|responding)"
    r"|(?:api|endpoint|backend|server|worker)s?\s+(?:must|should|will|can|may|cannot|does\s+not|do\s+not)\s+(?:return|reject|accept|respond))\b|"
    rf"json\s+(?:response|payload|output|object|array|field)\b(?!\s+{_UI_LABEL_NOUN}\b)|"
    r"return(?:s|ing)?\s+json\b|"
    rf"(?:exit\s+code|stdout|stderr|sqlite|database)\b(?!\s+{_UI_LABEL_NOUN}\b)|"
    r"parse_intake|split_issue|cli\s+invocation|raises?\s+\w*error)\b",
    re.IGNORECASE,
)
_CLAUSE_SPLIT = re.compile(
    r"(\.(?=\s|$)|[!?;]+|,(?!\d)|\b(?:and|but|then|while|whereas|after|before|when|once|if)\b)",
    re.IGNORECASE,
)
_MEDIA_UI_SUFFIX_GUARD = (
    r"(?![\s-]+(?:previews?|cards?|thumbnails?|frames?|boxes?|containers?|tiles?|views?|modals?|dialogs?)\b)"
)
_METRIC_NUMBER = r"(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?"
_METRIC_PX_OR_DIMS = (
    rf"(?:{_METRIC_NUMBER}\s*(?:css\s+)?px"
    r"|\d{3,4}\s*(?:x|×|by)\s*\d{3,4}(?:\s*(?:css\s+)?px)?)"
)
_BACKEND_METRIC_CLAUSE = re.compile(
    r"(?:\b(?:(?:backend|server|worker|api|endpoint|parser|validator|processor|encoder|decoder|resizer)\s+"
    r"(?:returns|returning|responds|responding|rejects|rejecting|accepts|accepting|"
    r"parses|parsing|validates|validating|decodes|decoding|encodes|encoding|resizes|resizing|"
    r"crops|cropping|scales|scaling|limits|limiting|caps|capping|enforces|enforcing|"
    r"checks|checking|allows|allowing|denies|denying|strips|stripping|converts|converting|writes|writing)"
    r"|(?:backends|servers|workers|apis|endpoints|parsers|validators|processors|encoders|decoders|resizers)\s+"
    r"(?:return|returning|respond|responding|reject|rejecting|accept|accepting|"
    r"parse|parsing|validate|validating|decode|decoding|encode|encoding|resize|resizing|"
    r"crop|cropping|scale|scaling|limit|limiting|cap|capping|enforce|enforcing|"
    r"check|checking|allow|allowing|deny|denying|strip|stripping|convert|converting|write|writing)"
    r"|(?:backend|server|worker|api|endpoint|parser|validator|processor|encoder|decoder|resizer)s?\s+"
    r"(?:must|should|will|can|may|cannot|does\s+not|do\s+not)\s+"
    r"(?:return|respond|reject|accept|parse|validate|decode|encode|resize|crop|scale|limit|cap|enforce|check|allow|deny|strip|convert|write)"
    r"|(?:pars(?:es|ing)|validat(?:es|ing)|decod(?:es|ing)|encod(?:es|ing)|resiz(?:es|ing))\s+"
    rf"(?:(?:a|an|the|any|uploaded|incoming)\s+)?(?:{_METRIC_PX_OR_DIMS}\s+)?"
    r"(?:(?:images?|photos?|pictures?|avatars?|uploads?|files?|assets?|media|payloads?|requests?|"
    rf"pngs?|jpegs?|jpgs?|webps?|gifs?|svgs?|bitmaps?|videos?){_MEDIA_UI_SUFFIX_GUARD}|dimensions?|resolution))\b"
    r"|\b(?:(?:images?|photos?|pictures?|avatars?|uploads?|files?|assets?|media|payloads?|requests?|"
    r"pngs?|jpegs?|jpgs?|webps?|gifs?|svgs?|bitmaps?|videos?)"
    r"\s+(?:(?:is|are)\s+)?(?:wider|taller|larger|bigger|greater|smaller|shorter|narrower|"
    r"exceed(?:s|ing)?|over|above|under|below|up\s+to|max(?:imum)?|dimensions?|resolution)\b"
    r"|\d{3,4}\s*(?:x|×|by)\s*\d{3,4}\s+"
    rf"(?:pngs?|jpegs?|jpgs?|webps?|gifs?|svgs?|bitmaps?|images?|photos?|avatars?|uploads?|files?|videos?)\b{_MEDIA_UI_SUFFIX_GUARD}"
    r"|(?:width|height|size|dimensions?|resolution)\s*(?:(?:is|are)\s+)?"
    r"(?:(?:wider|taller|larger|bigger|greater|smaller|shorter|narrower|"
    r"exceed(?:s|ing)?|over|above|under|below|up\s+to|max(?:imum)?)\b|>=?|<=?)))",
    re.IGNORECASE,
)
_THRESHOLD_COMPARATOR = (
    r"(?:above|over|beyond|exceed(?:s|ing)?|under|below|up\s+to|"
    r"at\s+or\s+(?:above|over|below|under)|at\s+(?:least|most)|"
    r"(?:wider|taller|larger|bigger|greater|more|higher|smaller|narrower|shorter|less)\s+than|"
    r"(?:at\s+)?(?:>=?|<=?|≥|≤))"
)
_TRAILING_DIM = r"(?:\s+(?:wide|tall|high|width|height|square|in\s+(?:width|height|size|either\s+dimension)))?"
_COMPOUND_THRESHOLD = (
    r"(?:\s+or\s+(?:above|over|more|greater|wider|taller|larger|higher|below|under|less|smaller|narrower|shorter|"
    rf"(?:{_THRESHOLD_COMPARATOR}\s*)?{_METRIC_NUMBER}\s*(?:(?:css\s+)?px|kb|mb|gb|bytes?){_TRAILING_DIM}))?"
)
_LEADING_THRESHOLD_QUALIFIER = re.compile(
    rf"^(?:"
    rf"(?:(?:for|with)\s+)?{_THRESHOLD_COMPARATOR}\s*{_METRIC_PX_OR_DIMS}{_TRAILING_DIM}{_COMPOUND_THRESHOLD}"
    rf"|(?:at\s+)?{_METRIC_PX_OR_DIMS}{_TRAILING_DIM}\s*(?:\+|or\s+(?:above|over|more|greater|wider|taller|larger|higher|below|under|less|smaller|narrower|shorter))"
    rf"|(?:for|with|on)\s+(?:(?:a|an|the|any)\s+)?(?:uploaded\s+|incoming\s+)?{_METRIC_PX_OR_DIMS}\s+"
    r"(?:images?|photos?|pictures?|avatars?|uploads?|files?|assets?|media|payloads?|requests?|"
    rf"pngs?|jpegs?|jpgs?|webps?|gifs?|svgs?|bitmaps?|videos?){_MEDIA_UI_SUFFIX_GUARD}"
    rf"|(?:for|with|on)\s+(?:(?:a|an|the|any)\s+)?aspect\s+ratios?\s+"
    r"(?:above|over|beyond|exceeding|under|below|outside|(?:greater|more|less|wider|taller)\s+than)\s+\S+"
    r")$",
    re.IGNORECASE,
)

_EXPLICIT_FIXTURE_GAP = re.compile(
    r"\b(?:"
    r"missing\s+(?:a\s+|the\s+)?(?:test\s+)?(?:fixtures?|fixture\s+packs?|seeds?|seeded\s+data|test\s+data)"
    r"|no\s+(?:existing\s+)?(?:fixtures?|fixture\s+packs?|seeded\s+(?:fixtures?|data)|seed\s+data)"
    r"|(?:fixtures?|fixture\s+packs?|seeds?)\s+(?:is|are)\s+"
    r"(?:missing|unavailable|not\s+yet\s+(?:created|seeded|available|present))"
    r"|(?:fixtures?|fixture\s+packs?|seeds?)\s+(?:does|do)\s+not\s+exist"
    r")\b",
    re.IGNORECASE,
)
_NEEDS_FIXTURE_GAP = re.compile(
    r"\b(?:needs?|requires?)\s+(?:a\s+)?(?:new\s+)?(?:fixtures?|fixture\s+packs?|seeded\s+data|seed\s+data)\b",
    re.IGNORECASE,
)
_QA_BACKREF = re.compile(
    r"\b(?:"
    r"same\s+as\s+above"
    r"|as\s+above"
    r"|(?:at|in|with|using|from|on)\s+the\s+same\s+(?:viewport|fixture|lane|session|setup|seed|pack)"
    r"|from\s+(?:above|ac-\d+|the\s+previous\s+(?:step|criterion|scenario))"
    r"|previous\s+(?:step|criterion|scenario)(?:'s)?\s+(?:fixture|state|session|viewport|setup)"
    r")\b",
    re.IGNORECASE,
)
_PACK_REF = re.compile(r"\bpack\s+([A-Za-z0-9][\w-]*)", re.IGNORECASE)
_PACK_STOPWORDS = frozenset({
    "a", "an", "the", "of", "in", "into", "on", "to", "for", "from", "with",
    "is", "are", "was", "were", "that", "this", "it", "and", "or", "not", "no",
    "loaded", "data", "files", "file", "dir", "path",
})
_UNNAMED_FIXTURE_REF = re.compile(
    r"\b(?:with|using|against|in|on)\s+(?:a|the)\s+(?:seeded\s+|custom\s+|test\s+)?"
    r"(?:fixture(?:\s+pack)?|seed\s+data)\b",
    re.IGNORECASE,
)
_CONCRETE_FIXTURE_SPEC = re.compile(
    r"(?:\b[A-Z][A-Z0-9_]*(?:_PACK|_FIXTURE)\b"
    r"|(?:tests/fixtures/|deploy/|[A-Za-z0-9_.-]+/[A-Za-z0-9_./-]+\.(?:json|sql|db|ya?ml|csv|toml|py|mjs|js|html))"
    r"|/(?:session-drawer|inbox-order|inbox-repos|inbox-repos-empty|inbox-acts)/"
    r"|#drawer-[a-z0-9-]+)",
    re.IGNORECASE,
)
_SEED_FIXTURE_SPEC = re.compile(
    r"(?:\b[A-Z][A-Z0-9_]*(?:_PACK|_FIXTURE|_SEED)\b"
    r"|(?:^|(?<=[\s(\[`\"'=]))(?:[A-Za-z0-9_.-]+/)*(?:fixtures?|seeds?)/[A-Za-z0-9_./-]+"
    r"|(?:^|(?<=[\s(\[`\"'=]))(?:[A-Za-z0-9_.-]+/)+[A-Za-z0-9_.-]*(?:fixture|seed)[A-Za-z0-9_.-]*\.(?:json|sql|db|ya?ml|csv|toml|py|mjs|js))",
    re.IGNORECASE,
)
_TEST_FILE_SEGMENT = re.compile(r"(?:^|/)(?:test_[^/]+|[^/]+_test\.[^/]+)$", re.IGNORECASE)
_SEED_CLAUSE_SPLIT = re.compile(
    r"(?:(?<!\be\.g)(?<!\bi\.e)[.!?]+(?=\s|$)"
    r"|;"
    r"|[()]"
    r"|\s+[—–-]\s+"
    r"|,\s*(?=(?:not|no|without|never|but|however|whereas|while|though|although|instead\s+of|rather\s+than)\b)"
    r"|\s+(?:but|however|whereas|while)\s+)",
    re.IGNORECASE,
)
_SEED_PREFIX_NEGATION = re.compile(
    r"\b(?:"
    r"no|not|never|none|zero|without|neither|nor|lacks?|lacking|missing|absent|unseeded"
    r"|exclud(?:e|es|ed|ing)|omits?|omitted|omitting|except(?:ing)?|skips?|skipped|skipping|ignor(?:e|es|ed|ing)"
    r"|cannot|can't|won't|wouldn't|shouldn't|doesn't|don't|didn't|isn't|aren't|wasn't|weren't|hasn't|haven't"
    r"|instead\s+of|rather\s+than|unable\s+to|fails?\s+to|failed\s+to|todo"
    r")\b"
    r"|(?<![a-z0-9#])0\b"
    r"|\bnon-$",
    re.IGNORECASE,
)
_SEED_NEEDS_PREFIX = re.compile(r"\b(?:needs?|requires?)\b", re.IGNORECASE)
_SEED_PREDICATE_SUBORDINATOR = re.compile(r"\b(?:that|which|where|whose|so)\b", re.IGNORECASE)
_SEED_SUFFIX_NEGATION = re.compile(
    r"\b(?:"
    r"(?:is|are|was|were|has\s+been|have\s+been)\s+(?:(?:still|currently)\s+)?(?:not(?:\s+yet)?|never|missing|absent|unseeded|excluded|omitted|pending|tbd|todo)"
    r"|(?:has|have)\s+(?:(?:still|currently)\s+)?(?:not(?:\s+yet)?|never)\s+been"
    r"|(?:isn't|aren't|wasn't|weren't|hasn't|haven't)"
    r"|(?:does|do|did)\s+not\s+(?:exist|seed|load|include|provide|contain|have)"
    r"|(?:doesn't|don't|didn't)\s+(?:exist|seed|load|include|provide|contain|have)"
    r")\b"
    r"|:\s*(?:no|none|not|missing|absent|unseeded|n/a|tbd|todo)\b",
    re.IGNORECASE,
)
_SEED_SUFFIX_UNAVAILABLE = re.compile(
    r"\b(?:is|are|was|were|has\s+been|have\s+been)\s+unavailable\b",
    re.IGNORECASE,
)
_SEED_COORD_NON_SEED = re.compile(
    r"\b(?:and|then)\s+(?:open|check|verify|show|render|enable|disable|set|run|click|visit|navigate|sign|assert|confirm|expect|test|return|refuse|block|display)\b",
    re.IGNORECASE,
)
_ENV_SEED_VERB = (
    r"(?:pre-?seed(?:s|ed|ing)?|seed(?:s|ed|ing)?|pre-?load(?:s|ed|ing)?|load(?:s|ed|ing)?|"
    r"provision(?:s|ed|ing)?|populat(?:e|es|ed|ing)|provid(?:e|es|ed|ing)|suppl(?:y|ies|ied|ying)|"
    r"creat(?:e|es|ed|ing)|insert(?:s|ed|ing)?|generat(?:e|es|ed|ing)|stag(?:e|es|ed|ing)|"
    r"inject(?:s|ed|ing)?|prepar(?:e|es|ed|ing)|includ(?:e|es|ed|ing)|contain(?:s|ed|ing)?|"
    r"set(?:s|ting)?\s+up|boot(?:s|ed|ing)?\s+with)"
)
_ENV_SEED_PARTICIPLE = (
    r"(?:pre-?seeded|seeded|pre-?loaded|loaded|provisioned|populated|provided|supplied|"
    r"created|inserted|generated|staged|injected|prepared|included)"
)
_CONCRETE_SEED_INTRO = re.compile(
    rf"(?:\b(?:{_ENV_SEED_VERB}|run(?:s|ning)?|ran|appl(?:y|ies|ied|ying)|us(?:e|es|ed|ing)|with|against|from|via)\b(?:\s+[\w#/@:.'-]+){{0,3}}\s+"
    r"|(?:\bfixture|\bseed|\bpack)\s*:\s*"
    r"|=\s*)$",
    re.IGNORECASE,
)
_CONCRETE_SEED_PASSIVE = re.compile(
    rf"^\s*(?:=\s*(?!0\b|false\b|off\b|no\b|none\b)\S+"
    rf"|(?:(?!is\b|are\b|was\b|were\b|has\b|have\b)[\w#/@:.'-]+\s+){{0,3}}"
    rf"(?:is|are|was|were|has\s+been|have\s+been)\s+(?:{_ENV_SEED_PARTICIPLE}|applied|used|run)\b)",
    re.IGNORECASE,
)
_CRITERION_SEED_VERB = r"(?:pre-?seed(?:s|ed|ing)?|seed(?:s|ed|ing)?)"
_UNAVAILABLE_WORDS = r"pruned|expired|purged|deleted|unavailable"
_STATE_ENTITY = (
    r"runs?|sessions?|items?|records?|entr(?:y|ies)|files?|artifacts?|archives?|"
    r"media|frames?|lanes?|tickets?|jobs?|tokens?|links?|users?|accounts?|states?"
)
_UNAVAILABLE_ENTITY = re.compile(
    rf"\b(?P<state>{_UNAVAILABLE_WORDS})\s+(?P<entity>{_STATE_ENTITY})\b"
    rf"|\b(?P<subject>{_STATE_ENTITY})\s+(?:is|are|was|were|has\s+been|have\s+been)\s+(?P<pred>{_UNAVAILABLE_WORDS})\b",
    re.IGNORECASE,
)
_UNAVAILABLE_STATE = re.compile(rf"\b(?P<state>{_UNAVAILABLE_WORDS})\b", re.IGNORECASE)
_STATE_NEGATION = re.compile(r"(?:\bnot\s+|\bnon-)$", re.IGNORECASE)
_RECOVERY_STATES = {
    "pruned": r"prun(?:e|es|ed|ing)",
    "expired": r"expir(?:e|es|ed|ing|y)",
    "purged": r"purg(?:e|es|ed|ing)",
    "recovering": r"recover(?:s|y|ed|ing)?",
    "reconnecting": r"reconnect(?:s|ed|ing)?",
    "offline": r"offline",
    "temporary": r"temporar(?:y|ily)|transient|outages?",
}
_RECOVERY_STATE = re.compile(
    "|".join(rf"\b(?P<{state}>{stem})\b" for state, stem in _RECOVERY_STATES.items()),
    re.IGNORECASE,
)
_STATE_OUTCOME_OBJECT = (
    r"(?:(?!the\b|a\b|an\b|any\b|its\b|their\b)[\w-]+\s+){0,2}?"
    r"(?:links?|buttons?|controls?|actions?|tabs?|badges?|banners?|notices?|messages?|"
    r"thumbnails?|previews?|downloads?|failures?|outages?|errors?)\b"
)
_STATE_OUTCOME = re.compile(
    r"\b(?:omit(?:s|ted)?|drops?|hides?|leaves?\s+out|suppress(?:es)?|no\s+longer\s+(?:shows?|offers?)|"
    r"shows?|displays?|renders?|surfaces?|distinguish(?:es)?|has|have|contains?|includes?)\s+"
    rf"(?:(?:the|a|an|any|its|their)\s+)?(?P<object>{_STATE_OUTCOME_OBJECT})"
    rf"|\b(?P<subject>{_STATE_OUTCOME_OBJECT})\s+(?:is|are)\s+"
    r"(?:omitted|hidden|dropped|suppressed|absent|missing|not\s+(?:shown|displayed|rendered|present|visible))\b",
    re.IGNORECASE,
)
_UI_ACTION = re.compile(
    r"\b(?P<verb>click|tap|press|select|choose|toggle|submit|hover)(?:s|es|ed|ped|ing|ping)?\s+"
    r"(?:on\s+|over\s+)?(?:(?:the|a|an)\s+)?(?P<target>`[^`]+`|\"[^\"]+\"|'[^']+'|"
    r"[\w-]+(?:\s+(?!(?:and|or|then|to|in|on|at|for|with|while|during|when|until|before|after|from|"
    r"so|the|a|an|verify|confirm|check|expect|see)\b)[\w-]+)*)",
    re.IGNORECASE,
)
_ACTION_TARGET_NOUN = re.compile(r"(?:\s+(?:buttons?|links?|controls?|icons?|tabs?|options?))+$", re.IGNORECASE)
_OUTCOME_CLAUSE_BREAK = re.compile(r"[.!?](?=\s|$)|[;,]")
_OMISSION_VERB = re.compile(r"(?:omit|drop|hide|leave|suppress|no\s+longer)", re.IGNORECASE)
_OUTCOME_NEGATION = re.compile(r"(?:\bnot|\bnever|n't)\s+$", re.IGNORECASE)
_STATIC_SURFACE = re.compile(
    r"\b(?:html|markup|templates?|json|apis?|endpoints?|responses?|payloads?|"
    r"storage|sqlite|database|ledger|logs?)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class CriterionPreview:
    id: str | None
    owner: CriterionOwner
    text: str
    journeys: tuple[str, ...] | None = ()
    assignment: CriterionAssignment = "review-default"
    qa_gate_status: QaGateStatus = "not-applicable"
    qa_gate_reason: str | None = None

    def to_dict(self) -> dict[str, object]:
        return {
            "id": self.id,
            "owner": self.owner,
            "assignment": self.assignment,
            "text": self.text,
            "journeys": None if self.journeys is None else list(self.journeys),
            "qa_gate_status": self.qa_gate_status,
            "qa_gate_reason": self.qa_gate_reason,
        }


@dataclass(frozen=True)
class TicketFinding:
    severity: FindingSeverity
    code: str
    field: str
    message: str
    value: str | None = None

    def to_dict(self) -> dict[str, object]:
        data: dict[str, object] = {
            "severity": self.severity,
            "code": self.code,
            "field": self.field,
            "message": self.message,
        }
        if self.value is not None:
            data["value"] = self.value
        return data


@dataclass(frozen=True)
class TicketPreview:
    repo: str
    title: str | None
    risk: str | None
    risk_source: str | None
    plan_first: bool | None
    plan_mode: PlanMode
    start_state: StartState
    ticket_type: str | None
    effective_type: str
    main_fix: bool
    target_branch: str | None
    depends_on: str | None
    paths: tuple[str, ...]
    dependencies: tuple[Ref, ...]
    conflicts: tuple[Ref, ...]
    journeys: tuple[Journey, ...]
    design_refs: tuple[str, ...]
    criteria: tuple[CriterionPreview, ...]
    assumed_environment: tuple[str, ...]
    out_of_scope: tuple[str, ...]
    defects: tuple[TicketFinding, ...]
    warnings: tuple[TicketFinding, ...]
    clipped: bool
    intake_accepted: bool
    body_length: int
    body_limit: int = BODY_LIMIT
    title_length: int | None = None
    title_limit: int = TITLE_LIMIT
    qa_gate: QaGateMode | None = None

    @property
    def ok(self) -> bool:
        return not self.defects

    @property
    def findings(self) -> tuple[TicketFinding, ...]:
        return (*self.defects, *self.warnings)

    @property
    def builder_criteria(self) -> tuple[CriterionPreview, ...]:
        return tuple(item for item in self.criteria if item.owner != "operator")

    @property
    def operator_criteria(self) -> tuple[CriterionPreview, ...]:
        return tuple(item for item in self.criteria if item.owner == "operator")

    @property
    def qa_criteria(self) -> tuple[CriterionPreview, ...]:
        return tuple(item for item in self.criteria if item.owner == "qa")

    @property
    def review_criteria(self) -> tuple[CriterionPreview, ...]:
        return tuple(item for item in self.criteria if item.owner == "review")

    @property
    def covered_criteria(self) -> tuple[CriterionPreview, ...]:
        return tuple(item for item in self.criteria if item.qa_gate_status == "covered")

    @property
    def uncovered_criteria(self) -> tuple[CriterionPreview, ...]:
        return tuple(item for item in self.criteria if item.qa_gate_status == "uncovered")

    @property
    def unreachable_criteria(self) -> tuple[CriterionPreview, ...]:
        return tuple(item for item in self.criteria if item.qa_gate_status == "unreachable")

    def to_dict(self) -> dict[str, object]:
        return {
            "ok": self.ok,
            "intake_accepted": self.intake_accepted,
            "repo": self.repo,
            "title": self.title,
            "risk": self.risk,
            "risk_source": self.risk_source,
            "plan_first": self.plan_first,
            "plan_mode": self.plan_mode,
            "start_state": self.start_state,
            "ticket_type": self.ticket_type,
            "effective_type": self.effective_type,
            "main_fix": self.main_fix,
            "target_branch": self.target_branch,
            "depends_on": self.depends_on,
            "paths": list(self.paths),
            "dependencies": [ref.label(self.repo) for ref in self.dependencies],
            "conflicts": [ref.label(self.repo) for ref in self.conflicts],
            "journeys": [{"id": j.id, "new": j.new} for j in self.journeys],
            "design_refs": list(self.design_refs),
            "criteria": [item.to_dict() for item in self.criteria],
            "qa_gate": self.qa_gate,
            "proof_assignments": {
                "qa_gate": self.qa_gate,
                "qa": [item.id for item in self.qa_criteria if item.id is not None],
                "review": [item.id for item in self.review_criteria if item.id is not None],
                "operator": [item.text for item in self.operator_criteria],
                "covered": [item.id for item in self.covered_criteria if item.id is not None],
                "uncovered": [item.id for item in self.uncovered_criteria if item.id is not None],
                "unreachable": [item.id for item in self.unreachable_criteria if item.id is not None],
            },
            "assumed_environment": list(self.assumed_environment),
            "out_of_scope": list(self.out_of_scope),
            "defects": [item.to_dict() for item in self.defects],
            "warnings": [item.to_dict() for item in self.warnings],
            "clipped": self.clipped,
            "body_length": self.body_length,
            "body_limit": self.body_limit,
            "title_length": self.title_length,
            "title_limit": self.title_limit,
        }


@dataclass(frozen=True)
class BriefPassTestChange:
    scenario_id: str
    criterion: str
    lane: Literal["regression", "new"]
    journeys: tuple[str, ...]
    frozen_pass_test: str
    proposed_pass_test: str
    kind: Literal["pass-test-stale"] = "pass-test-stale"

    def to_dict(self) -> dict[str, object]:
        return {
            "kind": self.kind,
            "scenario_id": self.scenario_id,
            "criterion": self.criterion,
            "lane": self.lane,
            "journeys": list(self.journeys),
            "frozen_pass_test": self.frozen_pass_test,
            "proposed_pass_test": self.proposed_pass_test,
        }


@dataclass(frozen=True)
class BriefTagChange:
    criterion: str
    kind: BriefTagKind
    frozen_journeys: tuple[str, ...]
    proposed_journeys: tuple[str, ...]

    def to_dict(self) -> dict[str, object]:
        return {
            "criterion": self.criterion,
            "kind": self.kind,
            "frozen_journeys": list(self.frozen_journeys),
            "proposed_journeys": list(self.proposed_journeys),
        }


@dataclass(frozen=True)
class BriefComparison:
    has_qa_plan: bool
    edited_tag_criterion: str | None = None
    edited_tag_reason: str | None = None
    pass_test_changes: tuple[BriefPassTestChange, ...] = ()
    status: Literal["match", "drift", "edited-tag", "no-qa-plan", "missing", "malformed", "ambiguous"] = "match"
    tag_changes: tuple[BriefTagChange, ...] = ()
    problems: tuple[str, ...] = ()
    parent_labels: tuple[tuple[str, str], ...] = ()

    @property
    def has_drift(self) -> bool:
        return bool(self.pass_test_changes)

    def to_dict(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "status": self.status,
            "tag_changes": [change.to_dict() for change in self.tag_changes],
            "problems": list(self.problems),
            "has_qa_plan": self.has_qa_plan,
            "has_drift": self.has_drift,
            "edited_tag_criterion": self.edited_tag_criterion,
            "edited_tag_reason": self.edited_tag_reason,
            "pass_test_changes": [change.to_dict() for change in self.pass_test_changes],
        }
        if self.parent_labels:
            payload["parent_labels"] = dict(self.parent_labels)
        return payload


def _brief_tag_changes(frozen: QaPlan, proposed: QaPlan, draft_ids: set[str]) -> tuple[BriefTagChange, ...]:
    before = {check.ac: check.journeys for check in frozen.checks}
    after = {check.ac: check.journeys for check in proposed.checks}
    changes = []
    for ac in sorted(before.keys() | after.keys(), key=lambda ac: (len(ac), ac)):
        if before.get(ac) == after.get(ac):
            continue
        kind: BriefTagKind
        if ac not in draft_ids:
            kind = "qa-criterion-removed"
        elif ac not in after:
            kind = "qa-tag-removed"
        elif ac not in before:
            kind = "qa-tag-added"
        else:
            kind = "qa-tag-changed"
        changes.append(BriefTagChange(ac, kind, before.get(ac, ()), after.get(ac, ())))
    return tuple(changes)


def compare_brief_handoff(existing_brief: str, draft_body: str) -> BriefComparison:
    existing_plan = QaPlan.parse(existing_brief)
    listed = issue_criteria(draft_body)
    criteria = listed or numbered(draft_body)
    missing = []
    if not existing_brief.strip():
        missing.append("brief-empty")
    if not criteria:
        missing.append("draft-criteria-missing")
    if missing:
        return BriefComparison(existing_plan is not None, status="missing", problems=tuple(missing))

    titles = [title for title, _ in qa_journeys._sections(qa_journeys._unfenced(existing_brief))]
    problems = []
    if titles.count("QA journeys") > 1 or titles.count("QA criteria") > 1:
        problems.append("brief-qa-plan-duplicate")
    if existing_plan:
        counts = Counter(check.ac for check in existing_plan.checks)
        problems.extend(f"brief-check-duplicate:{ac}" for ac, count in counts.items() if count > 1)
    labels = _ac_labels(criteria)
    mismatches = [
        f"draft-ac-prefix-mismatch:{criterion.id}!={label}"
        for criterion, label in zip(criteria, labels)
        if label is not None and label != criterion.id
    ]
    parent_labels: tuple[tuple[str, str], ...] = ()
    if mismatches:
        split_problem, parent_labels = _split_parent_labels(existing_brief, existing_plan, draft_body, criteria, labels)
        if not parent_labels:
            problems.extend((*([split_problem] if split_problem else []), *mismatches))
    if problems:
        return BriefComparison(existing_plan is not None, status="ambiguous", problems=tuple(problems))

    if existing_plan is None:
        if "QA journeys" not in titles and "QA criteria" not in titles:
            return BriefComparison(False, status="no-qa-plan")
        return BriefComparison(False, status="malformed", problems=("brief-qa-plan-malformed",))
    journey_ids = {journey.id for journey in existing_plan.journeys}
    if ("QA criteria" in titles and not existing_plan.checks) or any(
        not journey_ids.issuperset(check.journeys) for check in existing_plan.checks
    ):
        return BriefComparison(False, status="malformed", problems=("brief-qa-plan-malformed",))

    proposed_plan = qa_plan(
        existing_plan.verify,
        existing_plan.base_sha,
        existing_plan.journeys,
        ((criterion.id, criterion.text) for criterion in criteria),
    )
    if any(not qa_journeys.ID.fullmatch(j) for check in proposed_plan.checks for j in check.journeys):
        return BriefComparison(True, status="malformed", problems=("draft-qa-tag-malformed",))
    tag_changes = _brief_tag_changes(existing_plan, proposed_plan, {criterion.id for criterion in criteria})
    rendered = qa_scenarios(
        Comment(id="existing-brief", author="orchestrator", body=existing_brief, created_at=0.0),
        listed,
        (),
    )
    if isinstance(rendered, EditedTag):
        return BriefComparison(
            has_qa_plan=True,
            status="edited-tag",
            tag_changes=tag_changes,
            edited_tag_criterion=rendered.criterion,
            edited_tag_reason=rendered.reason,
            parent_labels=parent_labels,
        )
    assert isinstance(rendered, LiveScenarios)
    if tag_changes:
        return BriefComparison(True, status="ambiguous", problems=("draft-criteria-unlisted",))

    proposed_live = from_plan(proposed_plan)
    proposed_by_criterion = {scenario.criterion: scenario for scenario in proposed_live.scenarios}
    checks_by_ac = {check.ac: check for check in existing_plan.checks}
    regression_ids = frozenset(rendered.regression)
    changes: list[BriefPassTestChange] = []
    for active in rendered.scenarios:
        proposed = proposed_by_criterion[active.criterion]
        if active.passes == proposed.passes:
            continue
        changes.append(
            BriefPassTestChange(
                scenario_id=active.id,
                criterion=active.criterion,
                lane="regression" if active.id in regression_ids else "new",
                journeys=checks_by_ac[active.criterion].journeys,
                frozen_pass_test=active.passes,
                proposed_pass_test=proposed.passes,
            )
        )
    return BriefComparison(
        True,
        status="drift" if changes else "match",
        pass_test_changes=tuple(changes),
        parent_labels=parent_labels,
    )


def _split_identity(body: str) -> tuple[int | None, tuple[tuple[str, str], ...]]:
    markers = tuple(
        (match[1], match[2]) for line in unfenced_lines(body) if (match := _SPLIT_MARKER_LINE.fullmatch(line.strip()))
    )
    return split_parent(body), markers


def _ac_labels(criteria: Sequence[Criterion]) -> list[str | None]:
    return [prefix[1].lower() if (prefix := _AC_PREFIX.match(c.text)) else None for c in criteria]


def _split_parent_labels(
    existing_brief: str,
    existing_plan: QaPlan | None,
    draft_body: str,
    criteria: Sequence[Criterion],
    labels: list[str | None],
) -> tuple[str | None, tuple[tuple[str, str], ...]]:
    """A split child keeps its parent's `ac-N:` labels while the brief numbers it by position."""
    identity = _split_identity(draft_body)
    if identity == (None, ()):
        return None, ()
    if identity[0] is None or len(identity[1]) != 1:
        return "split-identity-missing", ()
    ticket = quoted_ticket(existing_brief)
    if ticket == existing_brief:
        return "split-mapping-unverifiable", ()
    if _split_identity(ticket) != identity:
        return "split-identity-conflict", ()
    if None in labels:
        return "split-labels-missing", ()
    if len(set(labels)) != len(labels):
        return "split-labels-duplicate", ()
    numbers = [int(str(label)[3:]) for label in labels]
    if numbers != sorted(numbers):
        return "split-labels-reordered", ()
    frozen = numbered(ticket)
    if _ac_labels(frozen) != labels:
        return "split-labels-changed", ()
    if existing_plan is not None:
        emitted = qa_plan(
            existing_plan.verify, existing_plan.base_sha, existing_plan.journeys, ((c.id, c.text) for c in frozen)
        )
        if QaPlan.parse("\n".join(emitted.render())) != existing_plan:
            return "split-mapping-unverifiable", ()
    return None, tuple((criterion.id, str(label)) for criterion, label in zip(criteria, labels))


@dataclass(frozen=True)
class _VisibleLine:
    text: str
    section: str
    in_blockquote: bool


def _strip_html_comments(text: str, *, in_comment: bool, skip_code_spans: bool = False) -> tuple[str, bool]:
    out: list[str] = []
    pos = 0
    length = len(text)
    if in_comment:
        end = text.find("-->")
        if end == -1:
            return "", True
        pos = end + 3
        in_comment = False
    while pos < length:
        if skip_code_spans and text[pos] == "`":
            run = 1
            while pos + run < length and text[pos + run] == "`":
                run += 1
            fence = "`" * run
            close = text.find(fence, pos + run)
            if close != -1:
                out.append(text[pos : close + run])
                pos = close + run
                continue
        if text.startswith("<!--", pos):
            end = text.find("-->", pos + 4)
            if end == -1:
                return "".join(out), True
            pos = end + 3
            continue
        out.append(text[pos])
        pos += 1
    return "".join(out), in_comment


def _heading_plain_text(inline: Token) -> str:
    parts: list[str] = []
    for child in inline.children or ():
        if child.type in ("text", "code_inline"):
            parts.append(child.content)
        elif child.type in ("softbreak", "hardbreak"):
            parts.append(" ")
    return "".join(parts).strip()


def _visible_lines(body: str) -> tuple[list[_VisibleLine], Mapping[str, object] | None]:
    text = re.sub(r"\r\n?", "\n", body or "")
    env: dict[str, object] = {}
    tokens = _MARKDOWN.parse(text, env)
    raw_refs = env.get("references")
    references = raw_refs if isinstance(raw_refs, Mapping) else None
    visible: list[_VisibleLine] = []
    section = "body"
    in_comment = False
    blockquote_depth = 0
    heading_level: int | None = None

    for token in tokens:
        if token.type == "blockquote_open":
            blockquote_depth += 1
        elif token.type == "blockquote_close":
            blockquote_depth = max(0, blockquote_depth - 1)
        elif token.type == "heading_open":
            heading_level = token.level
        elif token.type == "heading_close":
            heading_level = None
        elif token.type in ("fence", "code_block"):
            continue
        elif token.type == "html_block":
            stripped, in_comment = _strip_html_comments(
                token.content, in_comment=in_comment, skip_code_spans=True
            )
            for line in stripped.split("\n"):
                if line.strip():
                    visible.append(_VisibleLine(line, section, blockquote_depth > 0))
        elif token.type == "inline":
            if heading_level is not None:
                title = _heading_plain_text(token)
                if heading_level == 0 and blockquote_depth == 0 and title:
                    section = title
                continue
            stripped, in_comment = _strip_html_comments(
                token.content, in_comment=in_comment, skip_code_spans=True
            )
            for line in stripped.split("\n"):
                if line.strip():
                    visible.append(_VisibleLine(line, section, blockquote_depth > 0))
    return visible, references


def _normalize_header_name(raw: str) -> str:
    collapsed = " ".join(raw.lower().split())
    if collapsed.startswith("plan first"):
        return "Plan first"
    return _HEADER_NAMES[collapsed]


def _split_gate_entries(text: str) -> list[str]:
    entries: list[str] = []
    pos = 0
    for match in _GATE_ENTRY_PART.finditer(text):
        if match.group("delim") is None:
            continue
        chunk = _EDGE_CONJUNCTION.sub("", text[pos : match.start()].strip()).strip()
        if chunk and chunk.lower() not in ("and", "or", "&"):
            entries.append(chunk)
        pos = match.end()
    tail = _EDGE_CONJUNCTION.sub("", text[pos:].strip()).strip()
    if tail and tail.lower() not in ("and", "or", "&"):
        entries.append(tail)
    return entries


def _bare_number_tokens(text: str) -> list[str]:
    cleaned = text.strip().lstrip(_ENTRY_LEAD).rstrip(_ENTRY_TRAIL).strip()
    if not cleaned:
        return []
    if _BARE_NUMBER_RANGE.fullmatch(cleaned):
        return [cleaned]
    parts = [part.lstrip(_ENTRY_LEAD).rstrip(_ENTRY_TRAIL) for part in cleaned.split()]
    if parts and all(_BARE_NUMBER_TOKEN.fullmatch(part) for part in parts):
        return parts
    return []


def _looks_like_bare_gate_value(value: str) -> bool:
    if "#" in value or "github.com/" in value.lower():
        return True
    stripped_parens = _PARENS.sub(" ", value)
    entries = _split_gate_entries(stripped_parens)
    if any(_PREFIXED_NUMBER_REF.match(entry) for entry in entries):
        return True
    for raw in re.split(r"[\s,;()\[\]]+", value):
        token = raw.lstrip(_ENTRY_LEAD).rstrip(_ENTRY_TRAIL)
        if token and _SCHEMELESS_REF_URL.match(token):
            return True
    return bool(entries) and all(_bare_number_tokens(entry) for entry in entries)


def _match_header(line: str) -> tuple[str, bool, str] | None:
    match = _HEADER_LINE.match(line)
    if match is None:
        return None
    name = _normalize_header_name(match.group("kind"))
    has_colon = match.group("colon") is not None
    value = (match.group("colon_val") if has_colon else match.group("bare_val")).strip()
    open_mark = match.group("open")
    if open_mark and not (match.group("close") or match.group("after")) and value.endswith(open_mark):
        value = value[: -len(open_mark)].strip()
    wrapped = _WRAPPED_EMPHASIS.match(value)
    if wrapped is not None:
        value = wrapped.group("inner").strip()
    if not has_colon:
        if name not in ("Depends on", "Blocked by", "Conflicts with"):
            return None
        if not _looks_like_bare_gate_value(value):
            return None
    return name, has_colon, value


def _is_angle_placeholder(inner: str) -> bool:
    candidate = inner.strip()
    if not candidate or candidate[0].isdigit():
        return False
    lower = candidate.lower()
    if lower.startswith(("http://", "https://", "mailto:", "ftp://")) or "@" in candidate:
        return False
    if "=" in candidate or lower.rstrip("/") in _HTML_TAGS:
        return False
    if "|" in candidate:
        return True
    if lower in _ANGLE_PLACEHOLDER_WORDS:
        return True
    if re.fullmatch(r"[a-z0-9]+(?:[-_/][a-z0-9]+)+", lower):
        parts = re.split(r"[-_/]", lower)
        return any(part in _ANGLE_PLACEHOLDER_WORDS or part in ("your", "or") for part in parts)
    return False


def _non_link_text(
    text: str,
    *,
    is_header: bool,
    references: Mapping[str, object] | None = None,
) -> str:
    env: dict[str, object] = {}
    if references:
        env["references"] = references
    tokens = _MARKDOWN.parseInline(text, env)
    parts: list[str] = []

    def walk(children: Sequence[Token]) -> None:
        idx = 0
        total = len(children)
        while idx < total:
            token = children[idx]
            if token.type == "link_open":
                href = str(token.attrs.get("href", "")).strip()
                depth = 1
                inner: list[Token] = []
                idx += 1
                while idx < total and depth > 0:
                    cur = children[idx]
                    if cur.type == "link_open":
                        depth += 1
                    elif cur.type == "link_close":
                        depth -= 1
                        if depth == 0:
                            idx += 1
                            break
                    if depth > 0:
                        inner.append(cur)
                    idx += 1
                if href:
                    parts.append(" ")
                else:
                    parts.append("[")
                    walk(inner)
                    parts.append("]")
                continue
            if token.type == "image":
                src = str(token.attrs.get("src", "")).strip()
                parts.append(" " if src else f"[{token.content}]")
            elif token.type == "text":
                parts.append(token.content)
            elif token.type == "code_inline":
                parts.append(token.content if is_header else " ")
            elif token.type in ("softbreak", "hardbreak"):
                parts.append(" ")
            elif token.children:
                walk(token.children)
            idx += 1

    for token in tokens:
        walk(token.children or ())
    return "".join(parts)


def _placeholder_tokens(
    text: str,
    *,
    is_header: bool,
    references: Mapping[str, object] | None = None,
) -> list[str]:
    target = text if is_header else _INLINE_CODE.sub(" ", text)
    bracket_target = _non_link_text(text, is_header=is_header, references=references)
    found: list[str] = []
    for pattern, source in (
        (_REPLACE_WITH, target),
        (_MUSTACHE, target),
        (_BRACKET_PLACEHOLDER, bracket_target),
        (_WORD_PLACEHOLDER, target),
    ):
        for match in pattern.finditer(source):
            token = match.group(0).strip()
            if token not in found:
                found.append(token)
    for match in _ANGLE_CANDIDATE.finditer(target):
        if _is_angle_placeholder(match.group(1)):
            token = match.group(0)
            if token not in found:
                found.append(token)
    return found


def _mask_placeholders(text: str, tokens: Sequence[str]) -> str:
    masked = text
    for token in tokens:
        masked = re.sub(rf"(?:[\w.-]+/[\w.-]+)?#{re.escape(token)}", " ", masked)
        masked = masked.replace(token, " ")
    return masked


def _check_gate_references(
    field: str,
    has_colon: bool,
    value: str,
    *,
    repo: str,
    is_linear: bool,
    placeholders: Sequence[str],
) -> list[TicketFinding]:
    findings: list[TicketFinding] = []
    if field == "Touches":
        if not has_colon:
            return findings
        cleaned = _PARENS.sub(" ", _mask_placeholders(value, placeholders))
        for raw in re.split(r"[,\s]+", cleaned):
            token = raw.lstrip(_PATH_LEAD).rstrip(_PATH_TRAIL)
            token = _LINE_SUFFIX.sub("", token)
            if not token or token.lower() in _PATH_WORDS:
                continue
            if (
                _URI_SCHEME.match(token)
                or token[0] in "/\\"
                or ".." in re.split(r"[/\\]", token)
            ):
                findings.append(
                    TicketFinding(
                        "error",
                        "bad-reference",
                        "Touches",
                        f"`Touches:` entry `{token}` is not a repo-relative path",
                        value=token,
                    )
                )
        return findings

    if field not in ("Depends on", "Blocked by", "Conflicts with"):
        return findings

    if not value:
        if has_colon and field != "Depends on":
            findings.append(
                TicketFinding("error", "bad-reference", field, f"`{field}:` has no reference or `none`")
            )
        return findings

    if _STANDALONE_NONE.fullmatch(value):
        return findings

    masked = _mask_placeholders(value, placeholders).strip()
    if placeholders and not re.sub(r"[\s,#*_:.-]+", "", masked):
        return findings

    seen: set[str] = set()

    def _add(token: str, reason: str) -> None:
        if token not in seen:
            seen.add(token)
            findings.append(TicketFinding("error", "bad-reference", field, reason, value=token))

    def _record_url(raw_url: str) -> None:
        url = raw_url.rstrip(_URL_TRAIL)
        gh_match = _GH_ISSUE_URL.fullmatch(url)
        if gh_match is not None:
            if len(gh_match.group("num")) > 18:
                _add(url, f"`{field}:` reference `{url}` exceeds the 18-digit GitHub issue/PR limit")
            return
        if _GH_ISSUE_URL_PREFIX.match(url):
            _add(url, f"`{field}:` URL `{url}` does not end in a GitHub issue or PR number")
            return
        if is_linear and _LINEAR_ISSUE_URL.fullmatch(url):
            return
        if has_colon:
            _add(url, f"`{field}:` URL `{url}` is not a supported issue or PR reference")

    def _record_number_entry(token: str, target: str) -> None:
        if target.isdigit():
            if len(target) > 18:
                _add(token, f"`{field}:` reference `{token}` exceeds the 18-digit GitHub issue/PR limit")
            else:
                _add(
                    token,
                    f"`{field}:` entry `{token}` is missing `#` (use `#{target}` or `owner/repo#{target}`)",
                )
        else:
            _add(
                token,
                f"`{field}:` entry `{token}` is not a valid `#N` or `owner/repo#N` reference "
                "(list each issue or PR separately as `#N`)",
            )

    def _replace_md_link(match: re.Match[str]) -> str:
        _record_url(match.group("url"))
        label = match.group("label")
        return f" {label} " if "#" in label else " "

    def _replace_url(match: re.Match[str]) -> str:
        _record_url(match.group(0))
        return " "

    def _replace_prefixed_number(match: re.Match[str]) -> str:
        target = match.group("target").rstrip(_ENTRY_TRAIL)
        _record_number_entry(match.group("prefix") + target, target)
        return " "

    saw_none_entry = False
    for entry in _split_gate_entries(masked):
        rest = _MD_LINK.sub(_replace_md_link, entry)
        rest = _URL_CANDIDATE.sub(_replace_url, rest)

        for raw in re.split(r"[\s,;()\[\]]+", rest):
            token = raw.lstrip("`'\"<*~").rstrip("`'\">*~.!?:")
            if not token:
                continue
            if "#" in token:
                if _OVERSIZED_HASH_REF.fullmatch(token):
                    _add(token, f"`{field}:` reference `{token}` exceeds the 18-digit GitHub issue/PR limit")
                elif not _VALID_HASH_REF.fullmatch(token):
                    _add(token, f"`{field}:` reference `{token}` is not a valid `#N` or `owner/repo#N` reference")
            elif _SCHEMELESS_REF_URL.match(token):
                _add(
                    token,
                    f"`{field}:` entry `{token}` is not a valid `#N`, `owner/repo#N`, or `https://` issue/PR URL",
                )

        remainder = _HASH_ENTRY.sub(" ", _PARENS.sub(" ", rest))
        if is_linear:
            remainder = _LINEAR_KEY.sub(" ", remainder)
        remainder = _PREFIXED_NUMBER_REF.sub(_replace_prefixed_number, remainder)

        cleaned = remainder.strip().lstrip(_ENTRY_LEAD).rstrip(_ENTRY_TRAIL).strip()
        if cleaned.lower() == "none":
            saw_none_entry = True
            continue
        for token in _bare_number_tokens(remainder):
            if token[0] in "-–—/.":
                whole = _PARENS.sub(" ", entry).strip().lstrip(_ENTRY_LEAD).rstrip(_ENTRY_TRAIL).strip()
                _record_number_entry(whole or token, token)
            else:
                _record_number_entry(token, token)

    has_valid_ref = bool(github_refs(masked, repo)) or (is_linear and bool(_LINEAR_KEY.search(masked)))
    if has_valid_ref and saw_none_entry and not findings:
        _add("none", f"`{field}:` mixes `none` with issue/PR references")
    if has_colon and not has_valid_ref and not findings:
        _add(
            value,
            f"`{field}:` value `{value}` contains no valid issue/PR reference (use `#N`, `owner/repo#N`, a GitHub issue/PR URL, or `none`)",
        )
    return findings


def _ops_assignments(body: str) -> tuple[CriterionAssignment, ...]:
    assignments: list[CriterionAssignment] = []
    for item in _section_items(_unfenced(body))["criteria"]:
        tagged = _OPS_TAG.match(item)
        if tagged:
            assignments.append("ops-tag")
        elif qa_tag(item) is None and _OPS_ACTION.search(item):
            assignments.append("ops-inferred")
    return tuple(assignments)


def _strip_parentheticals(text: str) -> str:
    out: list[str] = []
    depth = 0
    for ch in text:
        if ch == "(":
            depth += 1
            out.append(" ")
        elif ch == ")" and depth > 0:
            depth -= 1
            out.append(" ")
        elif depth == 0:
            out.append(ch)
    return "".join(out)


def _parse_proof_mappings(visible: Sequence[_VisibleLine]) -> tuple[frozenset[str], frozenset[str]]:
    review_mapped: set[str] = set()
    qa_mapped: set[str] = set()
    for item in visible:
        if item.in_blockquote or not _PROOF_SECTION_HEADING.match(item.section.strip()):
            continue
        text = item.text.strip()
        not_live = _NOT_LIVE_LINE.match(text)
        if not_live is not None:
            for ac_id in _NOT_LIVE_AC.findall(_strip_parentheticals(not_live.group("rest"))):
                review_mapped.add(ac_id.lower())
            continue
        match = _PROOF_LINE_AC.match(text)
        if match is None:
            continue
        ac_id = match.group("id").lower()
        rest = match.group("rest")
        if _PROOF_OWNER_QA.search(rest):
            qa_mapped.add(ac_id)
            review_mapped.discard(ac_id)
        elif _PROOF_OWNER_REVIEW.search(rest):
            review_mapped.add(ac_id)
    return frozenset(review_mapped), frozenset(qa_mapped)


def _ui_metric(text: str) -> re.Match[str] | None:
    return (
        _UI_PX.search(text)
        or _UI_VIEWPORT_DIMS.search(text)
        or _UI_AMBIGUOUS_METRIC.search(text)
    )


def _split_metric_clauses(text: str) -> list[str]:
    parts = _CLAUSE_SPLIT.split(text)
    segments: list[tuple[str, str]] = [
        (parts[idx], parts[idx + 1] if idx + 1 < len(parts) else "")
        for idx in range(0, len(parts), 2)
    ]
    clauses: list[str] = []
    prev_was_comma = False
    idx = 0
    while idx < len(segments):
        clause, sep = segments[idx]
        if not clause.strip():
            prev_was_comma = False
            idx += 1
            continue
        stripped = clause.strip(" \t\r\n()[]")
        if (
            sep == ","
            and idx + 1 < len(segments)
            and segments[idx + 1][0].strip()
            and _LEADING_THRESHOLD_QUALIFIER.fullmatch(stripped)
        ):
            next_clause, next_sep = segments[idx + 1]
            segments[idx + 1] = (f"{clause},{next_clause}", next_sep)
            idx += 1
            continue
        if (
            clauses
            and prev_was_comma
            and _LEADING_THRESHOLD_QUALIFIER.fullmatch(stripped)
            and _BACKEND_ASSERTION.search(clauses[-1])
        ):
            clauses[-1] = f"{clauses[-1]},{clause}"
            prev_was_comma = sep == ","
            idx += 1
            continue
        clauses.append(clause)
        prev_was_comma = sep == ","
        idx += 1
    return clauses


def _is_ui_clause_with_shared_metric(clause: str) -> bool:
    surface = _UI_SHARED_METRIC_SURFACE.search(clause)
    if surface is not None and any(
        match.start() > surface.start()
        for match in _UI_SHARED_METRIC_LAYOUT_VERB.finditer(clause)
    ):
        return True
    return bool(
        _UI_SHARED_METRIC_DISPLAY_SURFACE.search(clause)
        and _UI_SHARED_METRIC_DISPLAY_VERB.search(clause)
    )


def _api_owns_page(clause: str, page: re.Match[str], lead: str) -> bool:
    if owner := page.group("owner"):
        return bool(_API_CONTEXT.fullmatch(owner))
    paged_lead = bool(_API_CONTEXT.search(lead) and _PAGINATION.search(lead))
    if paged_lead and (page.group("pronoun") or _API_FRAME.match(lead)):
        return True
    return bool(_API_CONTEXT.search(clause, 0, page.start()))


def _mask_api_pages(sentence: re.Match[str]) -> str:
    clauses = sentence.group(0).split(",")
    for idx, clause in enumerate(clauses):
        lead = clauses[idx - 1] if idx else ""
        clauses[idx] = _API_PAGE.sub(
            lambda page: (
                clause[page.start():page.start("ordinal")] + f"{page.group('ordinal')} batch"
                if _api_owns_page(clause, page, lead)
                else page.group(0)
            ),
            clause,
        )
    return ",".join(clauses)


def _ui_evidence(text: str) -> str | None:
    plain = _SENTENCE.sub(_mask_api_pages, _INLINE_CODE.sub(" ", text))
    for pattern in (_UI_VIEWPORT_LAYOUT, _UI_INTERACTION, _UI_VISUAL_STATE, _UI_COLOUR):
        if match := pattern.search(plain):
            return match.group(0)
    shown = _DATA_ASSERTION.sub(" ", plain)
    widget = _UI_WIDGET.search(shown)
    verb = _UI_DISPLAY_VERB.search(shown)
    if widget and verb:
        return shown[min(widget.start(), verb.start()):max(widget.end(), verb.end())]
    if _UI_VIEW_RESULT.search(shown):
        return shown.strip()
    metric = _ui_metric(plain)
    if metric is None:
        return None
    if _UI_VISIBLE.search(plain) and (size := _UI_PX.search(plain) or _UI_VIEWPORT_DIMS.search(plain)):
        return size.group(0)
    if layout := _UI_LAYOUT_WITH_METRIC.search(plain):
        return layout.group(0)
    if not _BACKEND_ASSERTION.search(plain):
        return metric.group(0)
    for clause in _split_metric_clauses(plain):
        if _BACKEND_ASSERTION.search(clause):
            continue
        if _BACKEND_METRIC_CLAUSE.search(clause) and not _UI_WIDGET.search(clause):
            continue
        if _ui_metric(clause) or _is_ui_clause_with_shared_metric(clause):
            return clause.strip()
    return None


def _format_journey_names(ids: Sequence[str]) -> str:
    return ", ".join(f"`{item}`" for item in ids)


def _qa_tag_correction(
    journeys: Sequence[Journey], missing: Sequence[str], unreachable: Mapping[str, CriterionPreview]
) -> str:
    advice = ["Keep this check as supporting proof."]
    unpaired = []
    for req in missing:
        if check := unreachable.get(req):
            advice.append(f"For `{req}`, `{check.id}` is {check.qa_gate_reason}.")
        else:
            unpaired.append(req)
    if missing and not unpaired:
        return " ".join(advice)

    if len(journeys) == 1:
        tag = f"tag it `qa({journeys[0].id}):`"
    elif journeys:
        tag = f"tag it `qa(<journey>):` with one of {_format_journey_names([j.id for j in journeys])}"
    else:
        tag = "add a `Features:` journey and tag it `qa(<journey>):`"
    advice.append(f"For a separate live check, {tag}.")
    if unpaired:
        advice.append("Reuse " + ", ".join(f"`(req: {req})`" for req in unpaired) + ".")
    else:
        advice.append("Give both checks the same `(req: <id>)`.")
    return " ".join(advice)


def _qa_gate_mode(factory: FactoryConfig | None) -> QaGateMode | None:
    if factory is None:
        return None
    if factory.qa is None:
        return "off"
    return "block" if factory.qa.gate == "block" else "report"


def _visible_reqs(criterion: str, reqs: tuple[str, ...]) -> tuple[str, ...]:
    visible: set[str] = set()
    start = 0
    previous_visible = False
    for tag in _REQ_TAG_GROUP.finditer(criterion):
        segment = criterion[start:tag.start()]
        previous_visible = bool(_ui_evidence(segment)) or (
            previous_visible
            and _COORDINATED_OBJECT.fullmatch(_RELATIVE_CLAUSE.sub("", _INLINE_CODE.sub(" x ", segment))) is not None
        )
        if previous_visible:
            visible.update(req for ids, _ in _extract_req_tags(tag.group(0))[0] for req in ids)
        start = tag.end()
    if _ui_evidence(criterion[start:]):
        return reqs
    return tuple(req for req in reqs if req in visible) or reqs


def _format_state_phrase(state: str, entity: str) -> str:
    if entity.endswith("s") or entity == "media":
        return f"{state} {entity}"
    article = "an" if state[0] in "aeiou" else "a"
    return f"{article} {state} {entity}"


def _unavailable_state(text: str) -> tuple[str, str] | None:
    plain = _INLINE_CODE.sub(" ", text)
    for match in _UNAVAILABLE_ENTITY.finditer(plain):
        state = (match.group("state") or match.group("pred")).lower()
        entity = (match.group("entity") or match.group("subject")).lower()
        state_pos = match.start("state") if match.group("state") else match.start("pred")
        if _STATE_NEGATION.search(plain[:state_pos]):
            continue
        return state, _format_state_phrase(state, entity)
    for match in _UNAVAILABLE_STATE.finditer(plain):
        if _STATE_NEGATION.search(plain[:match.start()]):
            continue
        state = match.group("state").lower()
        return state, _format_state_phrase(state, "state")
    return None


def _observed(outcome: re.Match[str], text: str) -> tuple[bool, str]:
    """Whether the outcome shows (True) or omits (False) its result, and that result."""
    words = (outcome.group("object") or outcome.group("subject")).lower().split()
    shown = bool(outcome.group("object")) and not _OMISSION_VERB.match(outcome.group(0)) and words[0] != "no"
    if _OUTCOME_NEGATION.search(text[:outcome.start()]):
        shown = not shown
    words = [word for word in words if word != "no"][-2:]
    return shown, " ".join([*words[:-1], words[-1].removesuffix("s")])


def _states_in(text: str) -> Iterator[tuple[int, str]]:
    for match in _RECOVERY_STATE.finditer(text):
        if not _STATE_NEGATION.search(text[:match.start()]):
            yield match.start(), str(match.lastgroup)


def _actions_in(text: str) -> frozenset[tuple[str, str]]:
    return frozenset(
        (match.group("verb").lower(), _action_target(match.group("target"))) for match in _UI_ACTION.finditer(text)
    )


def _action_target(target: str) -> str:
    words = " ".join(target.strip("`\"'").lower().split())
    return _ACTION_TARGET_NOUN.sub("", words) or words


def _nearest_state(states: Sequence[tuple[int, str]], start: int, end: int, lo: int, hi: int) -> str | None:
    before = [state for pos, state in states if lo <= pos < start]
    return before[-1] if before else next((state for pos, state in states if end <= pos < hi), None)


def _bound_outcomes(text: str) -> Iterator[tuple[str | None, frozenset[tuple[str, str]], bool, str]]:
    """Each outcome with the state in its own clause, else the state it follows (else the first after it),
    and the actions since the previous outcome."""
    states = list(_states_in(text))
    breaks = [match.end() for match in _OUTCOME_CLAUSE_BREAK.finditer(text)]
    previous_end = 0
    for match in _STATE_OUTCOME.finditer(text):
        lo = max((pos for pos in breaks if pos <= match.start()), default=0)
        hi = min((pos for pos in breaks if pos >= match.end()), default=len(text))
        state = _nearest_state(states, match.start(), match.end(), lo, hi) or _nearest_state(
            states, match.start(), match.end(), 0, len(text)
        )
        yield (state, _actions_in(text[previous_end:match.start()]), *_observed(match, text))
        previous_end = match.end()


@dataclass(frozen=True)
class _StateOutcome:
    state: str
    phrase: str
    actions: frozenset[tuple[str, str]]
    shown: bool
    result: str

    def reached_by(self, pass_text: str) -> bool:
        return (self.state, self.actions, self.shown, self.result) in _bound_outcomes(pass_text)


def _state_outcome(text: str) -> _StateOutcome | None:
    if _STATIC_SURFACE.search(text) or _BACKEND_ASSERTION.search(text):
        return None
    outcome = _STATE_OUTCOME.search(text)
    if outcome is None:
        return None
    state, actions, shown, result = next(_bound_outcomes(text))
    if state is None:
        return None
    return _StateOutcome(state, " ".join(outcome.group(0).split()), actions, shown, result)


def _clause_negated_at(clause: str, state: str, pos: int, end: int) -> bool:
    before = clause[:pos]
    if _SEED_PREFIX_NEGATION.search(before) or _SEED_NEEDS_PREFIX.search(before):
        return True
    after = clause[end:]
    sub = _SEED_PREDICATE_SUBORDINATOR.search(after)
    if sub is not None:
        after = after[:sub.start()]
    if _SEED_SUFFIX_NEGATION.search(after) or _SEED_NEEDS_PREFIX.search(after):
        return True
    return state != "unavailable" and bool(_SEED_SUFFIX_UNAVAILABLE.search(after))


def _concrete_ref_affirms_seed(clause: str, start: int, end: int, *, env: bool) -> bool:
    if env and clause.strip(" \t\r\n-*:.`'\"") == clause[start:end].strip():
        return True
    if _CONCRETE_SEED_INTRO.search(clause[:start].rstrip("\"'")):
        return True
    after = clause[end:].lstrip("\"'")
    sub = _SEED_PREDICATE_SUBORDINATOR.search(after)
    if sub is not None:
        after = after[:sub.start()]
    return bool(_CONCRETE_SEED_PASSIVE.search(after))


def _clause_seeds_state(clause: str, state: str, *, env: bool) -> bool:
    clean = clause.replace("`", "")
    token_re = re.compile(rf"(?<![a-z0-9]){re.escape(state)}(?![a-z0-9])", re.IGNORECASE)
    if not token_re.search(clean):
        return False

    for match in _SEED_FIXTURE_SPEC.finditer(clean):
        if _TEST_FILE_SEGMENT.search(match.group(0)):
            continue
        if (
            token_re.search(match.group(0))
            and _concrete_ref_affirms_seed(clean, match.start(), match.end(), env=env)
            and not _clause_negated_at(clean, state, match.start(), match.end())
        ):
            return True

    for match in _PACK_REF.finditer(clean):
        pack_id = match.group(1)
        if pack_id.lower() in _PACK_STOPWORDS:
            continue
        if (
            token_re.search(pack_id)
            and _concrete_ref_affirms_seed(clean, match.start(), match.end(), env=env)
            and not _clause_negated_at(clean, state, match.start(), match.end())
        ):
            return True

    verb_pat = _ENV_SEED_VERB if env else _CRITERION_SEED_VERB
    active_re = re.compile(
        rf"\b{verb_pat}\b(?P<mid>(?:\s+[\w#/@:.'-]+){{0,6}}\s+)(?P<state>{re.escape(state)})(?![a-z0-9_])",
        re.IGNORECASE,
    )
    for match in active_re.finditer(clean):
        if _SEED_COORD_NON_SEED.search(match.group("mid")):
            continue
        if not _clause_negated_at(clean, state, match.start("state"), match.end("state")):
            return True

    if env:
        passive_re = re.compile(
            rf"(?<![a-z0-9_])(?P<state>{re.escape(state)})(?![a-z0-9_])"
            rf"(?:\s+(?!is\b|are\b|was\b|were\b|has\b|have\b)[\w#/@:.'-]+){{0,5}}"
            rf"\s+(?:is|are|was|were|has\s+been|have\s+been)\s+{_ENV_SEED_PARTICIPLE}\b",
            re.IGNORECASE,
        )
        for match in passive_re.finditer(clean):
            if not _clause_negated_at(clean, state, match.start("state"), match.end("state")):
                return True

    return False


def _text_seeds_state(lines: Sequence[str], state: str, *, env: bool) -> bool:
    for line in lines:
        for clause in _SEED_CLAUSE_SPLIT.split(line):
            if clause.strip() and _clause_seeds_state(clause, state, env=env):
                return True
    return False


def _missing_state_seed(
    claim_text: str,
    assumed_environment: Sequence[str],
    *,
    allow_criterion_seed: bool = True,
) -> str | None:
    found = _unavailable_state(claim_text)
    if found is None:
        return None
    state, phrase = found
    if allow_criterion_seed and _text_seeds_state((claim_text,), state, env=False):
        return None
    if _text_seeds_state(assumed_environment, state, env=True):
        return None
    return phrase


def _state_seed_clause(journeys: Sequence[str], phrase: str) -> str:
    if len(journeys) == 1:
        target = f"`{journeys[0]}`"
    elif journeys:
        target = f"one of {_format_journey_names(journeys)}"
    else:
        target = "its QA journey"
    return (
        f"needs {target} to reach {phrase}; "
        "name the fixture that seeds it or file that seeding as a prerequisite before dispatch"
    )


def _review_coverage(
    items: Sequence[CriterionPreview],
    journeys: tuple[Journey, ...],
    qa_mapped_ids: frozenset[str],
    qa_gate: QaGateMode | None,
    assumed_environment: Sequence[str] = (),
) -> Iterator[CriterionPreview]:
    claims = []
    live: dict[str, list[tuple[CriterionPreview, str]]] = {}
    unreachable: dict[str, CriterionPreview] = {}
    for item in items:
        tags, text = _extract_req_tags(item.text)
        reqs = tuple(dict.fromkeys(req for ids, _ in tags for req in ids))
        claims.append((item, text, reqs))
        if item.owner == "qa" and item.qa_gate_status == "covered":
            pass_text = _QA_TAG.sub("", _AC_PREFIX.sub("", text))
            for req in reqs:
                live.setdefault(req, []).append((item, pass_text))
        elif item.owner == "qa":
            unreachable.update(dict.fromkeys(reqs, item))
    has_qa = any(item.owner == "qa" for item in items)

    for item, text, reqs in claims:
        if item.owner != "review":
            yield item
            continue
        text = _AC_PREFIX.sub("", text)
        inline = _REVIEW_TAG.match(text)
        claim_text = text[inline.end():] if inline else text
        evidence = _ui_evidence(claim_text)
        outcome = _state_outcome(claim_text) if has_qa else None
        if evidence is None and outcome is None and item.id not in qa_mapped_ids:
            yield item
            continue

        reqs = _visible_reqs(item.text, reqs)
        credited = {
            req: check
            for req in reqs
            if (check := next(
                (check for check, pass_text in live.get(req, ()) if outcome is None or outcome.reached_by(pass_text)),
                None,
            ))
        }
        missing = [req for req in reqs if req not in credited]
        if reqs and not missing:
            links = ", ".join(
                f"`{req}` via `{check.id}` ({_format_journey_names(check.journeys or ())})"
                for req, check in credited.items()
            )
            yield replace(item, qa_gate_reason=f"supporting review proof for {links}")
            continue

        if evidence and item.assignment == "review-mapped":
            evidence = claim_text
        if evidence:
            subject = f'UI-observable criterion ("{" ".join(evidence.split())}")'
        elif outcome:
            subject = f'UI-observable {outcome.state} state ("{outcome.phrase}")'
        else:
            subject = "criterion mapped to QA in proof notes"
        source = "by default"
        if inline:
            source = "by the `review:` prefix"
        elif item.assignment == "review-mapped":
            source = "by proof mapping"
        reason = f"{subject} is assigned to review {source} and lacks live proof under `### QA criteria`."
        if qa_gate == "off":
            reason += " `factory.md` has QA disabled."
        else:
            if qa_gate == "block":
                reason += " `qa.gate: block` treats this as `[blocking]` in review."
            elif qa_gate == "report":
                reason += " `qa.gate: report` notes this in review."
            reason += f" {_qa_tag_correction(journeys, missing, unreachable)}"
            if outcome and (shared := [req for req in missing if req in live]):
                reason += " " + " ".join(
                    f"{_format_journey_names([check.id for check, _ in live[req]])} share `{req}` but no pass test "
                    f"reaches the {outcome.state} state and observes the {outcome.result} "
                    f"{'shown' if outcome.shown else 'omitted'}."
                    for req in shared
                )
            if phrase := _missing_state_seed(
                claim_text, assumed_environment, allow_criterion_seed=False
            ):
                reason += f" Live proof {_state_seed_clause([j.id for j in journeys], phrase)}."
        yield replace(item, qa_gate_status="uncovered", qa_gate_reason=reason)


def _criteria_preview(
    builder_items: Sequence[str],
    ops_items: Sequence[str],
    journeys: tuple[Journey, ...],
    *,
    ops_assignments: Sequence[CriterionAssignment],
    review_mapped_ids: frozenset[str],
    qa_mapped_ids: frozenset[str],
    qa_gate: QaGateMode | None,
    verify_missing: bool,
    known_ids: frozenset[str] | None,
    pending_blockers: Collection[Ref],
    repo: str,
    assumed_environment: Sequence[str] = (),
) -> tuple[CriterionPreview, ...]:
    every = tuple(journey.id for journey in journeys) or None
    listed = {journey.id: journey for journey in journeys}
    blocker_labels = ", ".join(
        ref.label(repo) for ref in sorted(pending_blockers, key=Ref.sort_key)
    )
    out: list[CriterionPreview] = []
    for position, item in enumerate(builder_items, start=1):
        prefix = _AC_PREFIX.match(item)
        criterion_id = prefix.group(1).lower() if prefix else f"ac-{position}"
        criterion_body = item[prefix.end():] if prefix else item
        tag = qa_tag(criterion_body)
        if tag is not None:
            bound = tag.journeys or every
            status: QaGateStatus
            reason: str
            if not journeys:
                status = "unreachable"
                reason = "tagged for QA, but no `Features:` line names an executable journey"
            elif unbound := [j for j in tag.journeys if j not in listed]:
                status = "unreachable"
                reason = f"tagged for QA with unbound journey(s) {_format_journey_names(unbound)}, not listed in `Features:`"
            elif qa_gate == "off":
                status = "unreachable"
                reason = "tagged for QA, but `factory.md` has QA disabled (`qa` is off)"
            elif verify_missing:
                status = "unreachable"
                reason = "tagged for QA, but `factory.md` sets no `qa.verify` skill"
            else:
                target_ids = bound or ()
                missing = (
                    [j for j in target_ids if j in listed and not listed[j].new and j not in known_ids]
                    if known_ids is not None
                    else []
                )
                if missing:
                    status = "unreachable"
                    if pending_blockers:
                        reason = (
                            f"bound to journey(s) {_format_journey_names(missing)} not yet in the feature map "
                            f"(pending blocker {blocker_labels})"
                        )
                    else:
                        reason = f"bound to journey(s) {_format_journey_names(missing)} missing from the feature map"
                else:
                    status = "covered"
                    if known_ids is None and any(j in listed and not listed[j].new for j in target_ids):
                        reason = (
                            f"covered under `### QA criteria` via {_format_journey_names(target_ids)}; "
                            "feature map not supplied to confirm journey existence"
                        )
                    else:
                        reason = f"covered under `### QA criteria` via {_format_journey_names(target_ids)}"
            out.append(
                CriterionPreview(
                    id=criterion_id,
                    owner="qa",
                    text=item,
                    journeys=bound,
                    assignment="qa-tag",
                    qa_gate_status=status,
                    qa_gate_reason=reason,
                )
            )
            continue

        mapped = _REVIEW_TAG.match(criterion_body) is not None or criterion_id in review_mapped_ids
        out.append(
            CriterionPreview(
                id=criterion_id,
                owner="review",
                text=item,
                assignment="review-mapped" if mapped else "review-default",
                qa_gate_reason=(
                    "explicitly mapped to review proof (not under `### QA criteria`)"
                    if mapped else "deterministic non-UI criterion verified by review"
                ),
            )
        )

    out = list(_review_coverage(out, journeys, qa_mapped_ids, qa_gate, assumed_environment))
    for index, item in enumerate(ops_items):
        assignment = ops_assignments[index] if index < len(ops_assignments) else "ops-inferred"
        reason = (
            "explicit operator action (`ops:`); excluded from builder and QA proof"
            if assignment == "ops-tag"
            else "inferred operator action from wording without `ops:` tag; excluded from builder and QA proof"
        )
        out.append(
            CriterionPreview(
                id=None,
                owner="operator",
                text=item,
                journeys=(),
                assignment=assignment,
                qa_gate_status="not-applicable",
                qa_gate_reason=reason,
            )
        )
    return tuple(out)


def _pack_ids(text: str) -> list[str]:
    found: list[str] = []
    for match in _PACK_REF.finditer(text):
        pack_id = match.group(1)
        if pack_id.lower() in _PACK_STOPWORDS:
            continue
        if pack_id not in found:
            found.append(pack_id)
    return found


def _proof_advisory_warnings(
    *,
    body: str,
    visible: Sequence[_VisibleLine],
    criteria: Sequence[CriterionPreview],
    journeys: tuple[Journey, ...],
    design_refs: tuple[str, ...],
    assumed_environment: tuple[str, ...],
    touches: Collection[str],
    factory: FactoryConfig | None,
    qa_gate: QaGateMode | None,
    verify_missing: bool,
    known_ids: frozenset[str] | None,
    feature_map: FeatureMap | None,
    fixture_packs: Collection[str] | None,
) -> list[TicketFinding]:
    advisory: list[TicketFinding] = []
    builder = [item for item in criteria if item.owner != "operator"]
    qa_items = [item for item in criteria if item.owner == "qa"]
    all_review_mapped = bool(builder) and all(item.assignment == "review-mapped" for item in builder)
    has_ui_contract = any(item.qa_gate_status == "uncovered" for item in builder) or (
        not all_review_mapped and (bool(design_refs) or _has_design_heading(body))
    )

    if journeys and known_ids is None and not verify_missing:
        names = _format_journey_names([j.id for j in journeys])
        advisory.append(
            TicketFinding(
                "warning",
                "missing-feature-info",
                "Features",
                f"cannot verify `Features:` journey(s) {names}: no feature map or feature_ids were provided to preview",
            )
        )

    if journeys and qa_items:
        has_bare_qa = any(
            (tag := qa_tag(item.text)) is not None and not tag.journeys
            for item in qa_items
        )
        if not has_bare_qa:
            bound_ids = {j for item in qa_items for j in (item.journeys or ())}
            for journey in journeys:
                if journey.id not in bound_ids:
                    advisory.append(
                        TicketFinding(
                            "warning",
                            "unused-feature",
                            "Features",
                            f"`Features:` lists `{journey.id}`, but no `qa:` criterion binds it",
                            value=journey.id,
                        )
                    )

    if has_ui_contract:
        if qa_gate == "off":
            advisory.append(
                TicketFinding(
                    "warning",
                    "ui-no-executable-journey",
                    "Features",
                    "ticket defines a UI contract, but `factory.md` has QA disabled (`qa` is off) "
                    "so no executable QA journey can run",
                )
            )
        elif verify_missing and not journeys:
            advisory.append(
                TicketFinding(
                    "warning",
                    "ui-no-executable-journey",
                    "Features",
                    "ticket defines a UI contract, but `factory.md` sets no `qa.verify` skill "
                    "so no executable QA journey can run",
                )
            )
        elif not qa_items:
            if journeys:
                names = _format_journey_names([j.id for j in journeys])
                advisory.append(
                    TicketFinding(
                        "warning",
                        "ui-no-executable-journey",
                        "Acceptance criteria",
                        f"ticket lists `Features:` ({names}) for a UI contract, but has no `qa:` criteria "
                        "so no QA scenario will execute",
                    )
                )
            else:
                suggestions = (
                    match_pr_surface(touches, feature_map=feature_map).source_path_journeys
                    if feature_map is not None
                    else ()
                )
                hint = (
                    f"; matching feature-map journeys: {_format_journey_names(suggestions)}"
                    if suggestions
                    else ""
                )
                advisory.append(
                    TicketFinding(
                        "warning",
                        "ui-no-executable-journey",
                        "Features",
                        f"ticket defines a UI contract with no executable QA journey "
                        f"(missing `Features:` and `qa:` criteria{hint})",
                    )
                )
                if known_ids is None and not verify_missing:
                    advisory.append(
                        TicketFinding(
                            "warning",
                            "missing-feature-info",
                            "Features",
                            "UI contract has no `Features:` line and no feature map or feature_ids "
                            "were provided to identify available journeys",
                        )
                    )

    for item in builder:
        if item.owner == "review" and item.qa_gate_status == "uncovered" and qa_gate != "off":
            advisory.append(
                TicketFinding(
                    "warning",
                    "qa-gate-uncovered",
                    "Acceptance criteria",
                    f"`{item.id}`: {item.qa_gate_reason}",
                    value=item.id,
                )
            )

    for item in criteria:
        if item.owner == "operator" and item.assignment == "ops-inferred":
            advisory.append(
                TicketFinding(
                    "warning",
                    "inferred-operator-criterion",
                    "Acceptance criteria",
                    f"criterion {item.text!r} is auto-assigned to `operator` without an `ops:` prefix; "
                    "add `ops:` if operator work is intended or rephrase if it belongs to builder/review",
                )
            )

    has_fixture_loader = factory is not None and factory.qa is not None and bool(factory.qa.fixtures_load)
    known_packs = frozenset(fixture_packs) if fixture_packs is not None else None
    seen_fixture_fields: set[tuple[str, str | None]] = set()

    def _add_fixture_warning(field: str, message: str, value: str | None = None) -> None:
        key = (field, value)
        if key not in seen_fixture_fields:
            seen_fixture_fields.add(key)
            advisory.append(TicketFinding("warning", "missing-fixture-info", field, message, value=value))

    for line in visible:
        if line.in_blockquote:
            continue
        section_key = line.section.rstrip(":").strip().casefold()
        if section_key == "out of scope":
            continue
        plain = _INLINE_CODE.sub(" ", line.text)
        explicit_gap = _EXPLICIT_FIXTURE_GAP.search(plain)
        if explicit_gap is not None:
            _add_fixture_warning(
                line.section,
                f"`{line.section}` notes missing fixture information ({explicit_gap.group(0)!r})",
                value=explicit_gap.group(0),
            )
            continue
        needs_gap = _NEEDS_FIXTURE_GAP.search(plain)
        if (
            needs_gap is not None
            and section_key != "assumed environment"
            and not _CONCRETE_FIXTURE_SPEC.search(line.text)
            and not _pack_ids(plain)
        ):
            _add_fixture_warning(
                line.section,
                f"`{line.section}` requires fixture setup ({needs_gap.group(0)!r}) without naming a fixture",
                value=needs_gap.group(0),
            )

    for item in qa_items:
        plain = _INLINE_CODE.sub(" ", item.text)
        backref = _QA_BACKREF.search(plain)
        if backref is not None:
            _add_fixture_warning(
                "Acceptance criteria",
                f"QA criterion `{item.id}` relies on an earlier criterion's setup/fixture ({backref.group(0)!r}); "
                "state the fixture and viewport directly so the scenario is self-contained",
                value=item.id,
            )

        packs = _pack_ids(plain)
        for pack_id in packs:
            if known_packs is not None:
                if pack_id not in known_packs:
                    _add_fixture_warning(
                        "Acceptance criteria",
                        f"QA criterion `{item.id}` names fixture pack `{pack_id}`, "
                        "which is not in the available fixture packs",
                        value=pack_id,
                    )
            elif not assumed_environment and not has_fixture_loader:
                _add_fixture_warning(
                    "Assumed environment",
                    f"QA criterion `{item.id}` names fixture pack `{pack_id}`, but neither "
                    "`## Assumed environment` nor `qa.fixtures.load` explains how to load it",
                    value=pack_id,
                )

        if qa_gate != "off":
            _, claim_text = _extract_req_tags(item.text)
            qa_tagged = qa_tag(claim_text)
            body_text = qa_tagged.text if qa_tagged is not None else claim_text
            if phrase := _missing_state_seed(body_text, assumed_environment):
                _add_fixture_warning(
                    "Assumed environment",
                    f"QA criterion `{item.id}` {_state_seed_clause(item.journeys or (), phrase)}",
                    value=item.id,
                )

        if (
            not packs
            and _UNNAMED_FIXTURE_REF.search(plain)
            and not _CONCRETE_FIXTURE_SPEC.search(item.text)
            and not assumed_environment
            and not has_fixture_loader
        ):
            _add_fixture_warning(
                "Assumed environment",
                f"QA criterion `{item.id}` references a fixture without naming it or specifying "
                "`## Assumed environment` / `qa.fixtures.load`",
                value=item.id,
            )

    return advisory


def _known_feature_ids(
    feature_ids: Collection[str] | None,
    feature_map: FeatureMap | None,
) -> frozenset[str] | None:
    if feature_map is None and feature_ids is None:
        return None
    ids: set[str] = set()
    if feature_map is not None:
        ids.update(journey.id for journey in feature_map.journeys)
    if feature_ids is not None:
        ids.update(feature_ids)
    return frozenset(ids)


def _iter_cut_markers(visible: Sequence[_VisibleLine]) -> Iterator[tuple[str, str]]:
    for item in visible:
        match = _CUT_MARKER.search(item.text)
        if match is not None:
            yield item.section, match.group(0)


def preview_ticket(
    body: str,
    *,
    repo: str = "",
    title: str | None = None,
    labels: Collection[str] = (),
    head: str | None = None,
    factory: FactoryConfig | None = None,
    feature_ids: Collection[str] | None = None,
    feature_map: FeatureMap | None = None,
    fixture_packs: Collection[str] | None = None,
    linear_blocked_by: Sequence[tuple[str, str | None]] = (),
) -> TicketPreview:
    """Preview what the feeder will parse and decide for a ticket draft, with zero I/O."""
    template = parse_intake(body, labels, head=head)
    gates = parse_gate_lines(body, repo)

    blocked = set(gates.blocked_by)
    pending_blockers = set(gates.blocked_by)
    if linear_blocked_by:
        for key, state_type in linear_blocked_by:
            ref = Ref("linear", repo.lower(), key)
            blocked.add(ref)
            if linear_status(state_type).progress is not Progress.DONE:
                pending_blockers.add(ref)

    main_fix = is_main_fix(labels)
    plan_mode: PlanMode = (
        "none" if main_fix else plan_mode_for(body, template.plan_first, risk=template.risk or "low")
    )
    start_state: StartState = "building" if plan_mode == "none" else "planning"

    defects: list[TicketFinding] = [
        TicketFinding("error", defect.code, _DEFECT_FIELD.get(defect.code, "body"), defect.reason)
        for defect in template.defects
    ]

    map_defects: list[TicketFinding] = []
    map_warnings: list[TicketFinding] = []
    known_ids = _known_feature_ids(feature_ids, feature_map)
    verify_missing = factory is not None and (factory.qa is None or factory.qa.verify is None)
    if template.journeys:
        if verify_missing:
            map_defects.append(TicketFinding("error", NO_VERIFY[0], "Features", NO_VERIFY[1]))
        elif known_ids is not None:
            for code, reason in map_problems(template.journeys, known_ids):
                if code == "features-unknown" and pending_blockers:
                    blocker_labels = ", ".join(
                        ref.label(repo) for ref in sorted(pending_blockers, key=Ref.sort_key)
                    )
                    map_warnings.append(
                        TicketFinding(
                            "warning",
                            "features-unknown-pending",
                            "Features",
                            f"{reason}; conditional while waiting on {blocker_labels} "
                            "(refused at intake only if blockers finish without adding it)",
                        )
                    )
                else:
                    map_defects.append(TicketFinding("error", code, "Features", reason))
    defects.extend(map_defects)
    intake_accepted = not template.defects and not map_defects

    warnings: list[TicketFinding] = [
        *map_warnings,
        *(
            TicketFinding("warning", "unbounded-criterion", "Out of scope", message)
            for message in template.warnings
        ),
    ]
    if factory is not None and factory.qa is not None:
        for message in ui_surface_warnings(body, gates.touches, factory.qa.paths, template.qa_criteria):
            warnings.append(TicketFinding("warning", "ui-no-design-or-qa", "Design", message))

    normalized_title = " ".join(title.split()) if title is not None else None
    title_length = len(normalized_title) if normalized_title is not None else None
    body_length = len((body or "").strip())
    clipped = False

    if title_length is not None and title_length > TITLE_LIMIT:
        clipped = True
        defects.append(
            TicketFinding(
                "error",
                "title-clipped",
                "title",
                f"ticket title is {title_length} characters, exceeding the feeder's {TITLE_LIMIT}-character limit "
                f"({title_length - TITLE_LIMIT} characters will be clipped)",
            )
        )

    body_over_limit = body_length > BODY_LIMIT
    if body_over_limit:
        clipped = True
        defects.append(
            TicketFinding(
                "error",
                "body-clipped",
                "body",
                f"ticket body is {body_length} characters, exceeding the feeder's {BODY_LIMIT}-character brief limit "
                f"({body_length - BODY_LIMIT} characters will be clipped)",
            )
        )

    evidence = criteria_evidence(
        issue_key="draft",
        issue_url=None,
        brief=None,
        issue_body=body,
        pr_body=None,
        ready_starts_review=False,
    )
    criteria_over_limit = bool(template.criteria or template.ops_criteria) and evidence.cut is not None
    if criteria_over_limit:
        clipped = True
        defects.append(
            TicketFinding(
                "error",
                "criteria-clipped",
                "Acceptance criteria",
                f"Acceptance criteria section exceeds the {CRITERIA_TEXT_LIMIT}-character evidence limit: {evidence.cut}",
            )
        )

    visible, references = _visible_lines(body)
    seen_placeholders: set[tuple[str, str]] = set()
    is_linear = factory is not None and factory.tickets == "linear"

    def _record_placeholders(
        field_name: str,
        text: str,
        *,
        is_header: bool,
        link_refs: Mapping[str, object] | None = None,
    ) -> list[str]:
        tokens = _placeholder_tokens(text, is_header=is_header, references=link_refs)
        for token in tokens:
            if (field_name, token) not in seen_placeholders:
                seen_placeholders.add((field_name, token))
                defects.append(
                    TicketFinding(
                        "error",
                        "unresolved-placeholder",
                        field_name,
                        f"`{field_name}` contains unresolved placeholder `{token}`",
                        value=token,
                    )
                )
        return tokens

    if normalized_title is not None:
        _record_placeholders("title", normalized_title, is_header=True)

    for item in visible:
        header = None if item.in_blockquote else _match_header(item.text)
        if header is not None:
            field_name, has_colon, value = header
            placeholders = _record_placeholders(field_name, value, is_header=True, link_refs=references)
            defects.extend(
                _check_gate_references(
                    field_name,
                    has_colon,
                    value,
                    repo=repo,
                    is_linear=is_linear,
                    placeholders=placeholders,
                )
            )
        else:
            _record_placeholders(item.section, item.text, is_header=False, link_refs=references)

    if not body_over_limit:
        for section, marker in _iter_cut_markers(visible):
            clipped = True
            if section.rstrip(":").strip().casefold() == "acceptance criteria" and not criteria_over_limit:
                defects.append(
                    TicketFinding(
                        "error",
                        "criteria-clipped",
                        "Acceptance criteria",
                        f"Acceptance criteria contains truncation marker `{marker}`",
                        value=marker,
                    )
                )
            else:
                defects.append(
                    TicketFinding(
                        "error",
                        "body-clipped",
                        "body",
                        f"ticket body contains truncation marker `{marker}`",
                        value=marker,
                    )
                )
            break

    qa_gate = _qa_gate_mode(factory)
    review_mapped_ids, qa_mapped_ids = _parse_proof_mappings(visible)
    criteria = _criteria_preview(
        template.criteria,
        template.ops_criteria,
        template.journeys,
        ops_assignments=_ops_assignments(body),
        review_mapped_ids=review_mapped_ids,
        qa_mapped_ids=qa_mapped_ids,
        qa_gate=qa_gate,
        verify_missing=verify_missing,
        known_ids=known_ids,
        pending_blockers=pending_blockers,
        repo=repo,
        assumed_environment=template.assumed_environment,
    )
    warnings.extend(
        _proof_advisory_warnings(
            body=body,
            visible=visible,
            criteria=criteria,
            journeys=template.journeys,
            design_refs=template.design_refs,
            assumed_environment=template.assumed_environment,
            touches=gates.touches,
            factory=factory,
            qa_gate=qa_gate,
            verify_missing=verify_missing,
            known_ids=known_ids,
            feature_map=feature_map,
            fixture_packs=fixture_packs,
        )
    )

    return TicketPreview(
        repo=repo,
        title=title,
        risk=template.risk,
        risk_source=template.risk_source,
        plan_first=template.plan_first,
        plan_mode=plan_mode,
        start_state=start_state,
        ticket_type=template.ticket_type,
        effective_type=template.ticket_type or "feature",
        main_fix=main_fix,
        target_branch=template.target_branch,
        depends_on=template.depends_on,
        paths=tuple(sorted(gates.touches)),
        dependencies=tuple(sorted(blocked, key=Ref.sort_key)),
        conflicts=tuple(sorted(gates.conflicts_with, key=Ref.sort_key)),
        journeys=template.journeys,
        design_refs=template.design_refs,
        criteria=criteria,
        assumed_environment=template.assumed_environment,
        out_of_scope=template.out_of_scope,
        defects=tuple(defects),
        warnings=tuple(warnings),
        clipped=clipped,
        intake_accepted=intake_accepted,
        body_length=body_length,
        body_limit=BODY_LIMIT,
        title_length=title_length,
        title_limit=TITLE_LIMIT,
        qa_gate=qa_gate,
    )
