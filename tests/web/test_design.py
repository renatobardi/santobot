"""The stylesheet keeps to the design tokens (docs/design/README.md)."""

from __future__ import annotations

import math
import re
from pathlib import Path

import pytest

WEB = Path(__file__).parent.parent.parent / "src" / "santobot" / "web"
CSS = (WEB / "static" / "app.css").read_text(encoding="utf-8")
TEMPLATES = "\n".join(path.read_text(encoding="utf-8") for path in (WEB / "templates").iterdir())

# Declarations outside comments: (property, value).
_BARE = re.sub(r"/\*.*?\*/", "", CSS, flags=re.DOTALL)
DECLARATIONS = re.findall(r"([\w-]+)\s*:\s*([^;{}]+);", _BARE)
OLD_NAMES = (
    "bg",
    "surface",
    "sunken",
    "text",
    "line",
    "on-accent",
    "accent-soft",
    "danger",
    "warn",
)


def values(prop: str) -> list[str]:
    return [value.strip() for name, value in DECLARATIONS if name == prop]


def test_only_the_logo_has_a_hex_colour() -> None:
    hexes = [
        (name, value) for name, value in DECLARATIONS if re.search(r"#[0-9a-fA-F]{3,8}\b", value)
    ]
    assert {name for name, _ in hexes} <= {"--sakura-petal", "--sakura-ink"}


def test_colours_are_only_written_in_tokens() -> None:
    written = [
        (name, value)
        for name, value in DECLARATIONS
        if re.search(r"\b(oklch|rgb|rgba|hsl)\(", value) and not name.startswith("--")
    ]
    assert written == []


def test_every_variable_used_is_declared() -> None:
    declared = {name for name, _ in DECLARATIONS if name.startswith("--")}
    used = set(re.findall(r"var\((--[\w-]+)", _BARE))
    assert used - declared == set()


def test_the_old_variables_are_gone() -> None:
    for name in OLD_NAMES:
        assert re.search(rf"--{name}\b(?!-)", _BARE) is None, name
    assert re.search(r"var\(--", TEMPLATES) is None  # templates carry no styles at all


def test_sizes_radii_and_fonts_come_from_tokens() -> None:
    for value in values("font-size"):
        assert re.fullmatch(r"var\(--text-[\w-]+\)|inherit", value), value
    for value in values("border-radius"):
        assert re.fullmatch(r"(var\(--radius[\w-]*\)|0|50%)( (var\(--radius[\w-]*\)|0))*", value), (
            value
        )
    for value in values("font-family"):
        if value == '"Inter Variable"':  # the @font-face that defines it
            continue
        assert re.fullmatch(r"var\(--font-[\w-]+\)|inherit", value), value
    assert values("font") in ([], ["inherit"])


def test_dark_theme_follows_the_system_and_names_its_scheme() -> None:
    assert ".dark" not in _BARE
    dark = _BARE.split("@media (prefers-color-scheme: dark)")[1]
    assert "color-scheme: dark" in dark and "scrollbar-color" in dark
    assert "color-scheme: light" in _BARE.split("@media")[0]


def test_inter_is_served_from_here() -> None:
    face = re.search(r"@font-face\s*{[^}]*}", _BARE)
    assert face is not None
    assert 'url("/static/vendor/InterVariable.woff2")' in face.group()
    assert "font-display: swap" in face.group()
    assert re.search(r"url\(\s*[\"']?(https?:)?//", _BARE) is None


# --- contrast ---------------------------------------------------------------------------------


def tokens(theme: str) -> dict[str, str]:
    light, _, dark = _BARE.partition("@media (prefers-color-scheme: dark)")
    found = dict(re.findall(r"(--[\w-]+)\s*:\s*([^;]+);", light.split(":root {")[1].split("}")[0]))
    if theme == "dark":
        found |= dict(re.findall(r"(--[\w-]+)\s*:\s*([^;]+);", dark.split("}")[0]))
    return found


