import os
import re
from pathlib import Path

CODE_EXTS = {".py", ".js", ".ts", ".tsx", ".jsx", ".go", ".rs", ".java", ".c", ".cpp", ".h", ".html", ".css"}
CODE_FILES = {"package.json", "pyproject.toml", "Cargo.toml", "go.mod", "Makefile"}
EXPLICIT_CODE_RE = re.compile(r"\b(code|python|script|function|class|refactor|debug|patch|commit|branch|repo|git|unit\s*test|pytest|unittest|npm|cargo|pip|compile)\b", re.I)
BOT_SIGNAL_RE = re.compile(r"\b(email|gmail|inbox|mail|browser|webpage|website|calendar|notion|slack|discord|telegram|netuark|fetch|search|summarize|tone|draft)\b", re.I)


def discover_installed_plugins(plugin_dir):
    p = Path(plugin_dir)
    if not p.is_dir():
        return []
    found = []
    for item in sorted(p.iterdir()):
        if item.name.startswith("_") or item.name == "__pycache__":
            continue
        if item.is_file() and item.suffix == ".py":
            found.append(item.stem)
        elif item.is_dir() and (item / "__init__.py").is_file():
            found.append(item.name)
    return found


def workspace_has_code(ws_root, has_git=False):
    root = Path(ws_root)
    if has_git or (root / ".git").exists():
        return True
    if not root.is_dir():
        return False
    count = 0
    for item in root.rglob("*"):
        if ".git" in item.parts:
            continue
        if item.is_file():
            if item.name in CODE_FILES or item.suffix.lower() in CODE_EXTS:
                return True
            count += 1
            if count >= 200:
                break
    return False


def resolve_profile(prompt, requested_profile, workspace, installed_plugins, requested_plugins=None):
    installed = set(installed_plugins)
    has_git = bool(workspace.get("has_git")) or (Path(workspace["root"]) / ".git").exists()
    has_code = workspace_has_code(workspace["root"], has_git=has_git)
    req = str(requested_profile or workspace.get("default_profile") or "auto")

    if req == "auto":
        if not has_code:
            prof = "code" if EXPLICIT_CODE_RE.search(prompt or "") else "bot"
        else:
            if BOT_SIGNAL_RE.search(prompt or "") and EXPLICIT_CODE_RE.search(prompt or ""):
                prof = "hybrid"
            elif BOT_SIGNAL_RE.search(prompt or "") and not EXPLICIT_CODE_RE.search(prompt or ""):
                prof = "bot"
            else:
                prof = "code"
    else:
        prof = req

    if prof == "code":
        raw = ["codeact", "connectors", "routines", "nta_search", "notes", "explainer_video", "mcp"]
        cap = 16
    elif prof == "bot":
        raw = ["codeact", "connectors", "routines", "nta_search", "notes", "explainer_video", "browser", "mail", "rest", "mcp"]
        cap = 24
    elif prof == "hybrid":
        if requested_plugins:
            raw = [p for p in requested_plugins if p in installed][:12]
            if "codeact" in installed and "codeact" not in raw and len(raw) < 12:
                raw.insert(0, "codeact")
        else:
            raw = ["codeact", "connectors", "routines", "nta_search", "notes", "explainer_video", "browser", "mail"]
        cap = 24
    else:
        raise ValueError(f"unsupported profile: {prof}")

    resolved = [p for p in raw if p in installed]
    if not (os.environ.get("MCP_SERVERS") or os.environ.get("MCP_CONFIG")):
        resolved = [p for p in resolved if p != "mcp"]
    if not os.environ.get("REST_HOSTS"):
        resolved = [p for p in resolved if p != "rest"]
    if not os.environ.get("NTA_SEARCH_KEY"):
        resolved = [p for p in resolved if p != "nta_search"]
    return {"profile": prof, "plugins": resolved, "plugin_tools": cap}
