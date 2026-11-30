"""Portable scientific figure styling and export helpers; requires matplotlib.

Run --smoke-test OUTPUT_DIR to check fonts and PNG/PDF/SVG export.
No model calls, automatic installs, network access, or fixed research content.
"""
from pathlib import Path
import argparse
import json
import hashlib
import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
from matplotlib import font_manager as fm
from matplotlib.patches import FancyArrowPatch
from matplotlib.text import Text

PALETTE = {'ink': '#202020', 'grey': '#676767', 'blue': '#0077BB',
           'orange': '#CC6622', 'light': '#D5D5D5', 'pale': '#EDF5FA'}


def apply_style(base_size=17, cjk_font=None):
    """Select installed serif fonts; fail rather than silently emit missing Chinese."""
    known_paths = [
        Path('C:/Windows/Fonts/simsun.ttc'), Path('C:/Windows/Fonts/times.ttf'),
        Path('/System/Library/Fonts/Supplemental/Songti.ttc')]
    for p in known_paths:
        if p.is_file():
            fm.fontManager.addfont(str(p))
    available = {f.name for f in fm.fontManager.ttflist}
    cjk_candidates = [cjk_font] if cjk_font else [
        'SimSun', 'Songti SC', 'Noto Serif CJK SC', 'Noto Serif SC',
        'Source Han Serif SC', 'Source Han Serif CN', 'AR PL UMing CN']
    cjk = next((name for name in cjk_candidates if name in available), None)
    if cjk is None:
        raise RuntimeError('No Chinese serif font found. Select an installed CJK serif font with cjk_font; do not silently export missing glyphs.')
    latin = next((n for n in ['Times New Roman', 'STIXGeneral', 'DejaVu Serif']
                  if n in available), 'DejaVu Serif')
    plt.rcParams.update({
        'font.family': [latin, cjk], 'font.size': base_size,
        'axes.labelsize': base_size, 'axes.titlesize': base_size + 1,
        'xtick.labelsize': base_size - 2, 'ytick.labelsize': base_size - 2,
        'legend.fontsize': base_size - 2, 'mathtext.fontset': 'stix',
        'axes.linewidth': .7, 'xtick.major.width': .7, 'ytick.major.width': .7,
        'xtick.major.size': 3, 'ytick.major.size': 3,
        'axes.spines.top': False, 'axes.spines.right': False,
        'axes.unicode_minus': False, 'pdf.fonttype': 42, 'ps.fonttype': 42,
        'svg.fonttype': 'path', 'figure.facecolor': 'white',
        'savefig.facecolor': 'white', 'legend.frameon': False,
    })
    return {'latin': latin, 'cjk': cjk}


def canvas(width=12, height=5.4):
    fig = plt.figure(figsize=(width, height))
    ax = fig.add_axes([0, 0, 1, 1])
    ax.set(xlim=(0, width), ylim=(0, height))
    ax.axis('off')
    return fig, ax


def label(ax, x, y, value, size=17, color=None, **kwargs):
    """Place ordinary text. Put math in a separate text artist with math_label."""
    return ax.text(x, y, value, fontsize=size, color=color or PALETTE['ink'],
                   va=kwargs.pop('va', 'center'), **kwargs)


def math_label(ax, x, y, expression, size=22, **kwargs):
    if any('\u3400' <= c <= '\u9fff' for c in expression):
        raise ValueError('Keep Chinese labels outside mathtext; add a separate label artist.')
    expression = expression if expression.startswith('$') else '$' + expression + '$'
    return label(ax, x, y, expression, size=size, **kwargs)


def panel_title(ax, x, y, letter, title, size=18):
    label(ax, x, y, letter, size=size)
    label(ax, x + .29, y, title, size=size)


def arrow(ax, points, color=None, linestyle='solid', width=.9):
    """Route a semantic polyline; its last segment determines the arrowhead direction."""
    points = [tuple(p) for p in points]
    points = [p for i, p in enumerate(points) if i == 0 or p != points[i - 1]]
    if len(points) < 2:
        raise ValueError('An arrow needs two distinct points.')
    color = color or PALETTE['grey']
    for a, b in zip(points[:-2], points[1:-1]):
        ax.plot([a[0], b[0]], [a[1], b[1]], color=color, lw=width, ls=linestyle)
    last = FancyArrowPatch(points[-2], points[-1], arrowstyle='-|>',
                          mutation_scale=10, lw=width, color=color, linestyle=linestyle)
    ax.add_patch(last)
    return last


def save_figure(fig, output_dir, name, dpi=300, caption=None, trace=None):
    """Export at one fixed aspect ratio; detect text outside the canvas before delivery.

    trace is an optional caller-provided dict, not inferred evidence. Visual inspection
    is still required: bounds checks do not detect overlaps or semantic errors.
    """
    if not name or Path(name).name != name or '/' in name or '\\' in name:
        raise ValueError('Use a filename stem, not a path, for name.')
    if dpi < 300:
        raise ValueError('Use at least 300 dpi for the standard raster deliverable.')
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    fig.canvas.draw()
    renderer = fig.canvas.get_renderer()
    outside = []
    for artist in fig.findobj(match=Text):
        if not artist.get_visible() or not artist.get_text().strip():
            continue
        b = artist.get_window_extent(renderer)
        if b.width <= 0 or b.height <= 0:
            continue
        if b.x0 < -1 or b.y0 < -1 or b.x1 > fig.bbox.width + 1 or b.y1 > fig.bbox.height + 1:
            outside.append(artist.get_text())
    if outside:
        raise ValueError('Text outside canvas; repair layout before export: ' + repr(outside))
    paths = []
    for extension in ['png', 'pdf', 'svg']:
        dest = output_dir / (name + '.' + extension)
        fig.savefig(dest, dpi=dpi, bbox_inches=None)
        paths.append(str(dest.resolve()))
    if caption:
        (output_dir / (name + '.caption.md')).write_text(caption, encoding='utf-8')
    if trace is not None:
        (output_dir / (name + '.trace.json')).write_text(
            json.dumps(trace, ensure_ascii=False, indent=2), encoding='utf-8')
    return paths


def smoke_test(output_dir):
    fonts = apply_style(17)
    fig, ax = canvas(8, 3)
    panel_title(ax, .4, 2.6, 'a', '字体与箭头检查')
    label(ax, .6, 1.6, '已结束窗口', size=17)
    label(ax, 4.6, 1.6, '独立核验', size=17)
    arrow(ax, [(2.7, 1.6), (4.35, 1.6)])
    math_label(ax, 6.4, 1.6, r's_{\theta}(z)', size=23)
    label(ax, 4, .45, '机制示意，不含性能数据', size=15, ha='center')
    files = save_figure(fig, output_dir, 'style-smoke-check', caption=
                        '绘图辅助脚本自检，仅检查字体、连线与格式输出，不表达研究结果。')
    plt.close(fig)
    return {'fonts': fonts, 'files': files,
            'helper_sha256': hashlib.sha256(Path(__file__).read_bytes()).hexdigest()}


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--smoke-test', metavar='OUTPUT_DIR', required=True)
    args = parser.parse_args()
    print(json.dumps(smoke_test(args.smoke_test), ensure_ascii=False, indent=2))
