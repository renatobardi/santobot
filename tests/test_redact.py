from __future__ import annotations

import random
import time

import pytest

from santobot.redact import REDACTED, redact, redact_obj, redact_url

R = REDACTED
# Fake values assembled at runtime so that secret scanners do not flag this file.
GH = "ghp_" + "a1B2c3D4" * 5
PAT = "github_pat_" + "11ABCDEFG0" * 6
AWS = "AKIA" + "ABCDEFGH12345678"
ASIA = "ASIA" + "ABCDEFGH12345678"
SLACK = "xoxb-" + "1234567890-abcdefghij"
OPENAI = "sk-proj-" + "Ab3_" * 10
ANTHROPIC = "sk-ant-api03-" + "Zz9-" * 10
GOOGLE = "AIza" + "Sy0123456789abcdefghijklmnopqrstu"
JWT = "eyJhbGciOiJIUzI1NiJ9" + ".eyJzdWIiOiIxMjMifQ." + "c2lnbmF0dXJl_-9"


@pytest.mark.parametrize(
    "token",
    [GH, "gho_" + GH[4:], "ghs_" + GH[4:], PAT, AWS, ASIA, SLACK, OPENAI, ANTHROPIC, GOOGLE, JWT],
)
def test_known_token_shapes(token: str) -> None:
    assert redact(f"before {token} after") == f"before {R} after"
    assert redact(f"({token}).") == f"({R})."


def test_literal_secrets_longest_first_and_empty_ignored() -> None:
    out = redact("x hunter2-extended y hunter2", ["hunter2", "", "hunter2-extended"])
    assert out == f"x {R} y {R}"


def test_literal_secret_overlapping_placeholder_stays_idempotent() -> None:
    once = redact("ACT now", ["ACT"])
    assert once == f"{R} now"
    assert redact(once, ["ACT"]) == once


PEM_BODY = "MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSj\nAgEAAoIBAQC7"


@pytest.mark.parametrize(
    "label", ["PRIVATE KEY", "RSA PRIVATE KEY", "OPENSSH PRIVATE KEY", "PGP PRIVATE KEY BLOCK"]
)
def test_pem_private_key_block(label: str) -> None:
    pem = f"-----BEGIN {label}-----\n{PEM_BODY}\n-----END {label}-----"
    assert redact(f"key:\n{pem}\ndone") == f"key:\n{R}\ndone"


def test_truncated_pem_is_redacted_but_following_prose_kept() -> None:
    out = redact(f"-----BEGIN PRIVATE KEY-----\n{PEM_BODY}\nthen some words")
    assert out == f"{R}\nthen some words"


def test_json_escaped_pem() -> None:
    pem = "-----BEGIN PRIVATE KEY-----\\nMIIEvQIBADANBgkqhkiG\\n-----END PRIVATE KEY-----"
    assert redact(f'"k": "{pem}\\n"') == f'"k": "{R}\\n"'


def test_public_certificate_is_kept() -> None:
    cert = "-----BEGIN CERTIFICATE-----\nMIIB\n-----END CERTIFICATE-----"
    assert redact(cert) == cert


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Authorization: Bearer abc.def-123", f"Authorization: Bearer {R}"),
        ("authorization: basic dXNlcjpwYXNz", f"authorization: basic {R}"),
        ('{"Authorization": "Bearer zzz"}', f'{{"Authorization": "Bearer {R}"}}'),
        ("Authorization: rawvalue123", f"Authorization: {R}"),
        ("curl -H 'Bearer abc123def456' x", f"curl -H 'Bearer {R}' x"),
        ("got Bearer abcdefghijklmnopqrstuvwx.", f"got Bearer {R}."),
    ],
)
def test_authorization_headers(raw: str, expected: str) -> None:
    assert redact(raw) == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("PASSWORD=hunter2", f"PASSWORD={R}"),
        ("export FOO_TOKEN=abc123", f"export FOO_TOKEN={R}"),
        ("DB_PASSWORD=p;a,s&s!", f"DB_PASSWORD={R}"),
        ('API_KEY="has spaces in it"', f'API_KEY="{R}"'),
        ("client_secret: 'q w e'", f"client_secret: '{R}'"),
        ('{"apiKey": "abc", "name": "bob"}', f'{{"apiKey": "{R}", "name": "bob"}}'),
        ('{"token": "a\\"b", "n": 1}', f'{{"token": "{R}", "n": 1}}'),
        ('{\\"password\\": \\"pw\\"}', f'{{\\"password\\": \\"{R}\\"}}'),
        ("password: s3cr3t", f"password: {R}"),
        ("aws_secret_access_key = wJalrXUtnFEMI/K7MDENG", f"aws_secret_access_key = {R}"),
        ("x-api-key: abc123", f"x-api-key: {R}"),
        ("GET /cb?access_token=abc123&state=1", f"GET /cb?access_token={R}&state=1"),
        ("f(token=abc123)", f"f(token={R})"),
        ("{secret: abc123}", f"{{secret: {R}}}"),
        ("Cookie: sid=abc; theme=dark", f"Cookie: {R}"),
        ("curl -H 'Set-Cookie: a=1; b=2' url", f"curl -H 'Set-Cookie: {R}' url"),
        ("spring.datasource.password=abc", f"spring.datasource.password={R}"),
        ('$env:API_TOKEN = "abc"', f'$env:API_TOKEN = "{R}"'),
        ('password="unterminated value\nnext', f'password="{R}\nnext'),
        ("token=12345678901234567890", f"token={R}"),
        ("password=1234", f"password={R}"),
    ],
)
def test_sensitive_assignments(raw: str, expected: str) -> None:
    assert redact(raw) == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("postgres://bob:pa55@db:5432/x", f"postgres://bob:{R}@db:5432/x"),
        ("https://me@corp.com:p@ss@host/y", f"https://me@corp.com:{R}@host/y"),
        ("redis://:pw@localhost", f"redis://:{R}@localhost"),
    ],
)
def test_url_credentials(raw: str, expected: str) -> None:
    assert redact(raw) == expected


