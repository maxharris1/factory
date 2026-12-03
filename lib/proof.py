"""The proof a builder's ready owes for each acceptance criterion (#1032).

The ticket's builder criteria (lib/feeder.py parse_intake) each need one
entry in the ready's `## Proof` section, keyed by the criterion's id: its
own `ac-<n>:` prefix, else `ac-<position>` among the builder criteria. A
`review` criterion's entry gives the command in a code span and its output
in a fenced block, references an earlier valid `review` entry whose own
command and output block are non-empty, or references a top-level shared
command and fenced-output block at the start of `## Proof` while naming the
assertion or test that covers the criterion. A `qa` criterion's entry gives
the verify skill's command and output and names each journey the criterion
binds (lib/journeys.py qa_tag), or says `unverified` and gives the failed
doctor command and its output instead. A bare `qa` tag binds the ticket's
Features journeys, read from whole lines of the brief's ticket quote, else
from the source issue's full body. When neither shows a Features line, its
journeys are None and only the `unverified` form proves it.

The dispatcher stores what a ticket requires in the job detail under
`proof`; `orch job done` refuses a ready that misses an entry.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal, NamedTuple, get_args

from markdown_it import MarkdownIt
from markdown_it.token import Token

from lib.journeys import qa_tag

Kind = Literal["review", "qa"]

_ID = re.compile(r"^ac-\d+$")
_AC_ID = re.compile(r"\bac-\d+\b", re.IGNORECASE)
_PREFIX = re.compile(r"^(ac-\d+)\s*:\s*", re.IGNORECASE)
_ENTRY_ID = re.compile(r"^\s*(ac-\d+)\b", re.IGNORECASE)
_STATUS_PREFIX = re.compile(
    r"^\s*ac-\d+\b(?:\s*[:\-—–])?(?:\s*(?:\((?:review|qa)\)|(?:review|qa)(?=\s*[:\-—–])))?\s*(?:[:\-—–]\s*)?",
    re.IGNORECASE,
)
_UNVERIFIED_END = r"(?=\s*(?:$|[.,;:!?—–/()\[\]\n\x00]|-(?!\w))|\s+(?:because|since|due\s+to)\b)"
_UNVERIFIED_TAG = re.compile(r"[\(\[]\s*unverified\s*[\)\]]", re.IGNORECASE)
_UNVERIFIED_STATUS = re.compile(r"\bstatus\s*[:=]\s*unverified" + _UNVERIFIED_END, re.IGNORECASE)
_UNVERIFIED_CLAUSE = re.compile(
    r"(?:^|[.;!/—–\n\x00]|\s-\s)\s*"
    r"(?:"
    r"status\s*(?:is|[:=])\s*"
    r"|(?:(?:this\s+)?(?:entry|criterion|proof)|ac-\d+|it|this)\s+is\s+(?:(?:still|currently)\s+)?(?:(?:marked|declared)\s+(?:as\s+)?)?"
    r"|(?:marked|declared|left|remains?|still|currently)\s+(?:as\s+)?"
    r")?"
    r"unverified" + _UNVERIFIED_END,
    re.IGNORECASE,
)
_CUT = re.compile(r"\n\[cut at \d+ characters\]\Z")
_FENCE_CLOSE = re.compile(r"^ *(`{3,}|~{3,})\s*$")
_LEADING_KIND = re.compile(r"^\s*(?:\((?:review|qa)\)|(?:review|qa))\s*:?\s*", re.IGNORECASE)
_WORD_PART = re.compile(r"[a-z0-9]+")
_CAMEL_SPLIT = re.compile(r"([a-z0-9])([A-Z])")
_CAMEL_CASE = re.compile(r"[a-z][A-Z]")
_IDENT_SEP = re.compile(r"[_.:/#-]")
_CUE_PREFIX = re.compile(
    r"\b(?:"
    r"test\s+(?:case|name)|tests?|assertions?|cases?|specs?|checks?|it|describe"
    r"|(?:asserts?|verif(?:y|ies)|confirms?|validates?|proves?|ensures?)(?:\s+that)?"
    r"|covers?|exercises?"
    r")\s*(?:[:=\-—–(]|\bis\b)?\s*$",
    re.IGNORECASE,
)
_BARE_TEST_OR_FILE = re.compile(
    r"(?<![A-Za-z0-9_])(?:"
    r"[A-Za-z0-9_./-]+::[A-Za-z0-9_.:-]+"
    r"|(?:[A-Za-z0-9_./-]+/)?[A-Za-z0-9_.-]+\.(?:py|ts|tsx|js|jsx|mjs|cjs|go|rs|rb|java|kt|cs|cpp|c|sh)"
    r"|test_[A-Za-z0-9_]+"
    r"|[A-Za-z0-9_]+_test"
    r"|Test[A-Z][A-Za-z0-9_]*"
    r"|test[A-Z][A-Za-z0-9_]*"
    r")(?![A-Za-z0-9_])"
)
_PROSE_CLAUSE = re.compile(r"\.(?=\s|$|[)\]\"'“”])|[;!?\n—–]+")
_COLON_SPLIT = re.compile(r"(?<!:):\s+")
_EMPTY_BRACKETS = re.compile(r"\(\s+\)|\[\s+\]")
_QUOTED_TITLE = re.compile(r'(?<!\w)"([^"\n]{2,})"|(?<!\w)\'([^\'\n]{2,})\'(?!\w)|“([^”\n]{2,})”')
_CLI_FLAG = r"--?[A-Za-z][A-Za-z0-9_-]*(?:=(?:[^\s\"']+|\"[^\"]*\"|'[^']*'))?"
_CLI_ARG = r"(?:\"[^\"]*\"|'[^']*'|[^\s\"']+)"
_FLAG_ONLY = re.compile(rf"^(?:{_CLI_FLAG})(?:\s+(?:{_CLI_FLAG}|{_CLI_ARG}))*$")
_SPACED_CMP_OP = re.compile(r"\s(?:===|!==|==|!=|<=|>=|=~|~=|(?<!-)<(?!=|-)|(?<![-=])>(?!=))\s")
_ASSERT_PREFIX = re.compile(r"^(?:assert\s+)?(?:not\s+|!\s*)?", re.IGNORECASE)
_NUMERIC_LITERAL = re.compile(r"^(?:0[xXbBoO][0-9a-fA-F_]+|\d[\d_]*(?:\.\d[\d_]*)?(?:[eE][+-]?\d+)?)$")
_QUOTED_LITERAL = re.compile(r'"(?:\\.|[^"\\])*"|\'(?:\\.|[^\'\\])*\'')
_CODE_IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_CALL_SEGMENT_IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*!?")
_INLINE_COMPARISON = re.compile(
    r"(?<![A-Za-z0-9_])(?P<lhs>[A-Za-z_][A-Za-z0-9_.\[\]()]*(?:\([^()\n]*\))?)"
    r"\s*(?:===|!==|==|!=|<=|>=|=~|~=)\s*"
    r"(?P<rhs>[A-Za-z0-9_.\[\](){}\"'+-]+)"
)
_LABEL_LEAD = re.compile(
    r"^(?:test\s+(?:case|name)|tests?|assertions?|cases?|specs?|checks?)\s*:\s*",
    re.IGNORECASE,
)
_HEADING = "proof"
_MARKDOWN = MarkdownIt("commonmark")

_REF_BRIDGE = (
    r"(?:the|same|shared|verification|test|pytest|proof|command|output|run|suite|entry|in|from|of|for|with|as)"
)
_CHAINED_IDS = r"(?:(?:\s*,\s*(?:and\s+)?|\s+and\s+)(?:entry\s+)?ac-\d+)*"
_ENTRY_REF = re.compile(
    r"\b(?:"
    r"same(?:\s+(?:shared|verification|test|pytest|proof|command|output|run|suite|and|or)(?:/(?:output|command|run))?){0,5}"
    r"\s+as\s+(?:(?:the|entry|proof|run|in|for|of)\s+){0,3}"
    r"|(?:covered|proven|proved|verified|tested|shown|validated)\s+(?:by|in|under|with)\s+(?:" + _REF_BRIDGE + r"\s+){0,5}"
    r"|see\s+(?:" + _REF_BRIDGE + r"\s+){0,5}"
    r"|(?:shared|shares|reuses?)\s+(?:" + _REF_BRIDGE + r"\s+){0,5}"
    r"|included\s+in\s+(?:" + _REF_BRIDGE + r"\s+){0,5}"
    r"|(?:run|output|command)\s+(?:in|from|of)\s+(?:(?:the|entry|proof)\s+){0,2}"
    r")ac-\d+\b" + _CHAINED_IDS,
    re.IGNORECASE,
)
_SHARED_REF = re.compile(
    r"\b(?:"
    r"shared\s+(?:(?:verification|test|pytest|proof)\s+)?(?:run|block|command|output|verification|execution)(?:\s+above)?"
    r"|(?:(?:same|shared)\s+)?(?:(?:verification|test|pytest|proof)\s+)?(?:run|command|output|block)\s+(?:as\s+)?above"
    r"|(?:same\s+as|(?:covered|proven|proved|verified|tested|shown|validated)\s+(?:by|in|under|with)|see)"
    r"\s+(?:the\s+)?(?:shared\s+)?above"
    r")\b",
    re.IGNORECASE,
)
_SHARED_REF_BRIDGE = re.compile(
    r"(?:\b(?:same(?:\s+as)?|"
    r"(?:covered|proven|proved|verified|tested|shown|validated|included)\s+(?:by|in|under|with)|"
    r"see|reuses?|shares?|shared|using|uses?|from|in|per|via|with|under|by)\s+)?"
    r"(?:\bthe\s+)?$",
    re.IGNORECASE,
)
_REF_BRIDGE_VERB = (
    r"(?:covered|covers?|cover|verified|verif(?:y|ies)|tested|tests?|test|"
    r"proven|proved|proves?|prove|validated|validates?|validate|shown|shows?|show|"
    r"included|includes?|include|uses?|using|used|reuses?|reusing|reused|"
    r"shares?|sharing|shared|checks?|checked|checking|part)"
)
_REF_BRIDGE_PREP = r"(?:by|in|from|with|under|into|of|as|via|per|for)"
_REF_DET = r"(?:the|a|an|this|that)"
_REF_NEG_PREFIX = re.compile(
    r"\b(?:"
    r"(?:"
    r"not(?:\s+(?:yet|still|currently|actually|really))?"
    r"|never(?:\s+(?:been|yet))?"
    r"|no(?:\s+longer)?"
    r"|neither|nor|without"
    r"|(?:does|did|do|is|are|was|were|has|have|had|can|could|will|would|should|may|might)\s+not"
    r"(?:\s+(?:yet|still|currently|actually|really|be|been|have))?"
    r"|cannot(?:\s+(?:be|have))?"
    r"|(?:can|doesn|don|didn|isn|aren|wasn|weren|won|wouldn|shouldn|couldn|hasn|haven|hadn)['’]t"
    r"(?:\s+(?:yet|still|currently|be|been|have))?"
    r"|(?:unable|fails?|failed|failing)\s+to(?:\s+(?:be|have))?"
    r")(?:\s+" + _REF_BRIDGE_VERB + r")?(?:\s+" + _REF_BRIDGE_PREP + r")?(?:\s+" + _REF_DET + r")?"
    r"|(?:excluded|omitted|missing|absent|separate|different|removed|dropped)\s+(?:from|in|of)(?:\s+" + _REF_DET + r")?"
    r"|(?:failed|failing|skipped|untested|uncovered|unverified|unproven|unproved)\s+(?:in|by|under|during|on|from)(?:\s+" + _REF_DET + r")?"
    r"|(?:separate|different|unlike|outside(?:\s+of)?)(?:\s+" + _REF_DET + r")?"
    r")\s+$",
    re.IGNORECASE,
)
_REF_STATUS_END = (
    r"(?=\s*(?:$|[)\]\.,;!\n—–]|-(?!\w))"
    r"|\s+(?:from|in|by|here|yet|above|because|since|due\s+to)\b)"
)
_REF_NEG_SUFFIX = re.compile(
    r"^\s*(?:"
    r"(?:[^.,;!\n]*?)\?(?=\s|$)"
    r"|(?:[\(\[,]\s*|[—–-]\s*)(?:"
    r"(?:not\s+(?:yet\s+)?|(?:does|did|do|can|will|would|could|should)\s+not\s+"
    r"|(?:doesn|didn|don|can|won|wouldn|couldn|shouldn)['’]t\s+|cannot\s+|never\s+)"
    r"(?:covered|covers?|verified|verif(?:y|ies)|tested|tests?|proven|proved|proves?|"
    r"included|includes?|applicable|runs?|ran|in)\b"
    r"|(?:uncovered|untested|unverified|skipped|failed|failing|omitted|excluded|missing)" + _REF_STATUS_END
    + r")"
    r"|(?:\([^)]*\)\s*)?(?:"
    r"(?:does|did|do|will|would|could|should|can|may|might)\s+not"
    r"|cannot"
    r"|(?:doesn|didn|don|won|wouldn|couldn|shouldn|can|isn|aren|wasn|weren|hasn|haven|hadn)['’]t"
    r"|never"
    r"|(?:is|was|were|are|has|have)\s+(?:not|missing|incomplete|separate|excluded|omitted|skipped|failed|failing|uncovered|untested|unproven|unproved)"
    r"|skips?|skipped|omits?|omitted|excludes?|excluded|fails?|failed|failing"
    r")\b"
    r")",
    re.IGNORECASE,
)
_RUNNER_CMD = re.compile(
    r"^\s*(?:(?:env\s+)?(?:[A-Z_][A-Z0-9_]*=\S+\s+)*)?"
    r"(?:"
    r"(?:pytest|vitest|jest|mocha|unittest|rspec|phpunit|tox|nox|ctest)(?:\s*(?:$|(?:-\S+|\b(?:run|test|exec|check)\b).*))"
    r"|(?:python3?|uv|pip|npm|npx|yarn|pnpm|node|cargo|go|make|bundle|dotnet|mvn|gradle|bazel|sh|bash)"
    r"\s+(?:-\S+|\b(?:run|test|exec|check|build|lint|pytest|vitest|jest|mocha)\b).*"
    r")\s*$",
    re.IGNORECASE,
)
_ENV_ONLY_PHRASE = re.compile(
    r"^(?:"
    r"(?:on|in|at|from|under|with)\s+(?:(?:my|the|a|an|our|this|local|remote|ci|github|dev|staging|prod)\s+)*"
    r"(?:machine|laptop|box|host|mac|linux|windows|pc|computer|desktop|workstation|ci|pipeline|runner|workflow|env|environment|branch|setup)"
    r"|locally|here|above|below|cleanly|properly|correctly|successfully|fine|well|ok|okay"
    r")$",
    re.IGNORECASE,
)
_GENERIC_SUBJECT = (
    r"(?:(?:all|both|every|each|the|this|that|these|those|our|my|whole|full|entire|"
    r"new|existing|relevant|associated|above|shared|unit|integration|e2e|end-to-end|automated|local|ci|\d+)\s+){0,4}"
    r"(?:tests?|test\s+suites?|suites?|checks?|specs?|cases?|assertions?|runs?|commands?|builds?|"
    r"linters?|workflows?|pipelines?|verifications?|validations?|proofs?|results?|outputs?|ci|"
    r"everything|nothing|it|this|that|they|all|both|none|"
    r"(?:no|zero|0)\s+(?:errors?|failures?|issues?|warnings?|regressions?|problems?))"
)
_STATUS_COPULA_ADJS = (
    r"(?:good|fine|great|nice|awesome|solid|ok|okay|green|clean(?:ly)?|done|ready|"
    r"passing|passed|failing|failed|working|successful(?:ly)?|complete(?:d)?|finished|"
    r"verified|validated|confirmed|checked|tested|covered|proven|proved|satisfied|met|handled|"
    r"free\s+of\s+(?:errors?|failures?|issues?|regressions?)|"
    r"here|above|locally|in\s+ci|on\s+(?:my|the|a|local)\s+\w+)"
)
_STATUS_VERB_END = (
    r"(?=\s*(?:$|[.,;:!?)\]]|"
    r"(?:cleanly|properly|correctly|completely|fully|successfully|well|fine|ok|okay|"
    r"locally|here|above|below|now|already|again|too|"
    r"with|without|on|in|for|from|at|under|during|after|before|and|or|but|so|because|since)\b))"
)
_GENERIC_STATUS_CLAUSE = re.compile(
    r"^" + _GENERIC_SUBJECT +
    r"(?:\s+(?:on|in|for|from|of|with|during|under|at)\s+(?:[A-Za-z0-9_./'-]+\s+){0,4}[A-Za-z0-9_./'-]+)?"
    r"(?:"
    r"(?:\s+(?:have|has|had|are|is|was|were|be|been|can|could|will|would|should|did|do|does|"
    r"not|never|all|also|already|just|still|now|cleanly|properly|correctly|completely|fully|successfully|locally|fine|well|ok|okay)){0,3}"
    r"\s+(?:pass(?:es|ed|ing)?|fail(?:s|ed|ing)?|succeed(?:s|ed|ing)?|complet(?:e|es|ed|ing)|finish(?:es|ed|ing)?|"
    r"ran|runs?|running|execut(?:e|es|ed|ing)|work(?:s|ed|ing)?|occur(?:s|red|ring)?|"
    r"verified|validated|confirmed|checked|tested|covered|proven|proved|satisfied|met|handled)"
    r"|(?:\s+(?:have|has|had|can|could|will|would|should|all|also|already|just|still|now)){0,2}"
    r"\s+(?:is|are|was|were|be|been|stay(?:s|ed)?|remain(?:s|ed)?|look(?:s|ed)?|seem(?:s|ed)?|appear(?:s|ed)?)"
    r"\s+(?:all\s+)?(?:not\s+)?" + _STATUS_COPULA_ADJS +
    r")" + _STATUS_VERB_END,
    re.IGNORECASE,
)
_SUBJECTLESS_STATUS_CLAUSE = re.compile(
    r"^(?:"
    r"(?:ran|runs?|running|pass(?:es|ed|ing)?|fail(?:s|ed|ing)?|succeed(?:s|ed|ing)?|"
    r"complet(?:e|es|ed|ing)|finish(?:es|ed|ing)?|execut(?:e|es|ed|ing)|work(?:s|ed|ing)?|"
    r"verified|validated|confirmed|checked|tested|covered|proven|proved|skipped|done|ok|okay|green|clean(?:ly)?)"
    r"(?=\s*(?:$|(?:cleanly|properly|correctly|completely|fully|successfully|well|fine|ok|okay|"
    r"locally|here|above|now|already|again|with\s+(?:no|zero|0|\d+)\s+(?:errors?|failures?|issues?|warnings?)|"
    r"without\s+(?:errors?|failures?|issues?|warnings?)|"
    r"in\s+(?:ci|local|prod|staging|dev|docker|github|actions)|"
    r"on\s+(?:my|the|a|our|local|ci)\s+\w+|at\s+all)\b))"
    r"|looks?\s+(?:good|fine|great|ok|okay|clean|solid)|lgtm|sounds?\s+good|all\s+(?:good|set)|good\s+to\s+go|"
    r"ready\s+(?:to\s+(?:merge|ship|land|go)|for\s+review)\b|"
    r"(?:totally|very|pretty|super)\s+(?:good|fine|great|nice|awesome|clean|ok|okay|solid)|"
    r"(?:awesome|great|nice|perfect|sweet)(?:\s*$|\s+(?:on|in|locally|here)\b)"
    r"|(?:with\s+)?(?:no|zero|0)\s+(?:errors?|failures?|issues?|warnings?|regressions?|problems?)"
    r"(?=\s*(?:$|(?:(?:were|was|are|is|have\s+been|had\s+been)\s+)?(?:found|reported|seen|detected|observed|occurred)\b|"
    r"locally\b|here\b|in\s+ci\b|on\s+(?:my|the|a|local)\s+\w+|at\s+all\b))"
    r"|\d+\s+(?:passed|passing|failed|failing|tests?|checks?|specs?|cases?|assertions?)\b"
    r"|see\s+(?:the\s+)?(?:output|above|below|logs?|results?|run|command|tests?|suite)\b"
    r"|as\s+shown\s+above\b"
    r")",
    re.IGNORECASE,
)
_META_LEAD = re.compile(
    r"^(?:(?:(?:the|this|these|our|above|shared)\s+)?(?:tests?|test\s+suite|suite|checks?|specs?|cases?|assertions?|it)\s+)?"
    r"(?:asserts?|asserting|checks?|checking|verif(?:y|ies|ying)|confirms?|confirming|"
    r"validat(?:e|es|ing)|prov(?:e|es|ing)|ensur(?:e|es|ing)|covers?|covering|"
    r"exercis(?:e|es|ing)|tests?|testing)"
    r"(?:\s+(?:that|whether|how|for))?\s+",
    re.IGNORECASE,
)
_NON_ASSERTION_OBJECT_START = re.compile(
    r"^(?:on|in|at|locally|here|above|is|are|was|were|be|been|have|has|had|do|does|did|"
    r"can|could|will|would|should|ran|worked|looked)\b",
    re.IGNORECASE,
)
_IRREGULAR_PARTICIPLES = (
    r"kept|sent|built|bound|found|caught|hidden|written|thrown|shown|taken|given|"
    r"chosen|frozen|broken|spoken|stolen|driven|drawn|held|left|lost|read|set|reset|"
    r"cut|split|shut|hit|put|paid|made|sold|told|spent|lent|meant|dealt|felt|swept|"
    r"undone|overridden|forgiven|forbidden|forgotten|withdrawn|rebuilt|rewritten|unset|upheld"
)
_STATUS_PARTICIPLES = frozenset({
    "passed", "failed", "succeeded", "completed", "finished", "verified", "tested",
    "checked", "validated", "confirmed", "covered", "proven", "proved", "satisfied",
    "met", "handled", "done", "green", "clean", "good", "fine", "great", "nice",
    "awesome", "ready", "working", "passing", "failing", "running", "executed",
})
_PASSIVE_PREDICATE = re.compile(
    r"\b(?:is|are|was|were|be|been|gets?|remains?)\s+"
    r"(?:(?:not|never|still|always|properly|correctly|automatically|safely|cleanly|silently|explicitly|strictly|only)\s+){0,2}"
    r"([a-z]{3,}(?:ed|en)|" + _IRREGULAR_PARTICIPLES + r")\b",
    re.IGNORECASE,
)
_OUTCOME_VERBS = frozenset({
    "pass", "fail", "succeed", "complete", "finish", "work", "run", "execute",
    "stay", "remain", "look", "seem", "appear", "be", "have", "do",
})
_DOMAIN_FAIL_VERB = re.compile(r"\bfails?\b", re.IGNORECASE)
_DOMAIN_OVERLAP_NOUNS = frozenset({
    "output", "outputs", "entry", "entries", "block", "blocks", "command", "commands",
    "section", "sections", "criterion", "criteria", "proof", "proofs",
    "error", "errors", "failure", "failures", "issue", "issues", "result", "results",
})
_MODAL_PREDICATE = re.compile(
    r"\b(?:cannot|can['’]t|must(?:\s+not)?|mustn['’]t|should(?:\s+not)?|shouldn['’]t|"
    r"will(?:\s+not)?|won['’]t|may(?:\s+not)?|shall(?:\s+not)?|"
    r"(?:do|does|did)\s+not|(?:don|doesn|didn)['’]t|never)\s+"
    r"(?:(?:be|have|still|also|only|always)\s+){0,2}([a-z]{2,})\b",
    re.IGNORECASE,
)
_COPULA_VALUE_PREDICATE = re.compile(
    r"\b(?:is|are|was|were|remains?|stays?)\s+"
    r"(?:(?:not|never|still|always|strictly|exactly|now|at\s+least|at\s+most)\s+){0,2}"
    r"(?:"
    r"\d+(?:\.\d+)?(?:%|ms|s|sec|secs|min|mins|h|hr|hrs|b|kb|mb|gb)?(?=\s|$|[.,;)\]])"
    r"|(?:empty|non-empty|nonempty|blank|null|nil|none|undefined|nan|zero|true|false|"
    r"valid|invalid|present|absent|missing|unique|distinct|identical|equal|"
    r"readonly|read-only|disabled|enabled|active|inactive|expired|open|closed|"
    r"locked|unlocked|public|private|unchanged|sorted|ordered|ascending|descending)\b"
    r"|\"[^\"]+\"|'[^']+'"
    r"|[A-Za-z0-9._-]+/[A-Za-z0-9._+-]+"
    r")",
    re.IGNORECASE,
)
_BEHAVIORAL_VERB = re.compile(
    r"(?<![A-Za-z0-9_-])(?:"
    r"reject(?:s|ed|ing)?|refus(?:e|es|ed|ing)|accept(?:s|ed|ing)?|block(?:s|ed|ing)?|"
    r"allow(?:s|ed|ing)?|den(?:y|ies|ied|ying)|forbid(?:s|den|ding)?|requir(?:e|es|ed|ing)|"
    r"return(?:s|ed|ing)?|rais(?:e|es|ed|ing)|throw(?:s|n|ing)?|threw|prevent(?:s|ed|ing)?|"
    r"enforc(?:e|es|ed|ing)|preserv(?:e|es|ed|ing)|strip(?:s|ped|ping)?|ignor(?:e|es|ed|ing)|"
    r"skip(?:s|ped|ping)?|pars(?:e|es|ed|ing)|bind(?:s|ing)?|bound|resolv(?:e|es|ed|ing)|"
    r"exclud(?:e|es|ed|ing)|includ(?:e|es|ed|ing)|omit(?:s|ted|ting)?|drop(?:s|ped|ping)?|"
    r"keep(?:s|ing)?|kept|redirect(?:s|ed|ing)?|expir(?:e|es|ed|ing)|retr(?:y|ies|ied|ying)|"
    r"persist(?:s|ed|ing)?|hash(?:es|ed|ing)?|encrypt(?:s|ed|ing)?|decrypt(?:s|ed|ing)?|"
    r"filter(?:s|ed|ing)?|sort(?:s|ed|ing)?|limit(?:s|ed|ing)?|waiv(?:e|es|ed|ing)|"
    r"sanitiz(?:e|es|ed|ing)|escap(?:e|es|ed|ing)|truncat(?:e|es|ed|ing)|normaliz(?:e|es|ed|ing)|"
    r"dedup(?:e|es|ed|ing|licat(?:e|es|ed|ing))|invalidat(?:e|es|ed|ing)|throttl(?:e|es|ed|ing)|"
    r"emit(?:s|ted|ting)?|revok(?:e|es|ed|ing)|rotat(?:e|es|ed|ing)|merg(?:e|es|ed|ing)|"
    r"encod(?:e|es|ed|ing)|decod(?:e|es|ed|ing)|serializ(?:e|es|ed|ing)|deserializ(?:e|es|ed|ing)|"
    r"grant(?:s|ed|ing)?|start(?:s|ed|ing)?|end(?:s|ed|ing)?|avoid(?:s|ed|ing)?|cap(?:s|ped|ping)?|"
    r"creat(?:e|es|ed|ing)|add(?:s|ed|ing)?|remov(?:e|es|ed|ing)|delet(?:e|es|ed|ing)|"
    r"updat(?:e|es|ed|ing)|set(?:s|ting)?|clear(?:s|ed|ing)?|reset(?:s|ting)?|"
    r"writ(?:e|es|ing|ten)|wrote|read(?:s|ing)?|load(?:s|ed|ing)?|sav(?:e|es|ed|ing)|"
    r"stor(?:e|es|ed|ing)|fetch(?:es|ed|ing)?|send(?:s|ing)?|sent|receiv(?:e|es|ed|ing)|"
    r"contain(?:s|ed|ing)?|respond(?:s|ed|ing)?|default(?:s|ed|ing)?|trigger(?:s|ed|ing)?|"
    r"yield(?:s|ed|ing)?|produc(?:e|es|ed|ing)|overwrit(?:e|es|ing|ten)|overwrote|"
    r"overrid(?:e|es|ing|den)|overrode|replac(?:e|es|ed|ing)|equal(?:s|ed|ing)?|"
    r"match(?:es|ed|ing)?|append(?:s|ed|ing)?|insert(?:s|ed|ing)?|extract(?:s|ed|ing)?|"
    r"split(?:s|ting)?|join(?:s|ed|ing)?|wrap(?:s|ped|ping)?|cach(?:e|es|ed|ing)|"
    r"evict(?:s|ed|ing)?|flush(?:es|ed|ing)?|log(?:s|ged|ging)?|record(?:s|ed|ing)?|"
    r"count(?:s|ed|ing)?|format(?:s|ted|ting)?|render(?:s|ed|ing)?|open(?:s|ed|ing)?|"
    r"clos(?:e|es|ed|ing)|map(?:s|ped|ping)?|rout(?:e|es|ed|ing)|dispatch(?:es|ed|ing)?|"
    r"queu(?:e|es|ed|ing)|schedul(?:e|es|ed|ing)|cancel(?:s|ed|led|ing|ling)?|abort(?:s|ed|ing)?|"
    r"sign(?:s|ed|ing)?|authenticat(?:e|es|ed|ing)|authoriz(?:e|es|ed|ing)|"
    r"lock(?:s|ed|ing)?|unlock(?:s|ed|ing)?|commit(?:s|ted|ting)?|revert(?:s|ed|ing)?|"
    r"migrat(?:e|es|ed|ing)|prun(?:e|es|ed|ing)|clean(?:s|ed|ing)|"
    r"enabl(?:e|es|ed|ing)|disabl(?:e|es|ed|ing)|register(?:s|ed|ing)?|"
    r"publish(?:es|ed|ing)?|propagat(?:e|es|ed|ing)|forward(?:s|ed|ing)?"
    r")(?![A-Za-z0-9_-])",
    re.IGNORECASE,
)
_ENV_NOUNS = frozenset({
    "machine", "machines", "laptop", "laptops", "mac", "macos", "osx", "macbook",
    "linux", "ubuntu", "debian", "fedora", "alpine", "windows", "wsl", "pc",
    "computer", "desktop", "workstation", "box", "host", "env", "environment",
    "setup", "build", "builds", "pipeline", "pipelines", "workflow", "workflows",
    "runner", "runners", "ci", "github", "actions", "docker", "container", "vm",
    "staging", "prod", "dev", "remote",
})
_RUNNER_BINARIES = frozenset({
    "pytest", "vitest", "jest", "mocha", "unittest", "rspec", "phpunit", "tox", "nox", "ctest",
    "python", "python3", "uv", "pip", "npm", "npx", "yarn", "pnpm", "node", "cargo", "go",
    "make", "bundle", "dotnet", "mvn", "gradle", "bazel", "sh", "bash",
})
_TEST_WRAPPER_CALLEES = frozenset({
    "it", "test", "describe", "context", "specify", "case", "spec", "suite",
})
_ASSERTION_CALLEES = frozenset({
    "assert", "check", "verify", "expect", "ensure", "confirm",
})
_IDENTITY_SENTINELS = frozenset({
    "none", "true", "false", "null", "undefined", "empty",
})
_CODE_LITERAL_OR_GENERIC = frozenset({
    "true", "false", "none", "null", "undefined", "nil", "nan",
    "all", "everything", "nothing", "something", "anything",
    "it", "this", "that", "they", "them", "both", "each", "every",
    "ok", "okay", "green", "good", "fine", "great", "nice", "awesome",
    "clean", "done", "ready", "pass", "passed", "passing",
    "fail", "failed", "failing", "success", "succeeded", "working", "works",
    "verified", "checked", "tested", "covered", "local", "locally", "ci",
})
_MEMBERSHIP_NON_CODE_LHS = _CODE_LITERAL_OR_GENERIC | frozenset({
    "ran", "run", "running", "executed", "completed", "finished",
})
_MEMBERSHIP_NON_CODE_RHS = _CODE_LITERAL_OR_GENERIC | _ENV_NOUNS | frozenset({
    "here", "above", "below",
})
_SHARED_FILLER = frozenset({
    "assert", "asserts", "asserting", "assertion", "assertions",
    "check", "checks", "checking", "verify", "verifies", "verifying",
    "confirm", "confirms", "confirming", "confirmed", "validate", "validates", "validating", "validated",
    "prove", "proves", "proving", "ensure", "ensures", "ensuring",
    "cover", "covers", "covering", "exercise", "exercises", "exercising",
    "test", "tests", "testing", "case", "cases", "spec", "specs", "suite", "suites",
    "covered", "verified", "proven", "proved", "tested", "same", "see", "uses", "using",
    "reuses", "reuse", "shares", "share", "shared", "included", "shown",
    "run", "runs", "ran", "block", "command", "output", "above", "below", "top", "level",
    "review", "qa", "proof", "entry", "entries", "section", "criterion", "criteria",
    "verification", "execution", "execute", "executed", "complete", "completed", "finish", "finished",
    "all", "everything", "nothing", "something", "anything", "both", "each", "every",
    "either", "neither", "none", "zero", "whole", "full", "entire", "some", "any",
    "many", "much", "most", "more", "other", "others", "such", "here", "there",
    "also", "too", "still", "just", "only", "very", "well", "local", "locally", "ready",
    "passed", "passes", "pass", "passing", "failed", "fails", "fail", "failing",
    "failure", "failures", "error", "errors", "regression", "regressions",
    "ok", "okay", "green", "works", "working", "done", "clean", "cleanly",
    "succeeded", "succeeds", "success", "successfully", "result", "results",
    "properly", "correctly", "completely", "fully", "totally", "overall",
    "handled", "satisfied", "met", "issues", "issue", "looks", "good", "fine",
    "great", "nice", "awesome", "solid", "perfect", "sweet", "lgtm",
    "pytest", "jest", "vitest", "unittest", "mocha", "cargo", "npm", "npx",
    "yarn", "pnpm", "python", "python3", "node", "go", "make", "tox", "nox",
    "rspec", "phpunit",
    "from", "by", "in", "for", "with", "without", "per", "as", "of", "on", "to", "at",
    "into", "out", "up", "over", "under", "about", "through",
    "the", "this", "that", "these", "those", "it", "its", "they", "them", "their",
    "i", "we", "our", "us", "my", "me", "you", "your",
    "is", "are", "was", "were", "be", "been", "being", "do", "does", "did",
    "has", "have", "had", "can", "could", "will", "would", "shall", "should", "may", "might", "must",
    "and", "or", "but", "nor", "not", "no", "if", "when", "while", "where",
    "which", "who", "what", "how", "than", "then", "so", "a", "an", "even", "often", "between", "indeed",
})


@dataclass(frozen=True)
class Required:
    id: str
    kind: Kind
    journeys: tuple[str, ...] | None = ()


class _CutFence(NamedTuple):
    indent: str
    first_cut_line: int
    closing_line: int


class _CodeSpan(NamedTuple):
    content: str
    preceded_by_cue: bool


@dataclass(frozen=True)
class _Direct:
    pass


@dataclass(frozen=True)
class _EntryRef:
    targets: tuple[str, ...]


@dataclass(frozen=True)
class _SharedRef:
    assertion: str


@dataclass(frozen=True)
class _Incomplete:
    reason: str


_ProofSource = _Direct | _EntryRef | _SharedRef | _Incomplete


@dataclass(frozen=True)
class _SharedBlock:
    codes: int
    outputs: int
    empty_fences: int

    @property
    def valid(self) -> bool:
        return self.codes > 0 and self.outputs > 0 and self.empty_fences == 0


@dataclass(frozen=True)
class _Entry:
    order: int
    codes: int
    outputs: int
    empty_fences: int
    text: list[str]
    unverified: bool
    source: _ProofSource


@dataclass(frozen=True)
class _ProofSection:
    shared: _SharedBlock | None
    entries: dict[str, _Entry]


def required(brief: str, issue_body: str | None = None) -> tuple[Required, ...]:
    """The proof each builder criterion of the brief's ticket needs, in order."""
    from lib.evidence.criteria import quoted_ticket
    from lib.feeder import parse_intake

    ticket = quoted_ticket(brief)
    template = parse_intake(ticket, ())
    every = _journeys(_whole_lines(ticket)) or _journeys(issue_body or "") or None
    items: list[Required] = []
    for position, item in enumerate(_listed_above_quote(brief, ticket) or template.criteria, start=1):
        prefix = _PREFIX.match(item)
        criterion = prefix.group(1).lower() if prefix else f"ac-{position}"
        tag = qa_tag(item[prefix.end():] if prefix else item)
        if tag is None:
            items.append(Required(criterion, "review"))
        else:
            items.append(Required(criterion, "qa", tag.journeys or every))
    return tuple(items)


