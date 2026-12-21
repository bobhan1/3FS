"""Render the guide's full-path diagrams from their Markdown text blocks.

Run "python3 docs/zh-cn/figures/render.py" after editing a diagram.
Use --check to verify that the checked-in copies match their source.
"""

import argparse
import re
import unicodedata
from html import escape
from pathlib import Path

HERE = Path(__file__).resolve().parent
FIGURE = re.compile(r"^\*\*全景图 (\d\d)　(.+?)\*\*[^\n]*\n\n```text\n(.+?)\n```", re.M | re.S)
# Cell pitch in SVG units. CJK characters occupy two cells.
DX, DY = 10, 28
EDGES = {
    "│": "ud", "─": "lr", "┌": "rd", "┐": "ld", "└": "ur", "┘": "ul",
    "├": "urd", "┤": "uld", "┬": "lrd", "┴": "lru", "┼": "lrud",
}
HALF = {"u": "v-14", "d": "v14", "l": "h-5", "r": "h5"}
ARROWS = {"►": 0, "◄": 180, "▲": 270, "▼": 90, "▶": 0, "◀": 180}
SYMBOLS = "".join(EDGES) + "".join(ARROWS) + "═①-⑨"
TOKENS = re.compile(rf"─+|═+|[{SYMBOLS}]| +|[^{SYMBOLS} ]+")


def cells(text):
    return sum(2 if unicodedata.east_asian_width(c) in "WF" else 1 for c in text)


def render(number, title, diagram):
    rows = diagram.splitlines()
    cols = max(map(cells, rows))
    if cols > 108 or "\t" in diagram:
        raise ValueError(f"Check spacing of diagram {number} ({cols} columns)")
    width = max(86, cols) * DX + 80
    height = len(rows) * DY + 128
    left = (width - cols * DX) // 2
    out = [
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {width} {height}" width="{width}" height="{height}" role="img" aria-labelledby="title">',
        f'<title id="title">3FS · {number} · {escape(title)}</title>',
        '<rect width="100%" height="100%" fill="#fbfcfe"/>',
        '<rect width="100%" height="76" fill="#122f46"/>',
        '<g font-family="system-ui, sans-serif" font-weight="bold">',
        f'<text x="40" y="47" font-size="21" fill="#70e4ce">3FS / {number}</text>',
        f'<text x="172" y="47" font-size="23" fill="white">{escape(title)}</text>',
        '</g>',
        '<g fill="#142e42" font-family="Consolas, monospace" font-size="17">',
    ]
    for line, row in enumerate(rows):
        y = 112 + line * DY
        x = left
        strokes = []
        for token in TOKENS.findall(row):
            length = cells(token) * DX
            # Draw full-height connections independently of the reader's font.
            if token.startswith("─"):
                strokes.append(f"M{x} {y}h{length}")
            elif token.startswith("═"):
                strokes.extend(f"M{x} {y+offset}h{length}" for offset in (-2, 2))
            elif len(token) == 1 and "①" <= token <= "⑨":
                step = ord(token) - ord("①") + 1
                out.append(f'<circle fill="#125d6b" cx="{x+5}" cy="{y}" r="8"/>')
                out.append(f'<text x="{x+5}" y="{y+4}" text-anchor="middle" font-size="12" fill="white">{step}</text>')
            elif token in EDGES:
                strokes.extend(f"M{x+5} {y}{HALF[d]}" for d in EDGES[token])
            elif token in ARROWS:
                out.append(f'<path fill="#c04719" transform="translate({x+5} {y}) rotate({ARROWS[token]})" d="M-5 -6L6 0L-5 6Z"/>')
            elif not token.isspace():
                out.append(f'<text x="{x}" y="{y+6}" textLength="{length}" lengthAdjust="spacingAndGlyphs">{escape(token)}</text>')
            x += length
        if strokes:
            out.append(f'<path fill="none" stroke="#18766f" stroke-width="1.6" stroke-linecap="round" d="{"".join(strokes)}"/>')
    return "\n".join(out + ["</g>", "</svg>", ""])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    expected = set()
    for chapter in sorted(HERE.parent.glob("[0-9][0-9]-*.md")):
        text = chapter.read_text(encoding="utf-8")
        figures = FIGURE.findall(text)
        if not figures and '**全景图 ' not in text and '<a name="flow-' not in text:
            continue
        if len(figures) != 1 or figures[0][0] != chapter.name[:2]:
            raise ValueError(f"Check figure caption and text fence in {chapter.name}")
        number, title, diagram = figures[0]
        path = HERE / f"{number}.svg"
        expected.add(path)
        svg = render(number, title, diagram)
        if args.check:
            if not path.exists() or path.read_text(encoding="utf-8") != svg:
                raise SystemExit(f"Regenerate {path.name} from {chapter.name}")
        else:
            path.write_text(svg, encoding="utf-8")
        print(f"{chapter.name} -> {path.name}")
    for path in HERE.glob("[0-9][0-9].svg"):
        if path not in expected:
            raise SystemExit(f"Orphaned diagram: {path.name}")


if __name__ == "__main__":
    main()