@pytest.mark.parametrize(
    "text",
    [
        "The quick brown fox jumps over the lazy dog.",
        "the bearer of bad news uses Bearer authentication",
        "commit 91a1e91 3f786850e387550fdab836ed7e6dc881de23001b",
        "id 550e8400-e29b-41d4-a716-446655440000",
        "/Users/x/Projects/token-bucket/src/secrets_manager.py",
        "src/token_store.py:12: error: bad",
        "tests/test_password.py::test_reset",
        "https://example.com:8080/path?q=1 and git@github.com:org/repo.git",
        "def login(user: str, password: str) -> None:",
        "api_key: str | None = None",
        "token = get_token()",
        "password = os.environ['PW']",
        "if token == expected: pass",
        "export TOKEN=$GITHUB_TOKEN",
        "password=${DB_PASSWORD}",
        '{"input_tokens": 1200, "max_tokens": 4096}',
        "tokenize='unicode61 remove_diacritics 2'",
        "secret = None",
        "task-1234567890abcdefgh disk-usage-report-2026-12-21",
        "sk-some-very-long-css-class-name",
        "reunião às 10h — ação concluída ✓",
        "-----BEGIN and -----END markers",
    ],
)
def test_ordinary_text_is_not_mangled(text: str) -> None:
    assert redact(text) == text


FRAGMENTS = [
    "password", "token", "secret", "Cookie", "Authorization", "Bearer ", "Basic ", "=", ":",
    " ", '"', "'", "\\", "\n", "://", "@", "[", "]", "{", "}", ",", ";", "&", "abc123",
    "REDACTED", R, "-----BEGIN PRIVATE KEY-----", "-----END PRIVATE KEY-----", GH, "eyJ", ".",
    "sk-", "AKIA", "export ", "(", ")", "$", "\x00", "\ud800",
    "|", ">-", "\n  ", "- ", "curl ", "-u ", "u:pw", "login u password ", "--password ", "_KEY",
    '"auth"', "$X",
]  # fmt: skip


def test_idempotent_and_never_raises_on_random_input() -> None:
    rng = random.Random(1234)  # noqa: S311 - reproducible fuzzing, not cryptography
    for _ in range(4000):
        text = "".join(rng.choice(FRAGMENTS) for _ in range(rng.randint(1, 14)))
        once = redact(text, ["abc", "D"])
        assert redact(once, ["abc", "D"]) == once, repr(text)