def _listed_above_quote(brief: str, ticket: str) -> tuple[str, ...]:
    from lib.feeder import parse_intake

    return parse_intake(brief[:brief.find(ticket)], ()).criteria if ticket != brief else ()


def _journeys(ticket: str) -> tuple[str, ...]:
    from lib.feeder import parse_intake

    return tuple(journey.id for journey in parse_intake(ticket, ()).journeys)


def _whole_lines(ticket: str) -> str:
    cut = _CUT.search(ticket)
    return ticket[:cut.start()].rpartition("\n")[0] if cut else ticket


def to_detail(items: tuple[Required, ...]) -> list[dict]:
    return [
        {"id": item.id, "kind": item.kind, "journeys": None if item.journeys is None else list(item.journeys)}
        for item in items
    ]


def from_detail(value: object) -> tuple[Required, ...] | None:
    """The items a job detail's `proof` holds; None when it holds none or is malformed."""
    if not isinstance(value, list):
        return None
    items: list[Required] = []
    for entry in value:
        if not isinstance(entry, dict):
            return None
        criterion, kind, journeys = entry.get("id"), entry.get("kind"), entry.get("journeys")
        if (
            not isinstance(criterion, str)
            or not _ID.fullmatch(criterion)
            or kind not in get_args(Kind)
            or not (journeys is None and kind == "qa" or isinstance(journeys, list))
            or not all(isinstance(journey, str) for journey in journeys or ())
        ):
            return None
        items.append(Required(criterion, kind, None if journeys is None else tuple(journeys)))
    return tuple(items)


