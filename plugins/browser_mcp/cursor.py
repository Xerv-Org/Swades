import json
import math

CURSOR_JS = r"""() => {
  if (window.__agCursor) return 'ready';
  const root = document.documentElement || document.body;
  if (!root) return 'no-root';
  const host = document.createElement('div');
  host.id = '__ag_overlay_host';
  Object.assign(host.style, {
    position: 'fixed', inset: '0', pointerEvents: 'none', userSelect: 'none', zIndex: '2147483647'
  });
  const shadow = host.attachShadow({ mode: 'closed' });
  shadow.innerHTML = `
    <style>
      .wrap { position: fixed; top: 0; left: 0; pointer-events: none; user-select: none;
              transition: transform 240ms cubic-bezier(0.22, 1, 0.36, 1); will-change: transform; }
      .arrow { width: 22px; height: 22px; filter: drop-shadow(0 2px 6px rgba(0,0,0,0.4));
               transition: transform 110ms ease; }
      .arrow.press { transform: scale(0.82); }
      .pill { position: absolute; left: 14px; top: 18px; max-width: 240px; white-space: nowrap;
              overflow: hidden; text-overflow: ellipsis; padding: 4px 10px; border-radius: 999px;
              background: rgba(15, 23, 42, 0.92); color: #fff; font: 500 12px/1.3 system-ui, sans-serif;
              box-shadow: 0 4px 12px rgba(0,0,0,0.28); border: 1px solid rgba(255,255,255,0.14); }
      .ripple { position: fixed; width: 28px; height: 28px; border-radius: 50%;
                border: 2px solid #3B82F6; transform: translate(-50%, -50%) scale(0.3);
                opacity: 0.95; pointer-events: none; transition: transform 320ms ease-out, opacity 320ms ease-out; }
      .ring { position: fixed; border: 2px solid rgba(59,130,246,0.85); border-radius: 6px;
              background: rgba(59,130,246,0.08); pointer-events: none; transition: opacity 220ms ease; }
    </style>
    <div class="wrap" id="wrap">
      <svg class="arrow" id="arrow" viewBox="0 0 24 24">
        <path id="glyph" d="M4 2 L20 11 L12 13 L9 21 Z" fill="#2563EB" stroke="#FFFFFF" stroke-width="1.8" stroke-linejoin="round"/>
      </svg>
      <div class="pill" id="pill">Thinking…</div>
    </div>
  `;
  (document.documentElement || document.body).appendChild(host);

  const wrap = shadow.getElementById('wrap');
  const arrow = shadow.getElementById('arrow');
  const glyph = shadow.getElementById('glyph');
  const pill = shadow.getElementById('pill');
  const GLYPHS = {
    pointer: "M4 2 L20 11 L12 13 L9 21 Z",
    type:    "M9 4 H15 M12 4 V20 M9 20 H15",
    scroll:  "M12 3 L16 8 H8 Z M12 21 L16 16 H8 Z M12 8 V16",
    drag:    "M7 9 A2 2 0 0 1 11 9 V5 A2 2 0 0 1 15 5 V9 A2 2 0 0 1 19 9 V14 C19 18 16 21 12 21 C8 21 6 18 6 14 V11 Z"
  };

  function setStatus(text, mode = 'pointer') {
    pill.textContent = text || 'Thinking…';
    glyph.setAttribute('d', GLYPHS[mode] || GLYPHS.pointer);
  }
  function moveTo(x, y, text, mode = 'pointer') {
    const flipX = x > window.innerWidth - 260 ? -210 : 14;
    const flipY = y > window.innerHeight - 60 ? -34 : 18;
    pill.style.left = `${flipX}px`;
    pill.style.top = `${flipY}px`;
    wrap.style.transform = `translate3d(${Math.round(x)}px, ${Math.round(y)}px, 0)`;
    if (text) setStatus(text, mode);
  }
  function clickEffect(x, y, bbox) {
    arrow.classList.add('press');
    setTimeout(() => arrow.classList.remove('press'), 130);
    const r = document.createElement('div');
    r.className = 'ripple';
    r.style.left = `${x}px`;
    r.style.top = `${y}px`;
    shadow.appendChild(r);
    requestAnimationFrame(() => { r.style.transform = 'translate(-50%,-50%) scale(1.8)'; r.style.opacity = '0'; });
    setTimeout(() => r.remove(), 340);
    if (bbox && bbox.length === 4) {
      const box = document.createElement('div');
      box.className = 'ring';
      Object.assign(box.style, { left: `${bbox[0]}px`, top: `${bbox[1]}px`, width: `${bbox[2]}px`, height: `${bbox[3]}px` });
      shadow.appendChild(box);
      setTimeout(() => { box.style.opacity = '0'; setTimeout(() => box.remove(), 220); }, 350);
    }
  }
  function setVisible(v) { host.style.display = v ? '' : 'none'; }
  function destroy() { host.remove(); delete window.__agCursor; }

  window.__agCursor = { setStatus, moveTo, clickEffect, setVisible, destroy };
  return 'injected';
}"""


class CursorHUD:
    def __init__(self, pool, enabled=True):
        self.pool = pool
        self.enabled = enabled and ("evaluate_script" in pool.client.tools)

    def _eval(self, page_id, fn_src, args=None):
        if not self.enabled:
            return None
        payload = {"function": fn_src, "waitForStableDom": False}
        if args:
            payload["args"] = args
        try:
            return self.pool.call_on_page(page_id, "evaluate_script", payload, timeout=5.0)
        except Exception:
            return None

    def inject(self, page_id):
        return self._eval(page_id, CURSOR_JS)

    def status(self, page_id, text, mode="pointer"):
        fn = f"() => {{ ({CURSOR_JS})(); window.__agCursor?.setStatus({json.dumps(text)}, {json.dumps(mode)}); }}"
        return self._eval(page_id, fn)

    def thinking(self, page_id):
        return self.status(page_id, "Thinking…", "pointer")

    def move_to_uid(self, page_id, uid, text="", mode="pointer", click_fx=False):
        fn = (
            f"(el) => {{ ({CURSOR_JS})(); if (!el) return null; "
            f"const r = el.getBoundingClientRect(); "
            f"const x = r.left + r.width / 2, y = r.top + r.height / 2; "
            f"window.__agCursor?.moveTo(x, y, {json.dumps(text)}, {json.dumps(mode)}); "
            f"{'window.__agCursor?.clickEffect(x, y, [r.left, r.top, r.width, r.height]);' if click_fx else ''} "
            f"return [Math.round(x), Math.round(y)]; }}"
        )
        return self._eval(page_id, fn, args=[str(uid)])

    def move_xy(self, page_id, x, y, text="", mode="pointer", click_fx=False):
        try:
            fx, fy = float(x), float(y)
        except (TypeError, ValueError):
            return None
        if not (math.isfinite(fx) and math.isfinite(fy)):
            return None
        fn = (
            f"() => {{ ({CURSOR_JS})(); "
            f"window.__agCursor?.moveTo({fx:.1f}, {fy:.1f}, {json.dumps(text)}, {json.dumps(mode)}); "
            f"{f'window.__agCursor?.clickEffect({fx:.1f}, {fy:.1f}, null);' if click_fx else ''} }}"
        )
        return self._eval(page_id, fn)

    def set_visible(self, page_id, visible):
        fn = f"() => {{ window.__agCursor?.setVisible({'true' if visible else 'false'}); }}"
        return self._eval(page_id, fn)

    def destroy(self, page_id):
        fn = "() => { window.__agCursor?.destroy(); }"
        return self._eval(page_id, fn)
