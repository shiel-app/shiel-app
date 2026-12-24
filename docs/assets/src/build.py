#!/usr/bin/env python3
"""Build the README and org profile images from the sources in this folder.

    python3 docs/assets/src/build.py            every image
    python3 docs/assets/src/build.py modes      only the images whose name starts with "modes"
    python3 docs/assets/src/build.py --screenshots DIR

Needs a Chromium browser (set CHROME to its path if it isn't found) and fontTools with brotli
(`pip install fonttools brotli`). Pillow is optional and makes the PNG files smaller. The app doesn't use any of this.

GitHub loads no fonts for an image, so the SVG files are written with their text turned into outlines, placed where the
browser placed each letter. The HTML sources use the app's own static/shiel.css.

--screenshots takes captures of the real app and rounds their corners to match the set (this needs Pillow). DIR holds
desktop-light.png and desktop-dark.png (1440x900 at 2x) and phone.png (390x760 at 3x, dark). Take them from a scratch
server with made-up chats, never from an app someone uses.
"""
import html
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

SRC = Path(__file__).resolve().parent
OUT = SRC.parent
FONTS = SRC.parents[2] / "static" / "vendor"
FACES = {"Uncut Sans": FONTS / "uncut-sans" / "UncutSans-Variable.woff2", "Inter": FONTS / "inter-4.1" / "InterVariable.woff2"}

# source, output, width, height, scale
SVGS = [("banner.svg", "shiel-banner.svg"), ("banner-phone.svg", "shiel-banner-phone.svg")]
PNGS = [
    ("modes.html", "modes.png", 1280, 846, 2),
    ("modes.html", "modes-phone.png", 720, 1896, 2),
    ("runs-anywhere.html", "runs-anywhere.png", 1280, 560, 2),
    ("runs-anywhere.html", "runs-anywhere-phone.png", 720, 1210, 2),
    ("social-preview.svg", "social-preview.png", 1280, 640, 1),
    ("org-avatar.svg", "org-avatar.png", 1024, 1024, 1),
]


def browser():
    names = ["google-chrome", "google-chrome-stable", "chromium", "chromium-browser", "chrome-headless-shell"]
    apps = ["/Applications/Google Chrome.app/Contents/MacOS/Google Chrome", "/Applications/Chromium.app/Contents/MacOS/Chromium"]
    for path in [os.environ.get("CHROME"), *map(shutil.which, names), *apps]:
        if path and Path(path).exists():
            return path
    sys.exit("No Chromium browser found. Set CHROME to the path of one.")


def run(*args):
    with tempfile.TemporaryDirectory() as profile:
        cmd = [browser(), "--headless", "--hide-scrollbars", "--allow-file-access-from-files", f"--user-data-dir={profile}", *args]
        return subprocess.run(cmd, check=True, capture_output=True, text=True, timeout=60).stdout


def shoot(source, out, width, height, scale):
    run(f"--window-size={width},{height}", f"--force-device-scale-factor={scale}", "--default-background-color=00000000",
        "--virtual-time-budget=3000", f"--screenshot={OUT / out}", (SRC / source).as_uri())
    try:
        from PIL import Image
    except ImportError:
        return
    img = Image.open(OUT / out)
    if img.mode == "RGBA" and img.getextrema()[3][0] == 255:
        img = img.convert("RGB")
    img.save(OUT / out, optimize=True)


# capture, output, corner radius: the app's 20px tile plus its 6px gutter, at the capture's scale
SHOTS = [
    ("desktop-light.png", "screenshot-chat-light.png", 26 * 2),
    ("desktop-dark.png", "screenshot-chat-dark.png", 26 * 2),
    ("phone.png", "screenshot-chat-phone.png", 26 * 3),
]


def round_corners(source, out, radius):
    from PIL import Image, ImageDraw
    img = Image.open(source).convert("RGB")
    big = Image.new("L", (img.width * 2, img.height * 2))
    ImageDraw.Draw(big).rounded_rectangle((0, 0, big.width - 1, big.height - 1), radius * 2, fill=255)
    img.putalpha(big.resize(img.size, Image.LANCZOS))
    img.save(OUT / out, optimize=True)


MEASURE = """
<script>
document.fonts.ready.then(async () => {
  await Promise.all([...document.fonts].map((f) => f.load()));
  const runs = [...document.querySelectorAll("text")].map((t) => {
    const s = getComputedStyle(t);
    return { family: s.fontFamily.replaceAll('"', ""), weight: +s.fontWeight, size: parseFloat(s.fontSize), fill: s.fill,
      chars: [...t.textContent].map((c, i) => { const p = t.getStartPositionOfChar(i); return [c, p.x, p.y]; }) };
  });
  document.body.innerHTML = "<pre>" + JSON.stringify(runs).replaceAll("&", "&amp;").replaceAll("<", "&lt;") + "</pre>";
});
</script>"""


def outline(source, out):
    """Write `source` with every <text> replaced by one path of its letters."""
    from fontTools.pens.svgPathPen import SVGPathPen
    from fontTools.pens.transformPen import TransformPen
    from fontTools.ttLib import TTFont
    from fontTools.varLib.instancer import instantiateVariableFont

    svg = (SRC / source).read_text()
    page = SRC / f".{source}.measure.html"      # beside the source, so its font paths resolve
    page.write_text(f"<!DOCTYPE html><meta charset=utf-8><body>{svg}{MEASURE}</body>")
    try:
        dom = run("--virtual-time-budget=4000", "--dump-dom", page.as_uri())
    finally:
        page.unlink()
    runs = json.loads(html.unescape(re.search(r"<pre>(.*?)</pre>", dom, re.S).group(1)))
    fonts, paths = {}, []
    for r in runs:
        key = (r["family"], r["weight"])
        if key not in fonts:
            font = TTFont(FACES[r["family"]])
            axes = {a.axisTag: a.defaultValue for a in font["fvar"].axes}
            axes["wght"] = r["weight"]
            if "opsz" in axes:                  # the browser matches the optical size to the text size
                low, high = next((a.minValue, a.maxValue) for a in font["fvar"].axes if a.axisTag == "opsz")
                axes["opsz"] = min(max(r["size"], low), high)
            fonts[key] = instantiateVariableFont(font, axes)
        font = fonts[key]
        glyphs, cmap, k = font.getGlyphSet(), font.getBestCmap(), r["size"] / font["head"].unitsPerEm
        pen = SVGPathPen(glyphs, ntos=lambda v: f"{v:.2f}".rstrip("0").rstrip("."))
        for char, x, y in r["chars"]:
            glyphs[cmap[ord(char)]].draw(TransformPen(pen, (k, 0, 0, -k, x, y)))
        paths.append(f'<path fill="{r["fill"]}" d="{pen.getCommands()}"/>')
    paths = iter(paths)
    svg = re.sub(r"<text\b.*?</text>", lambda _: next(paths), svg, flags=re.S)
    svg = re.sub(r"<style>.*?</style>\n|<!--.*?-->\n", "", svg, flags=re.S)
    (OUT / out).write_text(svg)


def main():
    only = sys.argv[1:]
    if only[:1] == ["--screenshots"]:
        for source, out, radius in SHOTS:
            round_corners(Path(only[1]) / source, out, radius)
            print(out)
        return
    want = lambda out: not only or any(out.startswith(o) for o in only)
    for source, out in SVGS:
        if want(out):
            outline(source, out)
            print(out)
    for source, out, *size in PNGS:
        if want(out):
            shoot(source, out, *size)
            print(out)


if __name__ == "__main__":
    main()