def missing(items: tuple[Required, ...], ready_body: str) -> list[str]:
    """Why the ready's Proof section does not prove items; empty when it does."""
    section = _parse_section(ready_body)
    absent = [item.id for item in items if item.id not in section.entries]
    found = [f"ready has no Proof entry for {', '.join(absent)}"] if absent else []
    required_by_id = {item.id: item for item in items}
    for item in items:
        entry = section.entries.get(item.id)
        if entry is not None:
            found.extend(_problems(item, entry, section, required_by_id))
    return found


def _problems(
    item: Required,
    entry: _Entry,
    section: _ProofSection,
    required_by_id: dict[str, Required],
) -> list[str]:
    name = f"Proof entry {item.id} ({item.kind})"
    if item.kind == "review":
        return _review_problems(name, item, entry, section, required_by_id)
    shown = entry.codes > 0 and entry.outputs > 0 and entry.empty_fences == 0
    text = "\n".join(entry.text)
    if entry.unverified:
        return [] if shown else [
            f"{name} is unverified but lacks the doctor command in backticks and its output in a fenced block"
        ]
    if item.journeys is None:
        return [
            f"{name} binds journeys neither the brief's ticket quote nor the source issue shows, so write it as "
            "unverified with the doctor command in backticks and its output in a fenced block"
        ]
    found = [] if shown else [
        f"{name} needs the verify-skill command in backticks and its output in a fenced block"
    ]
    unnamed = [
        journey for journey in item.journeys
        if not re.search(rf"(?<![a-z0-9-]){re.escape(journey)}(?![a-z0-9-])", text)
    ]
    if unnamed:
        found.append(f"{name} does not name journey {', '.join(unnamed)}")
    return found


