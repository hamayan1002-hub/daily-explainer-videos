"""
generate_video.py - Build a 1920x1080 / 30fps English explainer video from a script JSON.

Pipeline (per JSON):
  1. Per scene: edge-tts narration MP3 (+ sentence timings for subtitles)
  2. Per scene: background media (Pixabay video / NASA image / gradient fallback)
  3. Per scene: Pillow renders transparent PNGs (subtitles, highlight text)
  4. Per scene: FFmpeg builds a clip whose length = that scene's narration length
     (Ken Burns zoom for still images, highlight fade, timed subtitles)
  5. 3-second title intro clip
  6. Concatenate all clips (stream copy) + optional looping BGM at ~12% -> output/<id>.mp4
  7. output/<id>_meta.txt (title / description / tags / credits), JSON -> processed/

Usage:
  python generate_video.py                 # process every input/*.json
  python generate_video.py input/foo.json  # process one file
  options: --voice en-US-ChristopherNeural  --rate +0%  --keep-temp  --preset faster
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import time
import traceback
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter, ImageFont

ROOT = Path(__file__).resolve().parent
os.chdir(ROOT)  # every FFmpeg path below is relative to this folder
sys.path.insert(0, str(ROOT))

from fetch_media import MediaCache, MediaFetcher, load_env, make_gradient_bg  # noqa: E402

W, H, FPS = 1920, 1080, 30
INPUT, OUTPUT, PROCESSED, ASSETS = Path("input"), Path("output"), Path("processed"), Path("assets")
BGM = ASSETS / "bgm.mp3"
BGM_VOLUME = 0.12
INTRO_SEC = 3.0
LEAD_IN = 0.10     # silence before narration in each scene (TTS silence is trimmed first)
TAIL = 0.35        # breathing room after narration
TARGET_LUFS = -14.0  # YouTube playback loudness reference
TARGET_TP = -1.5
DEFAULT_VOICE = "en-US-AndrewNeural"

ACCENTS = [(255, 212, 0), (0, 229, 255)]  # yellow, cyan (alternating per scene)

# Windows fonts first, then Linux (GitHub Actions: apt fonts-liberation / fonts-dejavu)
# and the bundled OFL font in ./fonts (Anton = Impact-like headline face).
FONT_DIRS = [
    ROOT / "fonts",
    Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts",
    Path("/usr/share/fonts/truetype/liberation"),
    Path("/usr/share/fonts/truetype/liberation2"),
    Path("/usr/share/fonts/truetype/dejavu"),
]
FONT_SUB = ["arialbd.ttf", "LiberationSans-Bold.ttf", "segoeuib.ttf", "DejaVuSans-Bold.ttf"]
FONT_HL = ["impact.ttf", "Anton-Regular.ttf", "ariblk.ttf", "arialbd.ttf", "DejaVuSans-Bold.ttf"]
FONT_TITLE = ["ariblk.ttf", "LiberationSans-Bold.ttf", "segoeuib.ttf", "arialbd.ttf", "DejaVuSans-Bold.ttf"]


# =============================================================== small helpers
def log(msg: str) -> None:
    print(time.strftime("[%H:%M:%S] ") + msg, flush=True)


def run_ffmpeg(args: list[str]) -> None:
    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error"] + args
    res = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True,
                         encoding="utf-8", errors="replace")
    if res.returncode != 0:
        raise RuntimeError("FFmpeg failed:\n" + " ".join(cmd) + "\n" + res.stderr[-3000:])


def probe_duration(path: str | Path) -> float:
    res = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                          "-of", "default=nw=1:nk=1", Path(path).as_posix()],
                         cwd=ROOT, capture_output=True, text=True)
    try:
        return float(res.stdout.strip())
    except ValueError:
        return 0.0


def P(p: Path | str) -> str:
    """Relative, forward-slash path for FFmpeg (avoids C:\\ colon/backslash issues)."""
    return Path(p).as_posix()


def font(cands: list[str], size: int) -> ImageFont.FreeTypeFont:
    for name in cands:
        for d in FONT_DIRS:
            p = d / name
            if p.exists():
                return ImageFont.truetype(str(p), size)
    try:
        return ImageFont.truetype("DejaVuSans-Bold.ttf", size)
    except OSError:
        return ImageFont.load_default(size)


# ================================================================ TTS (edge-tts)
async def _tts(text: str, voice: str, rate: str, out: Path) -> list[tuple[float, float, str]]:
    import edge_tts
    comm = edge_tts.Communicate(text, voice, rate=rate, boundary="SentenceBoundary")
    marks: list[tuple[float, float, str]] = []
    with open(out, "wb") as f:
        async for ch in comm.stream():
            if ch["type"] == "audio":
                f.write(ch["data"])
            elif ch["type"] in ("SentenceBoundary", "WordBoundary"):
                marks.append((ch["offset"] / 1e7, ch["duration"] / 1e7, ch["text"]))
    return marks


TTS_CACHE = ASSETS / "tts_cache"
TTS_RETRY_WAITS = [3, 6, 10, 15, 25, 40]  # ~100s total: rides out short network drops


def synthesize(text: str, voice: str, rate: str, out: Path) -> list[tuple[float, float, str]]:
    """edge-tts with a disk cache (same text+voice+rate is never synthesized twice,
    so re-running after a network failure resumes quickly). The voice is never
    switched on failure, so every scene keeps the same narrator."""
    key = hashlib.sha1(f"{voice}|{rate}|{text}".encode("utf-8")).hexdigest()[:20]
    c_mp3, c_json = TTS_CACHE / f"{key}.mp3", TTS_CACHE / f"{key}.json"
    if c_mp3.exists() and c_json.exists() and c_mp3.stat().st_size > 1000:
        shutil.copyfile(c_mp3, out)
        return [tuple(m) for m in json.loads(c_json.read_text(encoding="utf-8"))]
    last = None
    for attempt in range(len(TTS_RETRY_WAITS) + 1):
        try:
            marks = asyncio.run(_tts(text, voice, rate, out))
            if out.exists() and out.stat().st_size > 1000:
                TTS_CACHE.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(out, c_mp3)
                c_json.write_text(json.dumps(marks), encoding="utf-8")
                return marks
        except Exception as e:
            last = e
        if attempt < len(TTS_RETRY_WAITS):
            wait = TTS_RETRY_WAITS[attempt]
            log(f"  edge-tts failed ({type(last).__name__ if last else 'empty audio'}), retry in {wait}s")
            time.sleep(wait)
    raise RuntimeError(f"edge-tts failed for text: {text[:60]}... ({last})")


def trim_silence(mp3: Path, wav: Path, marks: list) -> tuple[float, list]:
    """Cut edge-tts' built-in leading/trailing silence (~0.25s + ~0.35s per clip),
    which otherwise piles up into long dead air between scenes.
    Returns (new duration, marks shifted to the trimmed audio)."""
    dur = probe_duration(mp3)
    res = subprocess.run(["ffmpeg", "-hide_banner", "-nostats", "-i", P(mp3), "-af",
                          "silencedetect=n=-45dB:d=0.08", "-f", "null", "-"],
                         cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace")
    starts = [float(x) for x in re.findall(r"silence_start: ([\d.]+)", res.stderr)]
    ends = [float(x) for x in re.findall(r"silence_end: ([\d.]+)", res.stderr)]
    lead = ends[0] if starts and starts[0] < 0.01 and ends else 0.0
    tail = dur
    if starts and starts[-1] > lead and (len(ends) < len(starts) or ends[-1] >= dur - 0.02):
        tail = starts[-1]
    start = max(0.0, lead - 0.04)
    end = min(dur, tail + 0.10)
    if end - start < 0.3:  # detection went wrong; keep everything
        start, end = 0.0, dur
    run_ffmpeg(["-i", P(mp3), "-af", f"atrim=start={start:.3f}:end={end:.3f},asetpts=PTS-STARTPTS",
                "-ar", "48000", "-ac", "2", "-c:a", "pcm_s16le", P(wav)])
    shifted = [(max(0.0, s - start), d, t) for (s, d, t) in marks]
    return end - start, shifted


# ================================================================ subtitle timing
def _split_clauses(text: str, max_chars: int) -> list[str]:
    parts = re.split(r"(?<=[,;:])\s+|\s+(?=—)|(?<=—)\s+", text.strip())
    chunks: list[str] = []
    cur = ""
    for part in parts:
        cand = (cur + " " + part).strip()
        if len(cand) <= max_chars:
            cur = cand
            continue
        if cur:
            chunks.append(cur)
        if len(part) <= max_chars:
            cur = part
        else:  # break an over-long clause on words, balanced
            words = part.split()
            n = math.ceil(len(part) / max_chars)
            target = len(part) / n
            cur = ""
            for w in words:
                if cur and len(cur) + 1 + len(w) > target * 1.15:
                    chunks.append(cur)
                    cur = w
                else:
                    cur = (cur + " " + w).strip()
    if cur:
        chunks.append(cur)
    # avoid a tiny dangling last chunk
    if len(chunks) >= 2 and len(chunks[-1]) < 12 and len(chunks[-2]) + len(chunks[-1]) < max_chars * 1.25:
        chunks[-2] = chunks[-2] + " " + chunks.pop()
    return chunks


def subtitle_cues(narration: str, marks: list, audio_dur: float, max_chars: int = 84):
    """Return [(start, end, text)] relative to the start of the narration audio."""
    sentences = [(s, d, t) for (s, d, t) in marks if t and t.strip()]
    if not sentences:  # proportional fallback
        sents = [s for s in re.split(r"(?<=[.!?])\s+", narration.strip()) if s]
        total = sum(len(s) for s in sents) or 1
        t = 0.0
        sentences = []
        for s in sents:
            d = audio_dur * len(s) / total
            sentences.append((t, d, s))
            t += d
    cues = []
    for i, (start, dur, text) in enumerate(sentences):
        nxt = sentences[i + 1][0] if i + 1 < len(sentences) else max(audio_dur, start + dur)
        end_total = max(start + dur, min(nxt, start + dur + 0.6))
        chunks = _split_clauses(text, max_chars)
        total = sum(len(c) for c in chunks) or 1
        t = start
        for j, c in enumerate(chunks):
            d = dur * len(c) / total
            e = end_total if j == len(chunks) - 1 else t + d
            cues.append([t, e, c])
            t += d
    # close tiny gaps so subtitles don't flicker
    for a, b in zip(cues, cues[1:]):
        if 0 < b[0] - a[1] < 0.35:
            a[1] = b[0]
    return [tuple(c) for c in cues]


# ================================================================ Pillow overlays
def _wrap(draw: ImageDraw.ImageDraw, text: str, f, max_w: int, stroke: int) -> list[str]:
    lines, cur = [], ""
    for w in text.split():
        cand = (cur + " " + w).strip()
        if draw.textlength(cand, font=f) + stroke * 2 <= max_w or not cur:
            cur = cand
        else:
            lines.append(cur)
            cur = w
    if cur:
        lines.append(cur)
    if len(lines) in (2, 3):
        lines = _balance(draw, text.split(), f, len(lines), max_w - stroke * 2) or lines
    return lines


def _balance(draw, words: list[str], f, n: int, max_w: float) -> list[str] | None:
    """Split words into n lines with the most even widths (no 'one orphan word' lines).
    Score = widest line + spread, so we prefer narrow AND even blocks."""
    width = lambda ws: draw.textlength(" ".join(ws), font=f)  # noqa: E731
    best, best_score = None, float("inf")
    k = len(words)
    cuts = [(i,) for i in range(1, k)] if n == 2 else \
           [(i, j) for i in range(1, k - 1) for j in range(i + 1, k)]
    for c in cuts:
        bounds = (0,) + c + (k,)
        parts = [words[bounds[m]:bounds[m + 1]] for m in range(n)]
        ws = [width(p) for p in parts]
        if max(ws) > max_w:
            continue
        score = max(ws) + (max(ws) - min(ws)) * 0.5
        if score < best_score:
            best, best_score = [" ".join(p) for p in parts], score
    return best


def _fit(text: str, cands: list[str], size: int, min_size: int, max_w: int, max_lines: int, stroke_ratio: float):
    probe = ImageDraw.Draw(Image.new("RGBA", (10, 10)))
    while True:
        f = font(cands, size)
        stroke = max(2, int(size * stroke_ratio))
        lines = _wrap(probe, text, f, max_w, stroke)
        if len(lines) <= max_lines or size <= min_size:
            return f, lines, stroke, size
        size -= 4


def _draw_lines(img: Image.Image, lines: list[str], f, center_y: int, fill, stroke: int,
                stroke_fill=(0, 0, 0, 255), line_gap: float = 1.18, shadow: bool = True) -> None:
    draw = ImageDraw.Draw(img)
    asc, desc = f.getmetrics()
    lh = int((asc + desc) * line_gap)
    total_h = lh * len(lines)
    y0 = center_y - total_h // 2
    if shadow:
        sh = Image.new("RGBA", img.size, (0, 0, 0, 0))
        sd = ImageDraw.Draw(sh)
        for i, line in enumerate(lines):
            x = (img.width - sd.textlength(line, font=f)) / 2
            sd.text((x + 5, y0 + i * lh + 6), line, font=f, fill=(0, 0, 0, 170),
                    stroke_width=stroke, stroke_fill=(0, 0, 0, 170))
        img.alpha_composite(sh.filter(ImageFilter.GaussianBlur(radius=max(4, stroke))))
    for i, line in enumerate(lines):
        x = (img.width - draw.textlength(line, font=f)) / 2
        draw.text((x, y0 + i * lh), line, font=f, fill=fill, stroke_width=stroke, stroke_fill=stroke_fill)


def render_subtitle(text: str, out: Path) -> None:
    img = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    f, lines, stroke, size = _fit(text, FONT_SUB, 60, 44, 1640, 2, 0.085)
    asc, desc = f.getmetrics()
    block_h = int((asc + desc) * 1.18) * len(lines)
    _draw_lines(img, lines, f, H - 70 - block_h // 2, (255, 255, 255, 255), stroke, shadow=True)
    img.save(out)


def render_highlight(text: str, color: tuple, out: Path) -> None:
    img = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    f, lines, stroke, size = _fit(text, FONT_HL, 170, 80, 1700, 2, 0.06)
    _draw_lines(img, lines, f, int(H * 0.36), color + (255,), stroke, line_gap=1.05)
    img.save(out)


def render_shade(out: Path) -> None:
    """Bottom gradient so subtitles stay readable on any footage."""
    if out.exists():
        return
    img = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    px = img.load()
    start = int(H * 0.62)
    for y in range(start, H):
        a = int(175 * ((y - start) / (H - start)) ** 1.6)
        for x in range(W):
            px[x, y] = (0, 0, 0, a)
    img.save(out)


def render_title(title: str, accent: tuple, out: Path) -> None:
    img = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    f, lines, stroke, size = _fit(title, FONT_TITLE, 104, 56, 1560, 3, 0.04)
    asc, desc = f.getmetrics()
    lh = int((asc + desc) * 1.15)
    block_h = lh * len(lines)
    pad_x, pad_y = 90, 70
    panel_w = 1560 + pad_x * 2
    panel_h = block_h + pad_y * 2
    x0, y0 = (W - panel_w) // 2, (H - panel_h) // 2
    panel = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    pd = ImageDraw.Draw(panel)
    pd.rounded_rectangle((x0, y0, x0 + panel_w, y0 + panel_h), radius=28, fill=(5, 8, 20, 170))
    pd.rounded_rectangle((x0, y0, x0 + panel_w, y0 + 10), radius=5, fill=accent + (255,))
    img.alpha_composite(panel)
    _draw_lines(img, lines, f, H // 2 + 6, (255, 255, 255, 255), stroke, line_gap=1.15)
    img.save(out)


# ================================================================ FFmpeg clips
def background_inputs(media: dict, dur: float, frames: int, scene_idx: int, blur: bool = False):
    """Return (input_args, filter_chain_for_[0:v] -> [bg])."""
    t = media.get("type")
    path = media.get("path")
    post = ",setsar=1,format=yuv420p"
    if blur:
        post += ",boxblur=22:2,eq=brightness=-0.12:saturation=0.85"
    if t == "image" and path:
        # Ken Burns: slow zoom-in (upscale first so zoompan motion is smooth, no jitter)
        drift = ["iw/2-(iw/zoom/2)", "iw/2-(iw/zoom/2)+(iw/zoom/14)*on/{N}",
                 "iw/2-(iw/zoom/2)-(iw/zoom/14)*on/{N}"][scene_idx % 3].replace("{N}", str(frames))
        chain = (f"[0:v]scale=3840:2160:force_original_aspect_ratio=increase,crop=3840:2160,"
                 f"zoompan=z='1+0.16*on/{frames}':x='{drift}':y='ih/2-(ih/zoom/2)'"
                 f":d={frames}:s={W}x{H}:fps={FPS}{post}[bg]")
        return ["-i", path], chain
    if t in ("video", "gradient") and path:
        chain = (f"[0:v]scale={W}:{H}:force_original_aspect_ratio=increase,crop={W}:{H},"
                 f"fps={FPS},trim=duration={dur:.3f},setpts=PTS-STARTPTS{post}[bg]")
        return ["-stream_loop", "-1", "-i", path], chain
    chain = f"[0:v]fps={FPS}{post}[bg]"
    return ["-f", "lavfi", "-i", f"color=c=0x0b1026:s={W}x{H}:r={FPS}:d={dur:.3f}"], chain


def encode_args(dur: float, frames: int, preset: str) -> list[str]:
    return ["-r", str(FPS), "-frames:v", str(frames), "-t", f"{dur:.4f}",
            "-c:v", "libx264", "-preset", preset, "-crf", "20", "-pix_fmt", "yuv420p",
            "-c:a", "pcm_s16le", "-ar", "48000", "-ac", "2"]


def build_scene_clip(media: dict, audio: Path, dur: float, frames: int, shade: Path,
                     hl_png: Path | None, cues: list, sub_pngs: list[Path],
                     out: Path, idx: int, preset: str) -> None:
    bg_in, chain = background_inputs(media, dur, frames, idx)
    inputs = bg_in + ["-i", P(audio), "-i", P(shade)]
    filters = [chain, "[bg][2:v]overlay=0:0[v0]"]
    cur, n_in = "v0", 3
    if hl_png:
        inputs += ["-i", P(hl_png)]
        fo = max(0.6, dur - 0.55)
        filters.append(
            f"[{n_in}:v]loop=loop={frames}:size=1:start=0,setpts=N/({FPS}*TB),format=rgba,"
            f"fade=t=in:st=0.25:d=0.55:alpha=1,fade=t=out:st={fo:.3f}:d=0.45:alpha=1[hl]")
        filters.append(f"[{cur}][hl]overlay=0:0:shortest=0[vh]")
        cur, n_in = "vh", n_in + 1
    for k, ((s, e, _), png) in enumerate(zip(cues, sub_pngs)):
        inputs += ["-i", P(png)]
        filters.append(f"[{cur}][{n_in}:v]overlay=0:0:enable='between(t,{s:.3f},{e:.3f})'[s{k}]")
        cur, n_in = f"s{k}", n_in + 1
    delay = int(LEAD_IN * 1000)
    filters.append(f"[1:a]aresample=48000,aformat=sample_fmts=s16:channel_layouts=stereo,"
                   f"adelay={delay}|{delay},apad=whole_dur={dur:.4f}[a]")
    run_ffmpeg(inputs + ["-filter_complex", ";".join(filters), "-map", f"[{cur}]", "-map", "[a]"]
               + encode_args(dur, frames, preset) + [P(out)])


INTRO_VOICE_DELAY = 0.35  # title card appears first, then the voice reads it


def build_intro_clip(media: dict, title_png: Path, out: Path, preset: str,
                     voice_wav: Path | None = None, voice_dur: float = 0.0) -> float:
    """Title intro: at least INTRO_SEC long; stretched if the narrated title is longer.
    Returns the clip duration."""
    need = INTRO_VOICE_DELAY + voice_dur + 0.45 if voice_wav else 0.0
    frames = math.ceil(max(INTRO_SEC, need) * FPS)
    dur = frames / FPS
    bg_in, chain = background_inputs(media, dur, frames, 0, blur=True)
    if voice_wav:
        d = int(INTRO_VOICE_DELAY * 1000)
        a_in = ["-i", P(voice_wav)]
        a_chain = (f"[1:a]aresample=48000,aformat=sample_fmts=s16:channel_layouts=stereo,"
                   f"adelay={d}|{d},apad=whole_dur={dur:.4f}[a]")
    else:
        a_in = ["-f", "lavfi", "-t", f"{dur:.3f}", "-i", "anullsrc=r=48000:cl=stereo"]
        a_chain = "[1:a]aformat=sample_fmts=s16:channel_layouts=stereo[a]"
    inputs = bg_in + a_in + ["-i", P(title_png)]
    filters = [
        chain,
        f"[2:v]loop=loop={frames}:size=1:start=0,setpts=N/({FPS}*TB),format=rgba,"
        f"fade=t=in:st=0:d=0.4:alpha=1,fade=t=out:st={dur - 0.45:.3f}:d=0.4:alpha=1[t]",
        "[bg][t]overlay=0:0[v]",
        a_chain,
    ]
    run_ffmpeg(inputs + ["-filter_complex", ";".join(filters), "-map", "[v]", "-map", "[a]"]
               + encode_args(dur, frames, preset) + [P(out)])
    return dur


def _loudnorm_measure(inputs: list[str], graph: str, total: float) -> dict | None:
    """Pass 1 of two-pass loudnorm: measure the finished mix."""
    cmd = (["ffmpeg", "-hide_banner", "-nostats"] + inputs +
           ["-filter_complex", f"{graph};[mix]loudnorm=I={TARGET_LUFS}:TP={TARGET_TP}:LRA=11"
                               f":print_format=json[m]",
            "-map", "[m]", "-t", f"{total:.3f}", "-f", "null", "-"])
    res = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace")
    m = re.search(r"\{[^{}]*\"input_i\"[^{}]*\}", res.stderr)
    if res.returncode != 0 or not m:
        return None
    try:
        return json.loads(m.group(0))
    except ValueError:
        return None


def concat_and_mix(clips: list[Path], work: Path, out: Path, total: float) -> None:
    lst = work / "concat.txt"
    lst.write_text("".join(f"file '{c.name}'\n" for c in clips), encoding="utf-8")
    joined = work / "joined.mov"
    run_ffmpeg(["-f", "concat", "-safe", "0", "-i", P(lst), "-c", "copy", P(joined)])
    inputs = ["-i", P(joined)]
    if BGM.exists() and BGM.stat().st_size > 0:
        log(f"  mixing BGM ({BGM}) at {int(BGM_VOLUME * 100)}%")
        fade_st = max(0.0, total - 3.0)
        inputs += ["-stream_loop", "-1", "-i", P(BGM)]
        graph = (f"[1:a]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,"
                 f"volume={BGM_VOLUME},afade=t=in:st=0:d=1.5,afade=t=out:st={fade_st:.2f}:d=3[b];"
                 f"[0:a]aformat=sample_fmts=fltp:channel_layouts=stereo[n];"
                 f"[n][b]amix=inputs=2:duration=first:dropout_transition=0:normalize=0[mix]")
    else:
        graph = "[0:a]aformat=sample_fmts=fltp:channel_layouts=stereo[mix]"

    # Loudness: normalize to -14 LUFS / -1.5 dBTP (YouTube's reference; it only turns
    # loud videos down, never quiet ones up). Two-pass = accurate, linear gain.
    meas = _loudnorm_measure(inputs, graph, total)
    ln = f"loudnorm=I={TARGET_LUFS}:TP={TARGET_TP}:LRA=11"
    if meas:
        log(f"  loudness {meas['input_i']} LUFS -> {TARGET_LUFS} LUFS")
        ln += (f":measured_I={meas['input_i']}:measured_TP={meas['input_tp']}"
               f":measured_LRA={meas['input_lra']}:measured_thresh={meas['input_thresh']}"
               f":offset={meas['target_offset']}:linear=true")
    else:
        log("  loudness measure failed; using one-pass loudnorm")
    graph += f";[mix]{ln},aresample=48000[a]"
    run_ffmpeg(inputs + ["-filter_complex", graph, "-map", "0:v", "-map", "[a]",
                         "-t", f"{total:.3f}", "-c:v", "copy", "-c:a", "aac", "-b:a", "192k",
                         "-ar", "48000", "-movflags", "+faststart", P(out)])


# ================================================================ metadata
def write_meta(data: dict, credits: list[str], out: Path) -> None:
    tags = [str(t).strip() for t in data.get("tags", []) if str(t).strip()]
    tag_line, length = [], 0
    for t in tags:  # YouTube limit ~500 chars total
        if length + len(t) + 2 > 480:
            break
        tag_line.append(t)
        length += len(t) + 2
    uniq_credits = list(dict.fromkeys(c for c in credits if c))
    desc = data.get("description", "").strip()
    if uniq_credits:
        desc += "\n\nCredits / footage sources:\n" + "\n".join(f"- {c}" for c in uniq_credits)
        desc += "\nNarration: synthesized voice (Microsoft Edge TTS)."
    hashtags = " ".join("#" + re.sub(r"[^A-Za-z0-9]", "", t) for t in tags[:3] if re.sub(r"[^A-Za-z0-9]", "", t))
    text = (f"=== TITLE ===\n{data.get('title', '').strip()}\n\n"
            f"=== DESCRIPTION ===\n{desc}\n\n{hashtags}\n\n"
            f"=== TAGS ===\n{', '.join(tag_line)}\n")
    out.write_text(text, encoding="utf-8")


# ================================================================ main pipeline
def validate(data: dict, name: str) -> None:
    if not isinstance(data.get("scenes"), list) or not data["scenes"]:
        raise ValueError(f"{name}: 'scenes' must be a non-empty list")
    for i, s in enumerate(data["scenes"]):
        if not str(s.get("narration", "")).strip():
            raise ValueError(f"{name}: scene {i + 1} has empty 'narration'")


def process(json_path: Path, voice: str, rate: str, preset: str, keep_temp: bool) -> Path:
    data = json.loads(json_path.read_text(encoding="utf-8-sig"))
    validate(data, json_path.name)
    vid = re.sub(r"[^A-Za-z0-9_.-]", "_", data.get("video_id") or json_path.stem)
    voice = data.get("voice") or voice
    rate = data.get("rate") or rate
    work = ASSETS / "work" / vid
    if work.exists():
        shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True, exist_ok=True)
    png_dir = ASSETS / "png"
    png_dir.mkdir(parents=True, exist_ok=True)
    shade = png_dir / "shade.png"
    render_shade(shade)

    log(f"=== {vid}: {len(data['scenes'])} scenes, voice={voice} ===")
    MediaCache().reset_video(vid)
    fetcher = MediaFetcher(vid)

    clips: list[Path] = []
    credits: list[str] = []
    medias: list[dict] = []
    total = 0.0
    for i, sc in enumerate(data["scenes"]):
        n = i + 1
        log(f"[scene {n}] TTS")
        mp3 = work / f"scene_{n:02d}.mp3"
        marks = synthesize(sc["narration"].strip(), voice, rate, mp3)
        if probe_duration(mp3) <= 0:
            raise RuntimeError(f"scene {n}: could not read audio duration")
        audio = work / f"scene_{n:02d}.wav"
        a_dur, marks = trim_silence(mp3, audio, marks)
        frames = math.ceil((LEAD_IN + a_dur + TAIL) * FPS)
        dur = frames / FPS

        log(f"[scene {n}] media: {sc.get('source', 'pixabay')} / '{sc.get('query', '')}'")
        media = fetcher.fetch(sc.get("source", "pixabay"), sc.get("query") or data.get("title", "space"), i)
        if media["type"] == "image" and _bad_image(media["path"]):
            log(f"[scene {n}] image unreadable -> gradient")
            media = {"type": "gradient", "path": make_gradient_bg(tag=str(i % 3)), "credit": ""}
        medias.append(media)
        credits.append(media.get("credit", ""))

        cues = [(s + LEAD_IN, e + LEAD_IN, t) for (s, e, t) in subtitle_cues(sc["narration"], marks, a_dur)]
        sub_pngs = []
        for k, (_, _, txt) in enumerate(cues):
            p = work / f"sub_{n:02d}_{k:02d}.png"
            render_subtitle(txt, p)
            sub_pngs.append(p)
        hl_png = None
        if str(sc.get("highlight_text", "")).strip():
            hl_png = work / f"hl_{n:02d}.png"
            render_highlight(sc["highlight_text"].strip(), ACCENTS[i % 2], hl_png)

        log(f"[scene {n}] render clip {dur:.2f}s ({media['type']})")
        clip = work / f"scene_{n:02d}.mov"
        try:
            build_scene_clip(media, audio, dur, frames, shade, hl_png, cues, sub_pngs, clip, i, preset)
        except RuntimeError as e:
            if media["type"] in ("gradient", "color"):
                raise
            log(f"[scene {n}] media failed in FFmpeg, retry with gradient: {str(e)[-300:]}")
            media = {"type": "gradient", "path": make_gradient_bg(tag=str(i % 3)), "credit": ""}
            credits[-1] = ""
            build_scene_clip(media, audio, dur, frames, shade, hl_png, cues, sub_pngs, clip, i, preset)
        clips.append(clip)
        total += dur

    log("[intro] title card")
    title_png = work / "title.png"
    render_title(data.get("title", vid), ACCENTS[1], title_png)
    intro = work / "scene_00.mov"
    voice_wav, voice_dur = None, 0.0
    if data.get("intro_narration", True):  # read the title aloud (no silent opening)
        intro_text = str(data.get("intro_text") or data.get("title") or "").strip()
        if intro_text:
            mp3 = work / "intro.mp3"
            synthesize(intro_text, voice, rate, mp3)
            voice_wav = work / "intro.wav"
            voice_dur, _ = trim_silence(mp3, voice_wav, [])
    total += build_intro_clip(medias[0], title_png, intro, preset, voice_wav, voice_dur)
    clips.insert(0, intro)

    OUTPUT.mkdir(exist_ok=True)
    out_mp4 = OUTPUT / f"{vid}.mp4"
    log(f"[final] concat {len(clips)} clips -> {out_mp4} ({total:.1f}s)")
    concat_and_mix(clips, work, out_mp4, total)
    write_meta(data, credits, OUTPUT / f"{vid}_meta.txt")
    # thumbnail (title card frame) for Discord / YouTube
    run_ffmpeg(["-ss", "1.6", "-i", P(out_mp4), "-frames:v", "1", "-vf", "scale=1280:720",
                "-q:v", "3", P(OUTPUT / f"{vid}_thumb.jpg")])

    if not keep_temp:
        shutil.rmtree(work, ignore_errors=True)
    log(f"DONE {out_mp4}  ({probe_duration(out_mp4):.1f}s)")
    return out_mp4


def _bad_image(path: str) -> bool:
    try:
        with Image.open(path) as im:
            im.verify()
        return False
    except Exception:
        return True


def move_processed(json_path: Path) -> None:
    PROCESSED.mkdir(exist_ok=True)
    dest = PROCESSED / json_path.name
    if dest.exists():
        dest = PROCESSED / f"{json_path.stem}_{time.strftime('%Y%m%d_%H%M%S')}{json_path.suffix}"
    shutil.move(str(json_path), str(dest))
    log(f"moved {json_path} -> {dest}")


def main() -> int:
    load_env(ROOT / ".env")
    ap = argparse.ArgumentParser(description="Script JSON -> 1920x1080 explainer video")
    ap.add_argument("files", nargs="*", help="JSON files (default: input/*.json)")
    ap.add_argument("--voice", default=os.environ.get("TTS_VOICE", DEFAULT_VOICE))
    ap.add_argument("--rate", default=os.environ.get("TTS_RATE", "+0%"))
    ap.add_argument("--preset", default=os.environ.get("X264_PRESET", "faster"),
                    help="x264 preset (ultrafast..slow)")
    ap.add_argument("--keep-temp", action="store_true", help="keep assets/work/<id> for debugging")
    ap.add_argument("--no-move", action="store_true", help="leave JSON in input/ after success")
    args = ap.parse_args()

    for d in (INPUT, OUTPUT, PROCESSED, ASSETS):
        d.mkdir(exist_ok=True)
    files = [Path(f) for f in args.files] or sorted(INPUT.glob("*.json"))
    if not files:
        log("no JSON in input/")
        return 0
    failed = 0
    for f in files:
        try:
            f = f.resolve().relative_to(ROOT) if f.is_absolute() else f
        except ValueError:
            pass
        try:
            process(f, args.voice, args.rate, args.preset, args.keep_temp)
            if not args.no_move and f.parent.resolve() == INPUT.resolve():
                move_processed(f)
        except Exception as e:
            failed += 1
            log(f"ERROR {f}: {e}")
            traceback.print_exc()
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
