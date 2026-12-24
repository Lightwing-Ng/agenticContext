"""Measure color transmission and fine detail on a painted glass surface.

Code version: v1.0.1-codex.0
"""

from __future__ import annotations

from io import BytesIO
from statistics import median

from PIL import Image
from playwright.sync_api import Locator, Page


STRIPED_BACKGROUND = (
    "repeating-linear-gradient(90deg, black 0 4px, transparent 4px 8px), "
    "linear-gradient(90deg, red 50%, blue 50%)"
)


def _contrast(png: bytes) -> tuple[float, float]:
    """Measure signed color and four-pixel stripe contrast away from edges."""
    image = Image.open(BytesIO(png)).convert("RGB")
    width, height = image.size
    margin = min(20, width // 8)
    inset = min(5, height // 5)
    colors = []
    stripes = []
    for x in range(margin, width - margin - 4):
        if abs(x - width / 2) < margin:
            continue
        for y in range(inset, height - inset):
            red, _, blue = image.getpixel((x, y))
            other_red, _, other_blue = image.getpixel((x + 4, y))
            colors.append(red - blue if x < width / 2 else blue - red)
            stripes.append(abs((red - blue) - (other_red - other_blue)))
    return sum(colors) / len(colors), median(stripes)


def assert_frosted_glass(
    page: Page, surface: Locator, clip: dict | None = None, *,
    pattern: Locator | None = None, pseudo_selector: str | None = None,
) -> None:
    """Place STRIPED_BACKGROUND behind the visible clip before calling this check."""
    clip = clip or surface.bounding_box()
    assert clip
    color, detail = _contrast(page.screenshot(clip=clip, scale="css"))
    if pattern:
        pattern.evaluate("(node, bg) => node.style.backgroundImage = bg", STRIPED_BACKGROUND.replace("90deg", "270deg"))
        reversed_color, _ = _contrast(page.screenshot(clip=clip, scale="css"))
        assert reversed_color < -10, (color, reversed_color)
        pattern.evaluate("(node, bg) => node.style.backgroundImage = bg", STRIPED_BACKGROUND)
    if pseudo_selector:
        style = pseudo_selector + " {backdrop-filter:none!important; -webkit-backdrop-filter:none!important}"
        _, sharp = _contrast(page.screenshot(clip=clip, scale="css", style=style))
    else:
        original = surface.evaluate("""node => {
            const original = node.getAttribute('style');
            node.style.setProperty('transition', 'none', 'important');
            node.style.setProperty('backdrop-filter', 'none', 'important');
            node.style.setProperty('-webkit-backdrop-filter', 'none', 'important');
            return original;
        }""")
        try:
            _, sharp = _contrast(page.screenshot(clip=clip, scale="css"))
        finally:
            surface.evaluate("""(node, original) => {
                if (original === null) node.removeAttribute('style');
                else node.setAttribute('style', original);
            }""", original)
    metrics = {"transmitted": color, "blurred": detail, "unblurred": sharp}
    assert sharp > 20, metrics
    assert color > 10, metrics
    assert detail < sharp / 4, metrics