def _review_problems(
    name: str,
    item: Required,
    entry: _Entry,
    section: _ProofSection,
    required_by_id: dict[str, Required],
) -> list[str]:
    source = entry.source
    if isinstance(source, _Direct):
        return []
    if isinstance(source, _Incomplete):
        return [f"{name} {source.reason}"]
    if isinstance(source, _EntryRef):
        return _entry_ref_problems(name, item, entry, source.targets, section.entries, required_by_id)
    return _shared_ref_problems(name, source.assertion, section.shared)


def _entry_ref_problems(
    name: str,
    item: Required,
    entry: _Entry,
    targets: tuple[str, ...],
    entries: dict[str, _Entry],
    required_by_id: dict[str, Required],
) -> list[str]:
    found: list[str] = []
    for target in targets:
        if target == item.id:
            found.append(f"{name} cannot reference itself ({target})")
        elif target not in entries:
            found.append(f"{name} references missing Proof entry {target}")
        elif _has_cycle(item.id, target, entries):
            found.append(f"{name} has a circular reference through {target}")
        elif entries[target].order >= entry.order:
            found.append(f"{name} cannot forward-reference later Proof entry {target}")
        elif target not in required_by_id or required_by_id[target].kind != "review":
            found.append(f"{name} cannot reference non-review Proof entry {target}")
        elif entries[target].unverified:
            found.append(f"{name} cannot reference unverified Proof entry {target}")
        elif not isinstance(entries[target].source, _Direct):
            found.append(
                f"{name} references {target}, which does not have its own valid command and non-empty fenced output block"
            )
    return found


