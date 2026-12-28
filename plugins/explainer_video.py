import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import tempfile
import wave
from pathlib import Path

VERSION = "1.0"

PROMPT = (
    "You have `render_explainer_video` to create actual narrated MP4 explainer videos. "
    "Whenever a user asks for a video or explainer (e.g. 'make a video explaining X'), "
    "ALWAYS call `render_explainer_video` directly right now — NEVER write a MoviePy/Python script, tutorial, or text-only storyboard instead of calling the tool. "
    "Pass 2-4 concise scenes: each scene has `title`, clean spoken `narration` (no markdown/emojis), and 2-3 short `bullets`. "
    "Do NOT write raw `html` unless custom visuals are requested; the built-in renderer handles obsidian styling, TTS voice, and captions automatically."
)

_EXT_URL_RE = re.compile(r"""(?:src|href|url)\s*(?:=|\()\s*['"]?\s*https?://""", re.I)

_VIRTUAL_CLOCK_JS = """
(() => {
  window.__HEADLESS_CAPTURE__ = true;
  let _now = 0;
  let _nextId = 1;
  const _rafs = new Map();
  Date.now = () => 1700000000000 + _now;
  performance.now = () => _now;
  window.requestAnimationFrame = (cb) => {
    const id = _nextId++;
    _rafs.set(id, cb);
    return id;
  };
  window.cancelAnimationFrame = (id) => { _rafs.delete(id); };
  window.__ADVANCE_CLOCK__ = (tMs) => {
    _now = tMs;
    const cbs = Array.from(_rafs.values());
    _rafs.clear();
    for (const cb of cbs) { try { cb(_now); } catch (_) {} }
  };
})();
"""


