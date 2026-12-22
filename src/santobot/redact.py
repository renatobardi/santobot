"""Best-effort removal of secrets from text before it is stored, logged or shown.

Every pattern is written to run in linear time (no nested quantifiers, and a
look-behind that stops a match from being retried inside its own run), because
the input is arbitrary process output. When in doubt it redacts too much rather
than too little. ``redact`` is idempotent.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Any

REDACTED = "[REDACTED]"

_SENSITIVE_NAMES = (
    "password",
    "passwd",
    "secret",
    "token",
    "api_key",
    "apikey",
    "authorization",
    "cookie",
    "private_key",
    "access_key",
)


def _is_sensitive(name: str) -> bool:
    # "tokenizer"/"tokenize" are search-engine vocabulary, not credentials.
    lowered = name.lower().replace("-", "_").replace("tokeniz", "")
    return any(word in lowered for word in _SENSITIVE_NAMES)


# --- PEM private keys -------------------------------------------------------

_PEM_BEGIN = re.compile(r"-----BEGIN [A-Z0-9 ]{0,40}PRIVATE KEY[A-Z ]{0,10}-----")
_PEM_END = re.compile(r"-----END [A-Z0-9 ]{0,40}PRIVATE KEY[A-Z ]{0,10}-----")
# Key material after a BEGIN whose END was cut off: whole lines of base64 (real or
# JSON-escaped newlines) and armour headers.
_PEM_LINE = re.compile(
    r"(?:\r?\n|(?:\\r)?\\n)"
    r"(?:[A-Za-z0-9+/=]*(?![^\r\n\\\"'])|(?:Proc-Type|DEK-Info|Version|Comment):[^\r\n\\]*)"
)


def _redact_pem(text: str) -> str:
    # Two forward-only scans: a lazy ".*?END" regex is quadratic on many BEGINs.
    ends = _PEM_END.finditer(text)
    end = next(ends, None)
    out: list[str] = []
    done = 0
    for begin in _PEM_BEGIN.finditer(text):
        if begin.start() < done:
            continue
        while end is not None and end.start() < begin.end():
            end = next(ends, None)
        if end is not None:
            stop = end.end()
        else:
            stop = begin.end()
            while (line := _PEM_LINE.match(text, stop)) and line.end() > stop:
                stop = line.end()
        out += (text[done : begin.start()], REDACTED)
        done = stop
    out.append(text[done:])
    return "".join(out)


# --- URLs, headers and well-known token shapes ------------------------------

_URL_PASSWORD = re.compile(
    r"(?<![A-Za-z0-9+.-])([A-Za-z][A-Za-z0-9+.-]{0,30}://[^\s/:\"']*:)[^\s/\"'?#]+@"
)
_AUTH_HEADER = re.compile(
    r"(?i)(authorization(?:\\?[\"'])?[ \t]*[:=][ \t]*(?:\\?[\"'])?(?:bearer|basic|token|apikey)"
    r"[ \t]+)(?!\[REDACTED\])[^\s\"',\\]+"
)
_BEARER = re.compile(r"(?<![A-Za-z0-9])((?i:bearer)[ \t]+)([A-Za-z0-9._~+/=-]{8,})")
_PLAIN_WORD = re.compile(r"[A-Za-z][a-z]*(?:-[a-z]+)*\.?")

_TOKEN_SHAPES = re.compile(
    r"(?<![A-Za-z0-9])(?:"
    r"(?:AKIA|ASIA)[0-9A-Z]{16}(?![0-9A-Z])"
    r"|gh[pousr]_[A-Za-z0-9]{16,}"
    r"|github_pat_[A-Za-z0-9_]{22,}"
    r"|xox[abprs]-[A-Za-z0-9-]{10,}"
    r"|AIza[0-9A-Za-z_-]{30,}"
    r")"
)
_JWT = re.compile(r"(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]*\.eyJ[A-Za-z0-9_-]*\.[A-Za-z0-9_-]*")
_SK_KEY = re.compile(r"(?<![A-Za-z0-9_-])sk-[A-Za-z0-9_-]{16,}")


def _bearer(match: re.Match[str]) -> str:
    token = match[2]
    # "Bearer authentication" is prose.
    if len(token) < 20 and _PLAIN_WORD.fullmatch(token):
        return match[0]
    trailing = "." if token.endswith(".") else ""
    return match[1] + REDACTED + trailing


def _sk_key(match: re.Match[str]) -> str:
    # Real keys mix case or digits; "sk-some-css-class" does not.
    body = match[0][3:]
    return REDACTED if any(c.isdigit() or c.isupper() for c in body) else match[0]


# --- KEY=value assignments --------------------------------------------------

_ASSIGNMENT = re.compile(
    r"(?<![A-Za-z0-9_.-])([A-Za-z0-9_.-]+)((?:\\?[\"'])?[ \t]*(?:=>|:=|=(?!=)|:(?![:=]))[ \t]*)"
)
_ESCAPED_QUOTED = re.compile(r"\\([\"'])([^\\\"'\r\n]*)(\\\1)?")
# The closing quote is optional so that a value cut off mid-way is still hidden.
_QUOTED = {q: re.compile(rf"{q}([^{q}\\\r\n]*(?:\\.[^{q}\\\r\n]*)*\\?)({q})?") for q in ('"', "'")}
_BARE = re.compile(r"[^\s\"'`&;,]+")
_LINE_BARE = re.compile(r"\S+")  # env files: the value may contain ; , &
_COOKIE_BARE = re.compile(r"[^\r\n\"']+")
_LINE_PREFIX = re.compile(r"[ \t]*(?:export[ \t]+)?")
_FILE_NAME = re.compile(r"(?i)\.(?:py|pyi|js|jsx|ts|tsx|json|md|txt|ya?ml|toml|go|rs|java|sql)$")
_CLOSERS = ")]}>."
_END = r"(?![^\s\"'`&;,])"
# Values that are code or placeholders rather than secrets. Matched in place, with
# every repetition bounded, so that skipping one never rescans a long line.
_HARMLESS = re.compile(
    r"(?:(?i:true|false|null|none|nil|bearer|basic|token|str|int|bytes|bool|string)"
    r"|[\[{(]{0,20}|\$\{?[A-Za-z_]\w{0,80}\}?|\[REDACTED)"
    rf"[)\]}}>.]{{0,20}}{_END}"
    r"|(?:Optional|Union)\["
    # get_token(), input("...  and  os.environ['X'], config.get(key)
    rf"|[A-Za-z_][A-Za-z_.]{{0,80}}(?:\(\)|[(\[]{_END})"
    r"|[A-Za-z]{0,40}[_.][A-Za-z_.]{0,80}[(\[]"
)
_HEADER_DONE = re.compile(r"(?i)(?:bearer|basic|token|apikey) \[REDACTED\]")
_COUNTER = re.compile(r"(?i)tokens|token_(?:count|limit|budget)|(?:max|num)_?token")


def _value_span(text: str, match: re.Match[str]) -> tuple[int, int] | None:
    """Where the secret value of a sensitive assignment starts and ends."""
    key, separator, pos = match[1], match[2], match.end()
    if quoted := _ESCAPED_QUOTED.match(text, pos):
        start, end = quoted.span(2)
    elif pos < len(text) and text[pos] in _QUOTED:
        found = _QUOTED[text[pos]].match(text, pos)
        assert found is not None  # it starts with that quote
        start, end = found.span(1)
    else:
        if _HARMLESS.match(text, pos):
            return None
        pattern = _BARE
        if "cookie" in key.lower() and ":" in separator:
            pattern = _COOKIE_BARE
        elif "=" in separator:
            # Bounded look-back: a full one per match is quadratic on long lines.
            floor = max(0, match.start() - 80)
            newline = text.rfind("\n", floor, match.start())
            line_start = newline + 1 if newline >= 0 else floor
            at_line_start = newline >= 0 or floor == 0
            if at_line_start and _LINE_PREFIX.fullmatch(text, line_start, match.start()):
                pattern = _LINE_BARE
        bare = pattern.match(text, pos)
        if bare is None:
            return None
        value = bare[0].rstrip(_CLOSERS)
        if not value:
            return None
        if _COUNTER.search(key) and value.isdigit():
            return None
        return pos, pos + len(value)
    value = text[start:end]
    if not value or value == REDACTED or _HEADER_DONE.fullmatch(value):
        return None
    return start, end


def _redact_assignments(text: str) -> str:
    out: list[str] = []
    done = 0
    for match in _ASSIGNMENT.finditer(text):
        key = match[1]
        if match.start() < done or not _is_sensitive(key) or _FILE_NAME.search(key):
            continue
        span = _value_span(text, match)
        if span is None:
            continue
        out += (text[done : span[0]], REDACTED)
        done = span[1]
    out.append(text[done:])
    return "".join(out)


# --- public API -------------------------------------------------------------


def redact(text: str, secrets: Iterable[str] = ()) -> str:
    for secret in sorted({s for s in secrets if s}, key=len, reverse=True):
        # Never look inside an existing placeholder, or a short secret would mangle it.
        parts = [text] if REDACTED in secret else text.split(REDACTED)
        text = REDACTED.join(part.replace(secret, REDACTED) for part in parts)
    text = _redact_pem(text)
    text = _URL_PASSWORD.sub(rf"\1{REDACTED}@", text)
    text = _AUTH_HEADER.sub(rf"\1{REDACTED}", text)
    text = _BEARER.sub(_bearer, text)
    text = _TOKEN_SHAPES.sub(REDACTED, text)
    text = _JWT.sub(REDACTED, text)
    text = _SK_KEY.sub(_sk_key, text)
    return _redact_assignments(text)


def redact_obj(obj: Any, secrets: Iterable[str] = ()) -> Any:
    """Redacted deep copy of dicts, lists, tuples and strings; keys are kept as they are."""
    known = tuple(secrets)

    def walk(value: Any, sensitive: bool) -> Any:
        if isinstance(value, str):
            return REDACTED if sensitive else redact(value, known)
        if isinstance(value, dict):
            # {"name": "API_TOKEN", "value": ...}: the name is what says it is a secret.
            name = value.get("name")
            named = isinstance(name, str) and _is_sensitive(name)
            return {
                k: walk(
                    v,
                    sensitive
                    or (named and k == "value")
                    or (isinstance(k, str) and _is_sensitive(k)),
                )
                for k, v in value.items()
            }
        if isinstance(value, list | tuple):
            items = [walk(item, sensitive) for item in value]
            return items if isinstance(value, list) else tuple(items)
        return value

    return walk(obj, False)