def _shared_ref_problems(name: str, assertion: str, shared: _SharedBlock | None) -> list[str]:
    found: list[str] = []
    if shared is None:
        found.append(f"{name} references a shared verification run, but ## Proof has no top-level shared block")
    elif shared.empty_fences > 0:
        found.append(f"{name} references a shared verification run whose fenced output block is empty")
    elif not shared.valid:
        found.append(
            f"{name} references a shared verification run, but the top-level block needs the command in backticks "
            "and its output in a fenced block"
        )
    if not assertion:
        found.append(
            f"{name} references a shared verification run but does not name the assertion or test covering it"
        )
    return found


def _has_cycle(start: str, target: str, entries: dict[str, _Entry]) -> bool:
    def walk(node: str, path: frozenset[str]) -> bool:
        if node in path:
            return True
        entry = entries.get(node)
        if entry is None or not isinstance(entry.source, _EntryRef):
            return False
        next_path = path | {node}
        return any(walk(nxt, next_path) for nxt in entry.source.targets)

    return walk(target, frozenset({start}))


def _parse_section(body: str) -> _ProofSection:
    tokens = _parse_with_raw_output(body or "")
    section = _section(tokens)
    entries: dict[str, _Entry] = {}
    first_entry_start = section.stop
    for start, end in _top_level_items(tokens, section):
        first = tokens[start + 2] if tokens[start + 1].type == "paragraph_open" else None
        match = _ENTRY_ID.match(_inline_text(first)) if first is not None else None
        if match is None:
            continue
        if first_entry_start == section.stop:
            first_entry_start = start
        entry_id = match.group(1).lower()
        if entry_id in entries:
            continue
        id_span = _leading_code(first)
        codes = 0
        outputs = 0
        empty_fences = 0
        text: list[str] = []
        status_parts: list[str] = []
        non_id_codes: list[_CodeSpan] = []
        post_prefix_parts: list[str] = []
        for token in tokens[start:end]:
            if token.type == "inline":
                entry_id_span = id_span if token is first else None
                prev_text = ""
                for child in token.children or ():
                    if _is_command_span(child, entry_id_span):
                        codes += 1
                        non_id_codes.append(_CodeSpan(child.content, bool(_CUE_PREFIX.search(prev_text))))
                        prev_text = ""
                    elif child.type == "text":
                        prev_text += child.content
                    elif child.type == "softbreak":
                        prev_text += " "
                    elif child.type in ("hardbreak", "code_inline"):
                        prev_text = ""
                inline_str = _inline_text(token)
                text.append(inline_str)
                status_parts.append(_status_text(token, entry_id_span))
                post_prefix_parts.append(inline_str[match.end():] if token is first else inline_str)
            elif token.type in ("fence", "code_block"):
                if token.content.strip():
                    outputs += 1
                else:
                    empty_fences += 1
                text.append(token.content)
        post_prefix = "\n".join(post_prefix_parts)
        source = _classify_entry(codes, outputs, empty_fences, post_prefix, non_id_codes)
        entries[entry_id] = _Entry(
            order=len(entries),
            codes=codes,
            outputs=outputs,
            empty_fences=empty_fences,
            text=text,
            unverified=_is_unverified_status("\n".join(status_parts)),
            source=source,
        )
    shared = _shared_block(tokens, section.start, first_entry_start)
    return _ProofSection(shared=shared, entries=entries)