def srgb(colour: str) -> tuple[float, float, float, float]:
    """(r, g, b, alpha) of an `oklch(L C H [/ A%])` value, each 0..1."""
    match = re.fullmatch(r"oklch\(([\d.]+) ([\d.]+) ([\d.]+)(?: / ([\d.]+)%)?\)", colour.strip())
    assert match, colour
    lightness, chroma, hue = (float(match[i]) for i in (1, 2, 3))
    a, b = chroma * math.cos(math.radians(hue)), chroma * math.sin(math.radians(hue))
    long = (lightness + 0.3963377774 * a + 0.2158037573 * b) ** 3
    medium = (lightness - 0.1055613458 * a - 0.0638541728 * b) ** 3
    short = (lightness - 0.0894841775 * a - 1.2914855480 * b) ** 3
    linear = (
        4.0767416621 * long - 3.3077115913 * medium + 0.2309699292 * short,
        -1.2684380046 * long + 2.6097574011 * medium - 0.3413193965 * short,
        -0.0041960863 * long - 0.7034186147 * medium + 1.7076147010 * short,
    )
    red, green, blue = (
        min(1.0, max(0.0, 12.92 * c if c <= 0.0031308 else 1.055 * c ** (1 / 2.4) - 0.055))
        for c in linear
    )
    return red, green, blue, float(match[4]) / 100 if match[4] else 1.0


def over(top: tuple[float, ...], alpha: float, under: tuple[float, ...]) -> tuple[float, ...]:
    return tuple(t * alpha + u * (1 - alpha) for t, u in zip(top[:3], under[:3], strict=True))


def luminance(colour: tuple[float, ...]) -> float:
    linear = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in colour[:3]]
    return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]


def contrast(one: tuple[float, ...], other: tuple[float, ...]) -> float:
    lighter, darker = sorted((luminance(one), luminance(other)), reverse=True)
    return (lighter + 0.05) / (darker + 0.05)


def test_contrast_helper_knows_black_on_white() -> None:
    assert contrast(srgb("oklch(0 0 0)"), srgb("oklch(1 0 0)")) == pytest.approx(21, abs=0.1)


@pytest.mark.parametrize("theme", ["light", "dark"])
@pytest.mark.parametrize("surface", ["--background", "--card"])
def test_text_meets_aa(theme: str, surface: str) -> None:
    """WCAG AA (4.5:1) for body text, muted text and every state tag, on both surfaces."""
    t = tokens(theme)
    under = srgb(t[surface])
    for name in ("--foreground", "--muted-foreground"):
        assert contrast(srgb(t[name]), under) >= 4.5, name
    for state in ("warn", "ok"):
        soft = srgb(t[f"--status-{state}-soft"])
        assert contrast(srgb(t[f"--status-{state}"]), soft) >= 4.5, state
    # Destructive is tinted: its own colour at --destructive-tint over the surface.
    tint = float(t["--destructive-tint"].rstrip("%")) / 100
    text = srgb(t["--destructive-foreground"])
    assert contrast(text, over(srgb(t["--destructive"]), tint, under)) >= 4.5
    assert contrast(srgb(t["--primary-foreground"]), srgb(t["--primary"])) >= 4.5


def test_theme_colour_of_the_pages_is_the_background_token() -> None:
    """The <meta name="theme-color"> values in base.html, which cannot read CSS variables."""
    for theme, written in (("light", "#ffffff"), ("dark", "#0c0a09")):
        red, green, blue, _ = srgb(tokens(theme)["--background"])
        assert (
            "#{:02x}{:02x}{:02x}".format(*(round(c * 255) for c in (red, green, blue))) == written
        )
        assert f'content="{written}"' in TEMPLATES


def test_the_sakura_colours_stay_in_the_logo() -> None:
    uses = [
        name for name, value in DECLARATIONS if "--sakura" in value and not name.startswith("--")
    ]
    rules = re.findall(r"([^{}]+){[^{}]*var\(--sakura[^{}]*}", _BARE)
    assert uses and all(rule.strip().startswith(".sakura") for rule in rules)


def test_a_list_that_scrolls_says_so() -> None:
    """A capped list hints at the rows beyond its edge, instead of just cutting one in half."""
    [rule] = re.findall(r"\.rows\.compact\s*\{([^}]*)\}", _BARE)
    assert "max-height" in rule and "overflow" in rule
    layers = re.search(r"background\s*:([^;]+);", rule)
    assert layers is not None
    # Covers that move with the content hide the edge shadows once there is nothing more.
    assert layers.group(1).count(" local") == 2 and layers.group(1).count(" scroll") == 2