@pytest.mark.parametrize(
    "unit",
    [
        "a", " ", "password", "password=", "password='", 'token: "\\', "a://a:", "a://", "x://@",
        "eyJ", "eyJ-", "eyJa.", "sk-", "Bearer ", "Authorization:", "-----BEGIN PRIVATE KEY-----\n",
        "-----BEGIN PRIVATE KEY-----\nabc\n", "a=", "a:", "secret" + " " * 100, "\\\"", "Cookie: ",
        "password: |\n", "password: |\n  a\n", "password: |\n\n", "curl ", "curl -u ", "curl -u a:",
        "curl -u 'a", "login ", "login a password ", "--password ", "--a-", '"auth":', "_KEY=",
        "npm_",
    ],
)  # fmt: skip
def test_large_input_is_fast(unit: str) -> None:
    text = (unit * (1_000_000 // len(unit) + 1))[:1_000_000]
    start = time.perf_counter()
    redact(text)
    assert time.perf_counter() - start < 2.0


def test_redact_obj_deep_copies_and_redacts() -> None:
    original = {
        "cmd": f"echo {GH}",
        "list": ["PASSWORD=x", ("tok", 3, None, True)],
        "Authorization": "abc",
        "nested": {"private_key": "k", "cookies": ["a", {"v": "b"}], "input_tokens": 12},
        "mine": "zzz-secret",
    }
    out = redact_obj(original, ["zzz-secret"])
    assert out == {
        "cmd": f"echo {R}",
        "list": [f"PASSWORD={R}", ("tok", 3, None, True)],
        "Authorization": R,
        "nested": {"private_key": R, "cookies": [R, {"v": R}], "input_tokens": 12},
        "mine": R,
    }
    assert original["Authorization"] == "abc"
    assert original["list"] == ["PASSWORD=x", ("tok", 3, None, True)]
    assert redact_obj(out, ["zzz-secret"]) == out


def test_redact_obj_leaves_keys_untouched() -> None:
    assert redact_obj({GH: "v"}) == {GH: "v"}


def test_secrets_iterable_may_be_a_generator() -> None:
    assert redact_obj(["qq1", "qq1"], (s for s in ["qq1"])) == [R, R]


@pytest.mark.parametrize(
    "unit",
    [
        "=>a-----BEGIN PRIVATE KEY-----password",
        "token=x.y(",
        "token=Optional[",
        "a.password=a_b[x,",
    ],
)
def test_adversarial_input_without_newlines_is_linear(unit: str) -> None:
    text = (unit * (1_000_000 // len(unit) + 1))[:1_000_000]
    start = time.perf_counter()
    redact(text)
    assert time.perf_counter() - start < 2.0


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("password=Ab(cd", f"password={R}"),
        ("password=Xy[9z", f"password={R}"),
        ("TOKEN := abc123", f"TOKEN := {R}"),
    ],
)
def test_values_that_only_resemble_code(raw: str, expected: str) -> None:
    assert redact(raw) == expected


@pytest.mark.parametrize(
    "text", ["token=..", "(token := get_token())", 'password = input("x")', "token = getpass()"]
)
def test_more_code_is_not_mangled(text: str) -> None:
    assert redact(text) == text


def test_redact_obj_name_value_pairs() -> None:
    # The shape MCP server environments take in ACP `session/new`.
    env = [{"name": "API_TOKEN", "value": "abc"}, {"name": "HOME", "value": "/h"}]
    assert redact_obj(env) == [
        {"name": "API_TOKEN", "value": R},
        {"name": "HOME", "value": "/h"},
    ]


A = "abcdEFGH0123" * 4


@pytest.mark.parametrize(
    "token",
    ["sk_live_" + A, "sk_test_" + A, "rk_live_" + A, "rk_test_" + A, "glpat-" + A[:20]]
    + ["npm_" + A[:36], "hf_" + A[:34]]
    + [f"xox{c}-" + A for c in "abprs"]
    + [f"gh{c}_" + A for c in "pousr"],
)
def test_more_token_shapes(token: str) -> None:
    assert redact(f"before {token} after") == f"before {R} after"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("DB_PASS=hunter2", f"DB_PASS={R}"),
        ("export MYSQL_PWD=hunter2", f"export MYSQL_PWD={R}"),
        ("ROOTPASSWD=hunter2", f"ROOTPASSWD={R}"),
        ("ENCRYPTION_KEY=abc123", f"ENCRYPTION_KEY={R}"),
        ('"signing_key": "abc123"', f'"signing_key": "{R}"'),
        ("machine h login u password x1", f"machine h login u password {R}"),
        ("machine h\n  login u\n  password x1\n", f"machine h\n  login u\n  password {R}\n"),
        ('{"auths": {"r.io": {"auth": "dTpw"}}}', f'{{"auths": {{"r.io": {{"auth": "{R}"}}}}}}'),
        ("curl -u bob:pw1 https://h", f"curl -u bob:{R} https://h"),
        ("curl -sSu bob:pw1 https://h", f"curl -sSu bob:{R} https://h"),
        ("curl -ubob:pw1 https://h", f"curl -ubob:{R} https://h"),
        ("curl -u 'bob:p w' https://h", f"curl -u 'bob:{R}' https://h"),
        ('curl x --user "bob:p w"', f'curl x --user "bob:{R}"'),
        ("curl --user=bob:pw1 x", f"curl --user=bob:{R} x"),
        ("curl --proxy-user bob:pw1 x", f"curl --proxy-user bob:{R} x"),
        ("curl x \\\n  -u bob:pw1", f"curl x \\\n  -u bob:{R}"),
        ("tool --password hunter2 run", f"tool --password {R} run"),
        ("tool --password=hunter2 run", f"tool --password={R} run"),
        ("tool --db-password 'a b' run", f"tool --db-password '{R}' run"),
        ("password: |\n  one\n  two\nuser: bob", f"password: |\n  {R}\nuser: bob"),
        ("- token: >-\n    one\n\n    two\n  b: c", f"- token: >-\n    {R}\n  b: c"),
        ("secret: |2-  # note\r\n  one\r\nb: c", f"secret: |2-  # note\r\n  {R}\r\nb: c"),
    ],
)
def test_review_gaps(raw: str, expected: str) -> None:
    assert redact(raw) == expected
    assert redact(expected) == expected