def _shared_block(tokens: list[Token], start: int, stop: int) -> _SharedBlock | None:
    codes = 0
    outputs = 0
    empty_fences = 0
    for index in range(start, stop):
        token = tokens[index]
        if token.type == "inline" and token.level == 1 and index > start and tokens[index - 1].type == "paragraph_open":
            codes += sum(_is_command_span(child) for child in token.children or ())
        elif token.type in ("fence", "code_block") and token.level == 0:
            if token.content.strip():
                outputs += 1
            else:
                empty_fences += 1
    return _SharedBlock(codes, outputs, empty_fences) if (codes or outputs or empty_fences) else None


def _is_command_span(child: Token, id_span: Token | None = None) -> bool:
    if child.type != "code_inline" or child is id_span:
        return False
    content = child.content.strip()
    lower = content.lower()
    return bool(content) and lower != "unverified" and _ID.fullmatch(lower) is None


def _status_text(token: Token, id_span: Token | None) -> str:
    parts: list[str] = []
    for child in token.children or ():
        if child.type == "text":
            parts.append(child.content)
        elif child.type in ("softbreak", "hardbreak"):
            parts.append("\n")
        elif child is id_span:
            parts.append(child.content)
        elif child.type == "code_inline":
            parts.append("unverified" if child.content.strip().lower() == "unverified" else "\x00")
    return "".join(parts)


def _is_unverified_status(status_text: str) -> bool:
    body = _STATUS_PREFIX.sub("", status_text, count=1)
    return bool(
        _UNVERIFIED_TAG.search(body)
        or _UNVERIFIED_STATUS.search(body)
        or _UNVERIFIED_CLAUSE.search(body)
    )


def _is_affirmative_ref(text: str, match: re.Match[str]) -> bool:
    if _REF_NEG_PREFIX.search(text[:match.start()]):
        return False
    return _REF_NEG_SUFFIX.search(text[match.end():]) is None


def _classify_entry(
    codes: int,
    outputs: int,
    empty_fences: int,
    post_prefix: str,
    non_id_codes: list[_CodeSpan],
) -> _ProofSource:
    if empty_fences > 0:
        return _Incomplete("has an empty fenced output block")
    if codes > 0 and outputs > 0:
        return _Direct()
    body = _LEADING_KIND.sub("", post_prefix)
    targets = tuple(dict.fromkeys(
        target.lower()
        for ref in _ENTRY_REF.finditer(body)
        if _is_affirmative_ref(body, ref)
        for target in _AC_ID.findall(ref.group(0))
    ))
    if targets:
        return _EntryRef(targets)
    shared_refs = [ref for ref in _SHARED_REF.finditer(body) if _is_affirmative_ref(body, ref)]
    if shared_refs:
        return _SharedRef(_extract_shared_assertion(body, shared_refs, non_id_codes))
    return _Incomplete("needs the command in backticks and its output in a fenced block")


def _extract_shared_assertion(
    body: str,
    shared_refs: list[re.Match[str]],
    non_id_codes: list[_CodeSpan],
) -> str:
    for span in non_id_codes:
        found = _code_span_assertion(span.content, span.preceded_by_cue)
        if found:
            return found
    prose = _EMPTY_BRACKETS.sub(" ", _AC_ID.sub(" ", _strip_shared_refs(body, shared_refs)))
    bare = _BARE_TEST_OR_FILE.search(prose)
    if bare is not None:
        return bare.group(0)
    for quoted in _QUOTED_TITLE.finditer(prose):
        title = next(group for group in quoted.groups() if group is not None).strip()
        preceded = bool(_CUE_PREFIX.search(prose[:quoted.start()]))
        if _quoted_title_assertion(title, preceded):
            return title
    for clause in _PROSE_CLAUSE.split(prose):
        found = _prose_assertion(clause)
        if found:
            return found
    return ""


def _code_span_assertion(code: str, preceded_by_cue: bool) -> str:
    stripped = code.strip()
    if not stripped or _ID.fullmatch(stripped.lower()) or stripped.lower() == "unverified":
        return ""
    if _BARE_TEST_OR_FILE.search(stripped):
        return stripped
    if _is_flag_only(stripped) or _is_runner_command(stripped):
        return ""
    if _is_code_assertion_expr(stripped):
        return stripped
    if _is_run_status_clause(stripped):
        return ""
    if not any(char.isspace() for char in stripped):
        if (_IDENT_SEP.search(stripped) or _CAMEL_CASE.search(stripped) or stripped.endswith("()")) and _substantive_words(stripped):
            return stripped
    if _is_env_or_generic_phrase(stripped):
        return ""
    if _prose_assertion(stripped):
        return stripped
    if preceded_by_cue and _domain_words(stripped):
        return stripped
    return ""