def normalize_narration(text):
    s = re.sub(r"https?://\S+", "", str(text or ""))
    s = re.sub(r"[`*_~#>|]", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def validate_scene_html(html):
    if not isinstance(html, str) or len(html.strip()) < 20:
        return False, "empty html"
    if _EXT_URL_RE.search(html):
        return False, "external http(s) asset URL blocked by sandbox"
    if "__SEEK__" not in html:
        return False, "missing window.__SEEK__(tMs) hook"
    return True, "ok"


def build_fallback_scene_html(title, bullets, duration_ms, width, height):
    safe_t = json.dumps(str(title or "Explainer"))
    safe_b = json.dumps([str(b) for b in (bullets or [])[:5]])
    return f"""<!doctype html>
<html><head><meta charset="utf-8"><style>
*{{box-sizing:border-box;margin:0;padding:0}}
html,body{{width:{width}px;height:{height}px;overflow:hidden;background:#000;color:#fff;font-family:system-ui,-apple-system,sans-serif}}
.stage{{width:100%;height:100%;padding:7%;display:flex;flex-direction:column;justify-content:center;gap:28px;
background:radial-gradient(circle at 20% 20%,rgba(212,132,84,.16),transparent 55%),#000}}
.tag{{font-size:16px;letter-spacing:.08em;text-transform:uppercase;color:#d48454;font-weight:600}}
h1{{font-size:{48 if width > height else 38}px;line-height:1.1;letter-spacing:-.03em;max-width:90%}}
.list{{display:flex;flex-direction:column;gap:14px;margin-top:8px}}
.item{{padding:14px 18px;border-radius:12px;background:#141414;border:1px solid #26262a;font-size:{22 if width > height else 19}px;color:#e5e5e7;opacity:0;transform:translateY(16px)}}
.bar{{position:absolute;left:7%;right:7%;bottom:6%;height:4px;background:#26262a;border-radius:99px;overflow:hidden}}
.fill{{height:100%;width:0%;background:#d48454}}
</style></head><body>
<div class="stage">
  <div class="tag">Swades Explainer</div>
  <h1 id="t"></h1>
  <div class="list" id="l"></div>
  <div class="bar"><div class="fill" id="f"></div></div>
</div>
<script>
const DUR = {int(duration_ms)};
const TITLE = {safe_t};
const BULLETS = {safe_b};
document.getElementById("t").textContent = TITLE;
const list = document.getElementById("l");
const nodes = BULLETS.map(txt => {{
  const d = document.createElement("div");
  d.className = "item";
  d.textContent = txt;
  list.appendChild(d);
  return d;
}});
window.__SCENE_META__ = {{ durationMs: DUR, ready: true }};
window.__SEEK__ = (tMs) => {{
  const p = Math.max(0, Math.min(1, tMs / Math.max(1, DUR)));
  document.getElementById("f").style.width = (p * 100).toFixed(2) + "%";
  const tp = Math.min(1, p * 4);
  document.getElementById("t").style.opacity = tp;
  document.getElementById("t").style.transform = `translateY(${{(1 - tp) * 14}}px)`;
  nodes.forEach((n, i) => {{
    const s = Math.max(0, Math.min(1, (p - (0.12 + i * 0.14)) * 5));
    n.style.opacity = s;
    n.style.transform = `translateY(${{(1 - s) * 16}}px)`;
  }});
}};
if (!window.__HEADLESS_CAPTURE__) {{
  const t0 = performance.now();
  const step = (now) => {{ window.__SEEK__((now - t0) % DUR); requestAnimationFrame(step); }};
  requestAnimationFrame(step);
}}
</script></body></html>"""


def _probe_media(ffprobe_bin, path):
    r = subprocess.run(
        [ffprobe_bin, "-v", "error", "-show_format", "-show_streams", "-of", "json", str(path)],
        capture_output=True, text=True, check=True,
    )
    return json.loads(r.stdout or "{}")


def _write_silence_wav(path, dur_sec, sample_rate=48000):
    nframes = max(1, int(dur_sec * sample_rate))
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(b"\x00\x00" * nframes)


def _synthesize_tts(text, out_wav, cache_dir, voice="", ffprobe_bin="ffprobe", ffmpeg_bin="ffmpeg"):
    norm = normalize_narration(text)
    key = hashlib.sha256(f"{norm}|{voice}".encode("utf-8")).hexdigest()[:24]
    cached = Path(cache_dir) / f"tts_{key}.wav"
    if cached.is_file() and cached.stat().st_size > 100:
        shutil.copy2(cached, out_wav)
        meta = _probe_media(ffprobe_bin, out_wav)
        dur_ms = int(float((meta.get("format") or {}).get("duration") or 0) * 1000)
        return "cache", dur_ms

    engine_used = "silence_fallback"
    raw_tmp = Path(cache_dir) / f"raw_{key}"

    if norm and shutil.which("espeak-ng"):
        try:
            subprocess.run(["espeak-ng", "-w", str(cached), norm], capture_output=True, check=True, timeout=20)
            engine_used = "espeak-ng"
        except Exception:
            pass

    if engine_used == "silence_fallback" and norm and shutil.which("edge-tts"):
        try:
            mp3_p = str(raw_tmp) + ".mp3"
            cmd = ["edge-tts", "--text", norm, "--write-media", mp3_p]
            if voice:
                cmd.extend(["--voice", voice])
            subprocess.run(cmd, capture_output=True, check=True, timeout=30)
            subprocess.run([ffmpeg_bin, "-y", "-i", mp3_p, "-ar", "48000", "-ac", "1", str(cached)], capture_output=True, check=True, timeout=20)
            engine_used = "edge-tts"
        except Exception:
            pass

    if engine_used == "silence_fallback":
        est_sec = max(2.0, min(45.0, len(norm) / 14.0))
        _write_silence_wav(cached, est_sec)

    shutil.copy2(cached, out_wav)
    meta = _probe_media(ffprobe_bin, out_wav)
    dur_ms = int(float((meta.get("format") or {}).get("duration") or 2.0) * 1000)
    return engine_used, dur_ms


def _proportional_word_timings(text, start_offset_ms, audio_ms):
    words = [w for w in normalize_narration(text).split(" ") if w]
    if not words:
        return []
    total_chars = sum(len(w) for w in words) or 1
    cur = float(start_offset_ms)
    out = []
    for w in words:
        w_ms = (len(w) / total_chars) * audio_ms
        out.append({"word": w, "start_ms": int(cur), "end_ms": int(cur + w_ms)})
        cur += w_ms
    return out


def _fmt_srt_time(ms):
    s, rem = divmod(max(0, int(ms)), 1000)
    m, s = divmod(s, 60)
    h, m = divmod(m, 60)
    return f"{h:02d}:{m:02d}:{s:02d},{rem:03d}"


def _write_srt(timings, srt_path):
    lines = []
    idx = 1
    for i in range(0, len(timings), 7):
        chunk = timings[i : i + 7]
        if not chunk:
            continue
        t0 = _fmt_srt_time(chunk[0]["start_ms"])
        t1 = _fmt_srt_time(chunk[-1]["end_ms"])
        txt = " ".join(c["word"] for c in chunk)
        lines.append(f"{idx}\n{t0} --> {t1}\n{txt}\n")
        idx += 1
    Path(srt_path).write_text("\n".join(lines), encoding="utf-8")


def _render_scene_ffmpeg_fallback(ffmpeg_bin, work, idx, sc_title, bullets, wav_path, dur_sec, width, height, fps, seg_mp4):
    """Pure-FFmpeg animated Swades-obsidian card renderer for hosts without Chromium/Playwright."""
    title_txt = work / f"title_{idx:02d}.txt"
    title_txt.write_text(str(sc_title or f"Scene {idx + 1}")[:70], encoding="utf-8")
    pad_x = int(width * 0.08)
    card_y = int(height * 0.14)
    card_w = int(width * 0.84)
    card_h = int(height * 0.72)
    bar_y = int(height * 0.90)
    f_title = 44 if width > height else 34
    f_bul = 24 if width > height else 20

    filters = [
        f"drawbox=x={pad_x}:y={card_y}:w={card_w}:h={card_h}:color=0x141414@0.95:t=fill",
        f"drawbox=x={pad_x}:y={card_y}:w={card_w}:h={card_h}:color=0x26262a:t=2",
        f"drawbox=x={pad_x}:y={bar_y}:w={card_w}:h=4:color=0x26262a:t=fill",
        f"drawbox=x={pad_x}:y={bar_y}:w='max(4,{card_w}*t/{dur_sec:.3f})':h=4:color=0xd48454:t=fill",
        f"drawtext=expansion=none:textfile='{title_txt}':fontcolor=0xffffff:fontsize={f_title}:x={pad_x + 36}:y={card_y + 44}:alpha='min(1,t/0.35)'",
    ]
    for bi, b in enumerate((bullets or [])[:4]):
        bf = work / f"bul_{idx:02d}_{bi}.txt"
        bf.write_text(f"- {str(b)[:68]}", encoding="utf-8")
        by = card_y + 125 + bi * (54 if width > height else 64)
        t_in = 0.25 + bi * 0.35
        filters.append(
            f"drawtext=expansion=none:textfile='{bf}':fontcolor=0xd48454:fontsize={f_bul}:x={pad_x + 42}:y={by}:alpha='if(lt(t,{t_in:.2f}),0,min(1,(t-{t_in:.2f})/0.3))'"
        )

    r = subprocess.run(
        [
            ffmpeg_bin, "-y",
            "-f", "lavfi", "-i", f"color=c=0x000000:s={width}x{height}:r={fps}:d={dur_sec:.3f}",
            "-i", str(wav_path),
            "-vf", ",".join(filters),
            "-af", "apad",
            "-t", f"{dur_sec:.3f}",
            "-c:v", "libx264", "-preset", "veryfast", "-crf", "21", "-pix_fmt", "yuv420p",
            "-r", str(fps), "-g", str(fps * 2),
            "-c:a", "aac", "-b:a", "128k", "-ar", "48000", "-ac", "2",
            str(seg_mp4),
        ],
        capture_output=True, text=True, timeout=60,
    )
    if r.returncode != 0:
        raise RuntimeError(f"ffmpeg fallback failed on scene {idx}: {(r.stderr or '')[-300:]}")


def setup(api):
    def render_explainer_video(a):
        ffmpeg_bin = os.environ.get("FFMPEG_BIN") or shutil.which("ffmpeg")
        ffprobe_bin = os.environ.get("FFPROBE_BIN") or shutil.which("ffprobe")
        if not ffmpeg_bin or not ffprobe_bin:
            raise api.ToolError("ffmpeg and ffprobe are required on PATH.")

        force_ff = str(a.get("renderer") or os.environ.get("SWADES_VIDEO_RENDERER") or "").lower() == "ffmpeg"
        sync_playwright = None
        if not force_ff:
            try:
                from playwright.sync_api import sync_playwright as _sp
                sync_playwright = _sp
            except ImportError:
                sync_playwright = None

        raw_scenes = a.get("scenes")
        if isinstance(raw_scenes, str):
            raw_scenes = json.loads(raw_scenes)
        if not isinstance(raw_scenes, list) or not raw_scenes:
            raise api.ToolError("scenes must be a non-empty list")
        if len(raw_scenes) > 12:
            raise api.ToolError("max 12 scenes per explainer video")

        title = str(a.get("title") or "Swades Explainer").strip()
        ratio = str(a.get("aspect_ratio") or "16:9").strip()
        width, height = (720, 1280) if ratio == "9:16" else (1280, 720)
        fps = max(15, min(60, int(a.get("fps") or 30)))
        burn_captions = bool(a.get("burn_captions", True))
        voice = str(a.get("voice") or "").strip()

        root = Path(os.environ.get("AGENT_ROOT") or os.getcwd()).resolve()
        slug = re.sub(r"[^a-z0-9_-]+", "_", title.lower()).strip("_") or "explainer"
        out_rel = str(a.get("output_path") or f"{slug}.mp4").strip()
        out_mp4 = (root / out_rel).resolve()
        if out_mp4 != root and root not in out_mp4.parents:
            raise api.ToolError("output_path must be inside workspace")
        out_mp4.parent.mkdir(parents=True, exist_ok=True)

        cache_dir = Path(tempfile.gettempdir()) / "swades_tts_cache"
        cache_dir.mkdir(parents=True, exist_ok=True)

        with tempfile.TemporaryDirectory(prefix="swades_vid_") as td:
            work = Path(td)
            segments = []
            all_timings = []
            tts_engines = []
            renderer_used = "ffmpeg_native"
            timeline_offset_ms = 0

            # Pre-synthesize all scene audio first (audio-first timeline)
            prepared = []
            for idx, sc in enumerate(raw_scenes):
                sc_title = str(sc.get("title") or f"Scene {idx + 1}")
                narr = str(sc.get("narration") or sc_title)
                min_ms = int(float(sc.get("min_duration_sec") or 3.0) * 1000)
                pad_ms = int(float(sc.get("tail_padding_sec") or 0.45) * 1000)

                wav_path = work / f"scene_{idx:02d}.wav"
                eng, audio_ms = _synthesize_tts(narr, wav_path, cache_dir, voice=voice, ffprobe_bin=ffprobe_bin, ffmpeg_bin=ffmpeg_bin)
                tts_engines.append(eng)
                dur_ms = max(min_ms, audio_ms + pad_ms)
                all_timings.extend(_proportional_word_timings(narr, timeline_offset_ms, audio_ms))
                timeline_offset_ms += dur_ms

                html = sc.get("html") or ""
                ok_html, _ = validate_scene_html(html)
                if not ok_html:
                    html = build_fallback_scene_html(sc_title, sc.get("bullets") or [narr[:110]], dur_ms, width, height)
                prepared.append((idx, sc_title, sc.get("bullets") or [narr[:110]], wav_path, dur_ms, html))

            # Try Playwright sandboxed virtual-clock renderer first; fall back to pure FFmpeg if unavailable
            pw_ok = False
            if sync_playwright is not None:
                try:
                    with sync_playwright() as pw:
                        browser = pw.chromium.launch(
                            headless=True,
                            args=["--disable-frame-rate-limit", "--disable-gpu-vsync", "--hide-scrollbars", "--mute-audio"],
                        )
                        try:
                            for idx, _st, _bul, wav_path, dur_ms, html in prepared:
                                dur_sec = dur_ms / 1000.0
                                seg_mp4 = work / f"seg_{idx:02d}.mp4"
                                ctx = browser.new_context(viewport={"width": width, "height": height}, device_scale_factor=1)
                                try:
                                    page = ctx.new_page()
                                    page.route("**/*", lambda route: route.continue_() if route.request.url.startswith(("data:", "about:")) else route.abort())
                                    page.add_init_script(_VIRTUAL_CLOCK_JS)
                                    page.set_content(html, wait_until="domcontentloaded")
                                    page.evaluate("() => document.fonts && document.fonts.ready")

                                    total_frames = max(1, math.ceil(dur_sec * fps))
                                    ff = subprocess.Popen(
                                        [
                                            ffmpeg_bin, "-y",
                                            "-f", "image2pipe", "-vcodec", "mjpeg", "-framerate", str(fps), "-i", "pipe:0",
                                            "-i", str(wav_path),
                                            "-af", "apad",
                                            "-t", f"{dur_sec:.3f}",
                                            "-c:v", "libx264", "-preset", "veryfast", "-crf", "21", "-pix_fmt", "yuv420p",
                                            "-r", str(fps), "-g", str(fps * 2),
                                            "-c:a", "aac", "-b:a", "128k", "-ar", "48000", "-ac", "2",
                                            str(seg_mp4),
                                        ],
                                        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    )
                                    for fi in range(total_frames):
                                        t_ms = (fi / fps) * 1000.0
                                        page.evaluate(
                                            """(tMs) => {
                                                if (window.__ADVANCE_CLOCK__) window.__ADVANCE_CLOCK__(tMs);
                                                if (window.__SEEK__) window.__SEEK__(tMs);
                                                for (const a of (document.getAnimations ? document.getAnimations() : [])) {
                                                    try { a.pause(); a.currentTime = tMs; } catch (_) {}
                                                }
                                            }""",
                                            t_ms,
                                        )
                                        ff.stdin.write(page.screenshot(type="jpeg", quality=92))
                                    ff.stdin.close()
                                    _, ff_err = ff.communicate(timeout=45)
                                    if ff.returncode != 0:
                                        raise api.ToolError(f"ffmpeg failed on scene {idx}: {ff_err.decode('utf-8', 'replace')[-300:]}")
                                    segments.append(seg_mp4)
                                finally:
                                    ctx.close()
                            pw_ok = True
                            renderer_used = "playwright_virtual_clock"
                        finally:
                            browser.close()
                except Exception:
                    segments.clear()
                    pw_ok = False

            if not pw_ok:
                for idx, sc_title, bullets, wav_path, dur_ms, _html in prepared:
                    seg_mp4 = work / f"seg_{idx:02d}.mp4"
                    _render_scene_ffmpeg_fallback(ffmpeg_bin, work, idx, sc_title, bullets, wav_path, dur_ms / 1000.0, width, height, fps, seg_mp4)
                    segments.append(seg_mp4)
                renderer_used = "ffmpeg_native"

            concat_txt = work / "concat.txt"
            concat_txt.write_text("\n".join(f"file '{s}'" for s in segments), encoding="utf-8")
            stitched = work / "stitched.mp4"
            subprocess.run(
                [ffmpeg_bin, "-y", "-f", "concat", "-safe", "0", "-i", str(concat_txt), "-c", "copy", str(stitched)],
                capture_output=True, check=True, timeout=45,
            )

            if burn_captions and all_timings:
                srt = work / "captions.srt"
                _write_srt(all_timings, srt)
                r_sub = subprocess.run(
                    [
                        ffmpeg_bin, "-y", "-i", str(stitched),
                        "-vf", f"subtitles={srt}",
                        "-c:v", "libx264", "-preset", "veryfast", "-crf", "21", "-pix_fmt", "yuv420p",
                        "-c:a", "copy", "-movflags", "+faststart", str(out_mp4),
                    ],
                    capture_output=True, text=True, timeout=60,
                )
                if r_sub.returncode != 0:
                    subprocess.run(
                        [ffmpeg_bin, "-y", "-i", str(stitched), "-c", "copy", "-movflags", "+faststart", str(out_mp4)],
                        capture_output=True, check=True, timeout=30,
                    )
            else:
                subprocess.run(
                    [ffmpeg_bin, "-y", "-i", str(stitched), "-c", "copy", "-movflags", "+faststart", str(out_mp4)],
                    capture_output=True, check=True, timeout=30,
                )

            final_meta = _probe_media(ffprobe_bin, out_mp4)
            final_dur = float((final_meta.get("format") or {}).get("duration") or 0)
            return json.dumps({
                "ok": True,
                "output_path": str(out_mp4.relative_to(root)),
                "scenes": len(segments),
                "duration_sec": round(final_dur, 2),
                "resolution": f"{width}x{height}",
                "fps": fps,
                "renderer": renderer_used,
                "tts_engines": sorted(set(tts_engines)),
                "size_bytes": out_mp4.stat().st_size,
            })

    api.tool(
        "render_explainer_video",
        "Render a multi-scene HTML+TTS narrated explainer video into a faststart MP4.",
        {
            "title": api.need("string"),
            "scenes": api.need("array"),
            "output_path": api.opt("string"),
            "aspect_ratio": api.opt("string"),
            "fps": api.opt("integer"),
            "burn_captions": api.opt("boolean"),
            "voice": api.opt("string"),
        },
        render_explainer_video,
    )
    api.prompt(PROMPT)