@pytest.mark.parametrize(
    "text",
    [
        "PUBLIC_KEY=abc",
        "primary_key: id",
        "sort_key = name",
        "docker run -u 1000:1000 img",
        "curl -u bob https://h",
        'curl -u "$U:$P" https://h',
        "curl -o out.txt https://h:80/x",
        "docker login --password-stdin",
        "tool --password $PW",
        "auth: oauth2",
        "npm_config_registry hf_transfer",
        "password: |\nuser: bob",
        "PWD=/home/bob",
    ],
)
def test_review_gaps_leave_ordinary_text(text: str) -> None:
    assert redact(text) == text


def test_redact_obj_docker_auth() -> None:
    obj = {"auths": {"r.io": {"auth": "dTpw"}}, "auth": {"type": "basic"}}
    assert redact_obj(obj) == {"auths": {"r.io": {"auth": R}}, "auth": {"type": "basic"}}


# --- addresses: by the name of the parameter, never by what it holds ------------------------


@pytest.mark.parametrize(
    ("url", "shown"),
    [
        ("https://ann:pw@a.example:8443/x?q=1", "https://a.example:8443/x?q=1"),
        (
            "https://a.example/cb?code_id=7&access_token=abc&q=two+words#id_token=xyz&state=1",
            "https://a.example/cb?code_id=7&access_token=[REDACTED]&q=two+words"
            "#id_token=[REDACTED]&state=1",
        ),
        ("https://a.example/?Password=x;api-key=y", None),
        ("https://a.example/?pass%77ord=x&client_secret=y", None),
        ("https://a.example/#/reset?token=abc", "https://a.example/#/reset?token=[REDACTED]"),
        ("https://a.example/token=in/path?q=password", None),
        ("https://a.example/?token=&flag", "https://a.example/?token=&flag"),
        ("about:blank", "about:blank"),
        ("http://[::1]:3000/?secret=1", "http://[::1]:3000/?secret=[REDACTED]"),
    ],
)
def test_redact_url(url: str, shown: str | None) -> None:
    hidden = {
        "https://a.example/?Password=x;api-key=y": (
            "https://a.example/?Password=[REDACTED];api-key=[REDACTED]"
        ),
        "https://a.example/?pass%77ord=x&client_secret=y": (
            "https://a.example/?pass%77ord=[REDACTED]&client_secret=[REDACTED]"
        ),
        "https://a.example/token=in/path?q=password": url,
    }
    assert redact_url(url) == (hidden[url] if shown is None else shown)


@pytest.mark.parametrize(
    "name",
    [
        "pw",
        "PWD",
        "pass",
        "passcode",
        "pin",
        "otp",
        "sid",
        "sig",
        "signature",
        "jsessionid",
        "code",
    ],
)
def test_redact_url_knows_the_short_names_of_credentials(name: str) -> None:
    assert redact_url(f"https://a.example/x?{name}=1&q=2#{name}=3") == (
        f"https://a.example/x?{name}={R}&q=2#{name}={R}"
    )


@pytest.mark.parametrize("name", ["zipcode", "design", "pine", "compass", "encode"])
def test_redact_url_takes_short_names_whole(name: str) -> None:
    url = f"https://a.example/?{name}=1"
    assert redact_url(url) == url