def _quoted_title_assertion(title: str, preceded_by_cue: bool = False) -> bool:
    if not title or _is_flag_only(title) or _is_runner_command(title):
        return False
    if _BARE_TEST_OR_FILE.search(title) or _is_code_assertion_expr(title):
        return True
    if _is_run_status_clause(title) or _is_env_or_generic_phrase(title):
        return False
    if _prose_assertion(title):
        return True
    return preceded_by_cue and bool(_domain_words(title))


def _prose_assertion(clause: str) -> str:
    cleaned = _trim_clause(clause)
    if not cleaned:
        return ""
    label = _LABEL_LEAD.match(cleaned)
    if label is not None:
        obj = _trim_clause(cleaned[label.end():])
        if not obj or _is_flag_only(obj) or _is_runner_command(obj):
            return ""
        if _BARE_TEST_OR_FILE.search(obj) or _is_code_assertion_expr(obj):
            return obj
        if _is_run_status_clause(obj) or _is_env_or_generic_phrase(obj):
            return ""
        return obj
    if _is_flag_only(cleaned) or _is_runner_command(cleaned):
        return ""
    if _is_code_assertion_expr(cleaned):
        return cleaned
    if _COLON_SPLIT.search(cleaned):
        for part in _COLON_SPLIT.split(cleaned):
            found = _prose_assertion(part)
            if found:
                return found
        return ""
    if _is_run_status_clause(cleaned) or _is_env_or_generic_phrase(cleaned):
        return ""
    meta = _META_LEAD.match(cleaned)
    if meta is not None:
        obj = _trim_clause(cleaned[meta.end():])
        if not obj or _NON_ASSERTION_OBJECT_START.match(obj) or _is_flag_only(obj) or _is_runner_command(obj):
            return ""
        if _is_code_assertion_expr(obj):
            return obj
        if _is_run_status_clause(obj) or _is_env_or_generic_phrase(obj):
            return ""
        return obj
    for passive in _PASSIVE_PREDICATE.finditer(cleaned):
        participle = passive.group(1).lower()
        if participle not in _STATUS_PARTICIPLES and participle not in _SHARED_FILLER:
            if _has_domain_subject(cleaned[:passive.start()]):
                return cleaned
    for modal in _MODAL_PREDICATE.finditer(cleaned):
        verb = modal.group(1).lower()
        if verb not in _OUTCOME_VERBS and verb not in _SHARED_FILLER:
            if _has_domain_subject(cleaned[:modal.start()]):
                return cleaned
    for copula in _COPULA_VALUE_PREDICATE.finditer(cleaned):
        if _has_domain_subject(cleaned[:copula.start()]):
            return cleaned
    for comp in _INLINE_COMPARISON.finditer(cleaned):
        if _has_code_identifier(comp.group("lhs")) or _has_code_identifier(comp.group("rhs")):
            return cleaned
    behavioral = _BEHAVIORAL_VERB.search(cleaned)
    if behavioral is not None:
        verb_word = behavioral.group(0).lower()
        if any(word != verb_word for word in _domain_words(cleaned)):
            return cleaned
    fail_match = _DOMAIN_FAIL_VERB.search(cleaned)
    if fail_match is not None and _has_domain_subject(cleaned[:fail_match.start()]):
        return cleaned
    return ""


def _matching_quote(text: str, start: int) -> int:
    quote = text[start]
    index = start + 1
    while index < len(text):
        char = text[index]
        if char == "\\":
            index += 2
            continue
        if char == quote:
            return index
        index += 1
    return -1


def _matching_close(text: str, start: int) -> int:
    pairs = {"(": ")", "[": "]", "{": "}"}
    closer = pairs[text[start]]
    depth = 0
    index = start
    while index < len(text):
        char = text[index]
        if char in ("\"", "'"):
            end_quote = _matching_quote(text, index)
            if end_quote == -1:
                return -1
            index = end_quote + 1
            continue
        if char == text[start]:
            depth += 1
        elif char == closer:
            depth -= 1
            if depth == 0:
                return index
        index += 1
    return -1


def _unmatched_closer(text: str, opener: str, closer: str) -> bool:
    depth = 0
    index = 0
    while index < len(text):
        char = text[index]
        if char in ("\"", "'"):
            end_quote = _matching_quote(text, index)
            if end_quote == -1:
                return False
            index = end_quote + 1
            continue
        if char == opener:
            depth += 1
        elif char == closer:
            depth -= 1
        index += 1
    return depth < 0


def _trim_clause(clause: str) -> str:
    text = clause.strip(" \t\r\n:,-—–")
    while text:
        if len(text) >= 2 and (
            (text[0] == "(" and _matching_close(text, 0) == len(text) - 1)
            or (text[0] == "[" and _matching_close(text, 0) == len(text) - 1)
            or (text[0] in ("\"", "'") and _matching_quote(text, 0) == len(text) - 1)
            or (text[0] == "“" and text[-1] == "”" and "”" not in text[1:-1])
        ):
            text = text[1:-1].strip(" \t\r\n:,-—–")
            continue
        if text[0] in ("(", "[") and _matching_close(text, 0) == -1:
            text = text[1:].strip(" \t\r\n:,-—–")
            continue
        if text[-1] == ")" and _unmatched_closer(text, "(", ")"):
            text = text[:-1].strip(" \t\r\n:,-—–")
            continue
        if text[-1] == "]" and _unmatched_closer(text, "[", "]"):
            text = text[:-1].strip(" \t\r\n:,-—–")
            continue
        break
    return text


def _split_top_level(
    text: str,
    operators: tuple[str, ...],
    *,
    case_insensitive: bool = False,
    skip_tokens: tuple[str, ...] = (),
) -> list[str] | None:
    haystack = text.lower() if case_insensitive else text
    parts: list[str] = []
    start = 0
    depth = 0
    index = 0
    length = len(text)
    while index < length:
        char = text[index]
        if char in ("\"", "'"):
            end_quote = _matching_quote(text, index)
            if end_quote == -1:
                return None
            index = end_quote + 1
            continue
        if char in "([{":
            depth += 1
            index += 1
            continue
        if char in ")]}":
            depth -= 1
            if depth < 0:
                return None
            index += 1
            continue
        if depth == 0:
            skipped = next((tok for tok in skip_tokens if haystack.startswith(tok, index)), None)
            if skipped is not None:
                index += len(skipped)
                continue
            matched = next((op for op in operators if haystack.startswith(op, index)), None)
            if matched is not None:
                parts.append(text[start:index])
                index += len(matched)
                start = index
                continue
        index += 1
    if depth != 0:
        return None
    parts.append(text[start:])
    return parts


def _has_code_identifier(operand: str) -> bool:
    unquoted = _QUOTED_LITERAL.sub(" ", operand)
    return any(tok.lower() not in _CODE_LITERAL_OR_GENERIC for tok in _CODE_IDENT.findall(unquoted))


def _is_simple_operand(expr: str) -> bool:
    text = expr.strip()
    if text.startswith(("not ", "!", "-", "+", "~")):
        text = text[4:].strip() if text.startswith("not ") else text[1:].strip()
    if not text:
        return False
    if text[0] in ("\"", "'"):
        return _matching_quote(text, 0) == len(text) - 1
    if _NUMERIC_LITERAL.fullmatch(text):
        return True
    if text[0] in "([{":
        return _matching_close(text, 0) == len(text) - 1
    first = _CODE_IDENT.match(text)
    if first is None:
        return False
    index = first.end()
    if index < len(text) and text[index] == "!":
        index += 1
    while index < len(text):
        char = text[index]
        if char in "([":
            end = _matching_close(text, index)
            if end == -1:
                return False
            index = end + 1
        elif char == "." or text.startswith("?.", index):
            index += 2 if text.startswith("?.", index) else 1
            nxt = _CODE_IDENT.match(text, index)
            if nxt is None:
                return False
            index = nxt.end()
            if index < len(text) and text[index] == "!":
                index += 1
        else:
            return False
    return True


def _is_code_operand(expr: str) -> bool:
    text = expr.strip()
    if not text:
        return False
    if _is_simple_operand(text):
        return True
    parts = _split_top_level(text, (" // ", " + ", " - ", " * ", " / ", " % ", " | ", " & "))
    return parts is not None and len(parts) > 1 and all(_is_simple_operand(part) for part in parts)


