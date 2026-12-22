import base64
import hashlib
import io
import json
import re
from pathlib import Path

from PIL import Image, ImageDraw

from plugins.browser_mcp.policy import is_masked_frame, scrub_secrets

INLINE_BYTE_CAP = 2_000_000
_UID_RE = re.compile(r"^(\s*)uid=(\d+_\d+)\s+(\S+)(.*)$")
_URL_RE = re.compile(r'\burl="([^"]+)"')
_VISUAL_HINTS = (
    "screenshot", "visual", "layout", "overflow", "align", "overlap",
    "color", "dark mode", "mobile", "390px", "chart", "canvas", "render", "drawer",
)


def norm_to_px(nx, ny, width, height):
    w = max(1, int(width))
    h = max(1, int(height))
    cx = max(0.0, min(999.0, float(nx)))
    cy = max(0.0, min(999.0, float(ny)))
    return min(w - 1, int(cx / 1000.0 * w)), min(h - 1, int(cy / 1000.0 * h))


def parse_snapshot(text):
    nodes = []
    unlabeled_interactive = 0
    has_canvas = False
    interactive_roles = frozenset({
        "button", "link", "textbox", "checkbox", "radio", "combobox",
        "menuitem", "tab", "switch", "slider", "searchbox",
    })
    for line in str(text or "").splitlines():
        m = _UID_RE.match(line)
        if not m:
            continue
        indent, uid, role, rest = m.groups()
        rest_s = rest.strip()
        if role.lower() == "canvas":
            has_canvas = True
        name_m = re.match(r'^"([^"]*)"', rest_s)
        name = name_m.group(1) if name_m else ""
        if role.lower() in interactive_roles and not name.strip():
            unlabeled_interactive += 1
        nodes.append({
            "indent": len(indent),
            "uid": uid,
            "role": role,
            "name": name,
            "raw": rest_s,
        })
    return {
        "nodes": nodes,
        "count": len(nodes),
        "unlabeled_interactive": unlabeled_interactive,
        "has_canvas": has_canvas,
    }


def mask_snapshot(text, max_chars=24000):
    lines = str(text or "").splitlines()
    out = []
    skip_indent = None
    for line in lines:
        m = _UID_RE.match(line)
        indent = len(m.group(1)) if m else (len(line) - len(line.lstrip(" ")))
        if skip_indent is not None:
            if indent > skip_indent:
                continue
            skip_indent = None
        um = _URL_RE.search(line)
        if um and is_masked_frame(um.group(1)):
            prefix = line[: indent + 1] if indent < len(line) else ""
            out.append(f"{prefix}[MASKED_SENSITIVE_FRAME]")
            skip_indent = indent
            continue
        out.append(line)
    scrubbed = scrub_secrets("\n".join(out))
    if len(scrubbed) > max_chars:
        return scrubbed[:max_chars] + "\n...[snapshot truncated]"
    return scrubbed


