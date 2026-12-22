"""Render D2 text to SVG through a D2 engine the user has installed (VIS-8).

Three engines are looked for, in this order: the native `d2` binary on PATH, the `d2-svg` command that
`npm install -g @d2lang/d2` puts on PATH, and the D2 JavaScript package (its WebAssembly build) in a
node_modules folder named by PROXIM_D2_PACKAGE, in the working directory, or in npm's global root.
Layout engine, sketch mode and theme are passed inside the source as D2's own `vars.d2-config`
block, so the same text renders the same way in the playground or with the native CLI.
"""
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

from .errors import ProximError

LAYOUTS = ("dagre", "elk")
PACKAGES = ("@d2lang/d2", "@terrastruct/d2")
INSTALL_HINT = ("install D2 (https://d2lang.com/tour/install) or its JavaScript package "
                "(`npm install -g @d2lang/d2`, which gives the `d2-svg` command), or point PROXIM_D2_PACKAGE "
                "at a folder whose node_modules holds @d2lang/d2")


def config_block(layout: str | None = None, sketch: bool = False, theme: int | None = None, pad: int | None = None) -> str:
    """The `vars: {d2-config: ...}` header that fixes layout engine, sketch mode and theme in the source."""
    if layout is not None and layout not in LAYOUTS:
        raise ProximError(f"D2 layout must be one of {', '.join(LAYOUTS)}, not {layout!r}")
    items = []
    if layout:
        items.append(f"    layout-engine: {layout}")
    if sketch:
        items.append("    sketch: true")
    if theme is not None:
        items.append(f"    theme-id: {int(theme)}")
    if pad is not None:
        items.append(f"    pad: {int(pad)}")
    if not items:
        return ""
    return "vars: {\n  d2-config: {\n" + "\n".join(items) + "\n  }\n}\n"


def _package_cli(root: Path) -> Path | None:
    for pkg in PACKAGES:
        p = root / "node_modules" / pkg / "cli" / "d2-svg.js"
        if p.is_file():
            return p
    return None


def find_renderer() -> tuple[str, list[str]] | None:
    """(name, command) of the first D2 engine found, reading D2 from stdin and writing SVG to stdout."""
    if shutil.which("d2"):
        return "d2", ["d2", "-", "-"]
    if shutil.which("d2-svg"):
        return "d2-svg", ["d2-svg", "-", "-"]
    node = shutil.which("node")
    if not node:
        return None
    roots = []
    if os.environ.get("PROXIM_D2_PACKAGE"):
        roots.append(Path(os.environ["PROXIM_D2_PACKAGE"]))
    roots.append(Path.cwd())
    npm = shutil.which("npm")
    if npm:
        try:
            out = subprocess.run([npm, "root", "-g"], capture_output=True, text=True, timeout=20)
            if out.returncode == 0 and out.stdout.strip():
                roots.append(Path(out.stdout.strip()).parent)
        except (OSError, subprocess.SubprocessError):
            pass
    for root in roots:
        cli = _package_cli(root)
        if cli is not None:
            return "d2.js", [node, str(cli), "-", "-"]
    return None


def render_d2(source: str, layout: str | None = None, sketch: bool = False, theme: int | None = None,
              timeout: float = 120.0) -> tuple[str, str]:
    """Render D2 source to SVG; returns (svg, engine name). Raises ProximError when no engine is found
    or the source does not compile (with D2's own message)."""
    found = find_renderer()
    if found is None:
        raise ProximError("no D2 renderer found: " + INSTALL_HINT)
    name, cmd = found
    text = source if "d2-config" in source.split("direction:", 1)[0] else config_block(layout, sketch, theme) + source
    try:
        proc = subprocess.run(cmd, input=text, capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise ProximError(f"{name} did not finish within {timeout:.0f} s") from None
    except OSError as e:
        raise ProximError(f"could not run {name}: {e}") from None
    if proc.returncode != 0 or not proc.stdout.lstrip().startswith(("<?xml", "<svg")):
        err = (proc.stderr or proc.stdout or "").strip()
        raise ProximError(f"{name} failed to render the diagram: {err[:800] or 'no output'}")
    return proc.stdout, name