def _split_call_chain(text: str) -> list[tuple[str, str]] | None:
    segments: list[tuple[str, str]] = []
    index = 0
    length = len(text)
    while index < length:
        ident = _CALL_SEGMENT_IDENT.match(text, index)
        if ident is None:
            return None
        callee = ident.group(0)
        index = ident.end()
        if index >= length or text[index] != "(":
            return None
        close = _matching_close(text, index)
        if close == -1:
            return None
        segments.append((callee, text[index + 1:close]))
        index = close + 1
        if index < length:
            if text[index] != ".":
                return None
            index += 1
            if index >= length:
                return None
    return segments if segments else None


def _is_call_expr(text: str) -> bool:
    segments = _split_call_chain(text)
    if not segments:
        return False
    if len(segments) == 1:
        callee, args = segments[0]
        base = callee.rstrip("!").lower()
        if base in _RUNNER_BINARIES:
            return False
        if base in _TEST_WRAPPER_CALLEES:
            stripped_args = args.strip()
            quoted = _QUOTED_TITLE.match(stripped_args)
            if quoted is not None:
                title = next(group for group in quoted.groups() if group is not None).strip()
                return _quoted_title_assertion(title, preceded_by_cue=True)
            return bool(stripped_args) and not _is_run_status_clause(stripped_args) and bool(_domain_words(stripped_args))
        if base in _CODE_LITERAL_OR_GENERIC or base in _SHARED_FILLER:
            stripped_args = args.strip()
            if not stripped_args:
                return False
            if _is_code_assertion_expr(stripped_args):
                return True
            return base in _ASSERTION_CALLEES and _is_code_operand(stripped_args) and _has_code_identifier(stripped_args)
        if base in _ENV_NOUNS and not args.strip():
            return False
        return True
    first_base = segments[0][0].rstrip("!").lower()
    return first_base not in _RUNNER_BINARIES and any(
        _has_code_identifier(callee) or _has_code_identifier(args)
        for callee, args in segments
    )


def _is_code_assertion_expr(text: str) -> bool:
    expr = text.strip()
    if not expr:
        return False
    while len(expr) >= 2 and expr[0] == "(" and _matching_close(expr, 0) == len(expr) - 1:
        expr = expr[1:-1].strip()
    stripped = _ASSERT_PREFIX.sub("", expr, count=1).strip()
    if stripped != expr:
        return _is_code_assertion_expr(stripped)
    logical = _split_top_level(expr, (" and ", " or ", " && ", " || "), case_insensitive=True)
    if logical is not None and len(logical) > 1:
        return any(_is_code_assertion_expr(part) for part in logical) and all(
            _is_code_assertion_expr(part) or (_is_code_operand(part) and _has_code_identifier(part))
            for part in logical
        )
    comparison = _split_top_level(
        expr,
        ("===", "!==", "==", "!=", "<=", ">=", "=~", "~=", "<", ">"),
        skip_tokens=("->", "=>", "<-"),
    )
    if comparison is not None and len(comparison) > 1:
        return all(_is_code_operand(part) for part in comparison) and any(_has_code_identifier(part) for part in comparison)
    identity = _split_top_level(expr, (" is not ", " is "), case_insensitive=True)
    if identity is not None and len(identity) == 2:
        lhs, rhs = identity[0].strip(), identity[1].strip()
        return _is_code_operand(lhs) and _has_code_identifier(lhs) and rhs.lower() in _IDENTITY_SENTINELS
    membership = _split_top_level(expr, (" not in ", " in "), case_insensitive=True)
    if membership is not None and len(membership) == 2:
        lhs, rhs = membership[0].strip(), membership[1].strip()
        return (
            _is_code_operand(lhs)
            and _is_code_operand(rhs)
            and lhs.lower() not in _MEMBERSHIP_NON_CODE_LHS
            and rhs.lower() not in _MEMBERSHIP_NON_CODE_RHS
            and (_has_code_identifier(lhs) or _has_code_identifier(rhs))
        )
    return _is_call_expr(expr)


def _is_flag_only(text: str) -> bool:
    return _FLAG_ONLY.match(text) is not None and _SPACED_CMP_OP.search(text) is None


def _is_env_or_generic_phrase(text: str) -> bool:
    return _ENV_ONLY_PHRASE.match(text) is not None or not _domain_words(text)


def _has_domain_subject(subject: str) -> bool:
    if _domain_words(subject):
        return True
    return any(word in _DOMAIN_OVERLAP_NOUNS for word in _WORD_PART.findall(subject.lower()))


def _is_runner_command(text: str) -> bool:
    return _RUNNER_CMD.match(text) is not None


def _is_run_status_clause(text: str) -> bool:
    return _GENERIC_STATUS_CLAUSE.search(text) is not None or _SUBJECTLESS_STATUS_CLAUSE.search(text) is not None


def _strip_shared_refs(body: str, refs: list[re.Match[str]]) -> str:
    parts: list[str] = []
    cursor = 0
    for ref in refs:
        parts.append(_SHARED_REF_BRIDGE.sub("", body[cursor:ref.start()]))
        parts.append(" ")
        cursor = ref.end()
    parts.append(body[cursor:])
    return "".join(parts)


def _substantive_words(text: str) -> list[str]:
    split = _CAMEL_SPLIT.sub(r"\1 \2", text).lower()
    return [
        word for word in _WORD_PART.findall(split)
        if len(word) >= 2 and any(char.isalpha() for char in word) and word not in _SHARED_FILLER
    ]


def _domain_words(text: str) -> list[str]:
    return [word for word in _substantive_words(text) if word not in _ENV_NOUNS]


def _parse_with_raw_output(body: str) -> list[Token]:
    """CommonMark ends a list item at a fence line indented less than the item, dropping raw pasted output."""
    lines = body.splitlines(keepends=True)
    while True:
        tokens = _MARKDOWN.parse("".join(lines))
        cut = _cut_fence(tokens, _section(tokens), lines)
        if cut is None:
            return tokens
        short = [
            index for index in range(cut.first_cut_line, cut.closing_line + 1)
            if lines[index].strip() and len(lines[index]) - len(lines[index].lstrip(" ")) < len(cut.indent)
        ]
        if not short:
            return tokens
        for index in short:
            lines[index] = cut.indent + lines[index]


def _cut_fence(tokens: list[Token], section: range, lines: list[str]) -> _CutFence | None:
    for index in section:
        token = tokens[index]
        if token.type != "fence" or not _in_list_item(tokens, index):
            continue
        opener, last = token.map[0], token.map[1] - 1
        if last > opener and _closes(lines[last], token.markup):
            continue
        close = next((line for line in range(token.map[1], len(lines)) if _closes(lines[line], token.markup)), None)
        if close is None:
            continue
        return _CutFence(" " * lines[opener].index(token.markup), token.map[1], close)
    return None


def _in_list_item(tokens: list[Token], index: int) -> bool:
    depth = 0
    for token in reversed(tokens[:index]):
        depth += token.nesting
        if depth > 0:
            return token.type == "list_item_open"
    return False


def _closes(line: str, markup: str) -> bool:
    closer = _FENCE_CLOSE.match(line)
    return closer is not None and closer.group(1)[0] == markup[0] and len(closer.group(1)) >= len(markup)


def _section(tokens: list[Token]) -> range:
    level = None
    begin = len(tokens)
    for index, token in enumerate(tokens):
        if token.type != "heading_open" or token.level != 0:
            continue
        depth = int(token.tag[1])
        if level is not None and depth <= level:
            return range(begin, index)
        if level is None and tokens[index + 1].content.strip().lower() == _HEADING:
            level, begin = depth, index + 3
    return range(begin, len(tokens))


def _top_level_items(tokens: list[Token], section: range) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    start = None
    for index in section:
        token = tokens[index]
        if token.level != 1:
            continue
        if token.type == "list_item_open":
            start = index
        elif token.type == "list_item_close" and start is not None:
            spans.append((start, index))
            start = None
    return spans


def _leading_code(token: Token) -> Token | None:
    first = next((child for child in token.children or () if child.content.strip()), None)
    return first if first is not None and first.type == "code_inline" else None


def _inline_text(
    token: Token, kinds: tuple[str, ...] = ("text", "code_inline", "softbreak", "hardbreak")
) -> str:
    return "".join(
        "\n" if child.type in ("softbreak", "hardbreak") else child.content
        for child in token.children or ()
        if child.type in kinds
    )