def snapshot_state_hash(url, snapshot_text, console_errors=0):
    parsed = parse_snapshot(snapshot_text)
    sig = [(n["role"], n["name"], n["raw"]) for n in parsed["nodes"]]
    payload = json.dumps([str(url or ""), sig, int(console_errors)], ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8", "replace")).hexdigest()


def should_escalate_vision(
    step,
    goal="",
    parsed_snap=None,
    post_nav=False,
    stuck_count=0,
    element_uid="",
    artifact_proof=False,
):
    if step == 0 or post_nav or element_uid or artifact_proof or stuck_count >= 1:
        return True
    g = str(goal or "").lower()
    if any(k in g for k in _VISUAL_HINTS):
        return True
    if parsed_snap:
        if parsed_snap.get("has_canvas"):
            return True
        if parsed_snap.get("unlabeled_interactive", 0) >= 2:
            return True
        if parsed_snap.get("count", 0) < 3:
            return True
    return False


def mask_screenshot_iframes(img_bytes, iframes, fmt="WEBP", quality=80):
    masked = [f for f in (iframes or ()) if is_masked_frame(f.get("src") or "")]
    if not masked:
        return None, None, img_bytes
    im = Image.open(io.BytesIO(img_bytes)).convert("RGB")
    w, h = im.size
    draw = ImageDraw.Draw(im)
    for f in masked:
        bbox = f.get("bbox")
        if not bbox or len(bbox) != 4:
            continue
        x, y, bw, bh = [int(v) for v in bbox]
        x0, y0 = max(0, x), max(0, y)
        x1, y1 = min(w - 1, x + bw), min(h - 1, y + bh)
        if x1 <= x0 or y1 <= y0:
            continue
        draw.rectangle([x0, y0, x1, y1], fill=(0, 0, 0), outline=(239, 68, 68), width=2)
        draw.text((x0 + 4, y0 + 4), "[MASKED_FRAME]", fill=(255, 255, 255))
    buf = io.BytesIO()
    im.save(buf, format=fmt, quality=quality)
    raw = buf.getvalue()
    return f"image/{fmt.lower()}", base64.b64encode(raw).decode("ascii"), raw


def query_visual_overlays(pool, page_id, nodes=None):
    if "evaluate_script" not in pool.client.tools:
        return {"iframes": [], "boxes": []}
    fn = (
        "() => { "
        "const iframes = [...document.querySelectorAll('iframe')].map(f => { "
        "const r = f.getBoundingClientRect(); "
        "return { src: f.src || '', bbox: [Math.round(r.left), Math.round(r.top), Math.round(r.width), Math.round(r.height)] }; "
        "}).filter(x => x.bbox[2] > 0 && x.bbox[3] > 0); "
        "const els = [...document.querySelectorAll('a[href],button,input,select,textarea,[role=button]')].map(e => { "
        "const r = e.getBoundingClientRect(); "
        "const name = (e.getAttribute('aria-label') || e.innerText || e.placeholder || '').trim().slice(0, 60); "
        "return { name, bbox: [Math.round(r.left), Math.round(r.top), Math.round(r.width), Math.round(r.height)] }; "
        "}).filter(x => x.bbox[2] > 0 && x.bbox[3] > 0); "
        "return { iframes, els }; }"
    )
    try:
        res = pool.call_on_page(page_id, "evaluate_script", {"function": fn, "waitForStableDom": False}, timeout=5.0)
        txt = res.get("text") or ""
        if "```json\n" in txt:
            txt = txt.split("```json\n", 1)[1].split("\n```", 1)[0]
        data = json.loads(txt)
    except Exception:
        return {"iframes": [], "boxes": []}
    boxes = []
    els = data.get("els") or []
    interactive = [n for n in (nodes or ()) if n.get("role", "").lower() not in ("rootwebarea", "statictext", "generic")]
    for idx, n in enumerate(interactive):
        match = next((e for e in els if n.get("name") and n["name"] in e.get("name", "")), None)
        if not match and idx < len(els):
            match = els[idx]
        if match and match.get("bbox"):
            boxes.append({"uid": n["uid"], "bbox": match["bbox"]})
    return {"iframes": data.get("iframes") or [], "boxes": boxes}


def render_offscreen_som(img_bytes, boxes, fmt="WEBP", quality=80):
    im = Image.open(io.BytesIO(img_bytes)).convert("RGB")
    w, h = im.size
    draw = ImageDraw.Draw(im)
    for item in boxes or ():
        uid = str(item.get("uid") or "")
        bbox = item.get("bbox")
        if not uid or not bbox or len(bbox) != 4:
            continue
        x, y, bw, bh = [int(v) for v in bbox]
        if bw <= 0 or bh <= 0:
            continue
        x0, y0 = max(0, x), max(0, y)
        x1, y1 = min(w - 1, x + bw), min(h - 1, y + bh)
        if x1 <= x0 or y1 <= y0:
            continue
        draw.rectangle([x0, y0, x1, y1], outline=(239, 68, 68), width=2)
        ty = max(0, y0 - 14)
        tw = min(w - 1, x0 + len(uid) * 6 + 6)
        draw.rectangle([x0, ty, tw, ty + 14], fill=(239, 68, 68))
        draw.text((x0 + 3, ty + 1), uid, fill=(255, 255, 255))
    buf = io.BytesIO()
    im.save(buf, format=fmt, quality=quality)
    raw = buf.getvalue()
    mime = f"image/{fmt.lower()}"
    return mime, base64.b64encode(raw).decode("ascii"), raw


def capture_screenshot(pool, page_id, hud=None, uid="", full_page=False, fmt="webp", quality=80, file_path=""):
    if uid and full_page:
        raise ValueError("cannot specify both uid and full_page")
    args = {"format": fmt}
    if fmt in ("jpeg", "webp"):
        args["quality"] = int(quality)
    if uid:
        args["uid"] = uid
    elif full_page:
        args["fullPage"] = True
    if file_path:
        args["filePath"] = str(file_path)
    if hud is not None:
        hud.set_visible(page_id, False)
    try:
        res = pool.call_on_page(page_id, "take_screenshot", args)
    finally:
        if hud is not None:
            hud.set_visible(page_id, True)
    images = res.get("images") or []
    saved_path = ""
    if not images:
        for line in (res.get("text") or "").splitlines():
            if "Saved screenshot to " in line:
                saved_path = line.split("Saved screenshot to ", 1)[1].strip()
    return {
        "text": res.get("text") or "",
        "images": images,
        "saved_path": saved_path or (str(file_path) if file_path else ""),
    }


def evict_old_images(messages, keep=2):
    image_indices = []
    for i, msg in enumerate(messages):
        content = msg.get("content")
        if isinstance(content, list) and any(
            isinstance(b, dict) and (b.get("type") == "image" or (b.get("type") == "tool_result" and isinstance(b.get("content"), list)))
            for b in content
        ):
            image_indices.append(i)
    drop = max(0, len(image_indices) - max(0, int(keep)))
    for idx in image_indices[:drop]:
        content = messages[idx]["content"]
        new_blocks = []
        for b in content:
            if isinstance(b, dict) and b.get("type") == "image":
                new_blocks.append({"type": "text", "text": "[prior screenshot evicted]"})
            elif isinstance(b, dict) and b.get("type") == "tool_result" and isinstance(b.get("content"), list):
                txt = "\n".join(x.get("text", "") for x in b["content"] if isinstance(x, dict) and x.get("type") == "text")
                new_blocks.append({**b, "content": (txt + "\n[prior screenshot evicted]").strip()})
            else:
                new_blocks.append(b)
        messages[idx]["content"] = new_blocks
    return drop
