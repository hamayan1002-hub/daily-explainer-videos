"""
fetch_media.py - Free stock media fetcher (Pixabay videos / NASA images) with cache.

- Pixabay Video API  : needs PIXABAY_API_KEY in .env (read with utf-8-sig for BOM safety)
- NASA Image Library : no key required
- Fallback chain     : full query -> single-word query -> other source -> FFmpeg dark gradient
- Cache              : assets/media_cache.json remembers downloaded files and which
                       media IDs were already used (per video and globally) so the same
                       clip is not reused inside one video and is avoided across videos.

All paths returned are RELATIVE (forward slashes) to the project root, which keeps
FFmpeg command lines free of Windows drive-letter colons / backslashes.
"""
from __future__ import annotations

import json
import os
import random
import re
import subprocess
import time
from pathlib import Path
from typing import Optional

import requests
from PIL import Image

Image.MAX_IMAGE_PIXELS = 400_000_000  # NASA originals can be very large

ROOT = Path(__file__).resolve().parent
ASSETS = Path("assets")
MEDIA_DIR = ASSETS / "media"
CACHE_FILE = ASSETS / "media_cache.json"

PIXABAY_VIDEO_URL = "https://pixabay.com/api/videos/"
NASA_SEARCH_URL = "https://images-api.nasa.gov/search"
HTTP_TIMEOUT = 30
UA = {"User-Agent": "free-video-maker/1.0"}

MAX_DOWNLOAD_BYTES = 60 * 1024 * 1024  # skip huge NASA ~orig files, fall back to ~large
MAX_UPSCALE = 1.25                     # image may be enlarged at most 1.25x to fill 1920x1080
MIN_ASPECT = 0.95                      # reject portrait images
# NASA results that are not "footage-like": maps, charts, logos, people at events ...
NASA_EXCLUDE = re.compile(
    r"\b(map|maps|mapping|chart|graph|plot|diagram|schematic|infographic|table|logo|emblem|"
    r"insignia|patch|poster|portrait|headshot|administrator|press|briefing|conference|"
    r"ceremony|award|meeting|visit|panel|signing|banner)\b", re.I)

STOPWORDS = {
    "the", "a", "an", "of", "and", "or", "in", "on", "at", "to", "for", "with",
    "from", "by", "is", "are", "how", "why", "what", "planet",
}


# --------------------------------------------------------------------------- env
def load_env(path: str | Path = ".env") -> dict:
    """Minimal .env loader. utf-8-sig strips the BOM that PowerShell's
    Out-File / Set-Content -Encoding utf8 adds on Windows PowerShell 5.1."""
    env: dict[str, str] = {}
    p = Path(path)
    if not p.exists():
        return env
    for line in p.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        env[k.strip()] = v.strip().strip('"').strip("'")
    for k, v in env.items():
        os.environ.setdefault(k, v)
    return env


def rel(p: Path | str) -> str:
    """Relative POSIX-style path for FFmpeg."""
    p = Path(p)
    try:
        p = p.resolve().relative_to(ROOT)
    except ValueError:
        pass
    return p.as_posix()


# ------------------------------------------------------------------------- cache
class MediaCache:
    def __init__(self, path: Path = CACHE_FILE):
        self.path = path
        self.data = {"files": {}, "used_global": {}, "used_by_video": {}, "rejected": []}
        if path.exists():
            try:
                self.data.update(json.loads(path.read_text(encoding="utf-8-sig")))
            except Exception:
                pass

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, indent=1, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self.path)

    def file_for(self, key: str) -> Optional[str]:
        f = self.data["files"].get(key)
        if f and Path(f).exists() and Path(f).stat().st_size > 0:
            return f
        return None

    def add_file(self, key: str, path: str) -> None:
        self.data["files"][key] = path
        self.save()

    def used_in_video(self, video_id: str, key: str) -> bool:
        return key in self.data["used_by_video"].get(video_id, [])

    def global_uses(self, key: str) -> int:
        return int(self.data["used_global"].get(key, 0))

    def mark_used(self, video_id: str, key: str) -> None:
        lst = self.data["used_by_video"].setdefault(video_id, [])
        if key not in lst:
            lst.append(key)
            self.data["used_global"][key] = self.global_uses(key) + 1
        self.save()

    def is_rejected(self, key: str) -> bool:
        return key in self.data.setdefault("rejected", [])

    def reject(self, key: str) -> None:
        """Remember media that failed the quality check so it is never downloaded again."""
        if not self.is_rejected(key):
            self.data["rejected"].append(key)
            self.save()

    def reset_video(self, video_id: str) -> None:
        """Forget per-video usage when a video is regenerated."""
        for key in self.data["used_by_video"].pop(video_id, []):
            n = self.global_uses(key) - 1
            if n > 0:
                self.data["used_global"][key] = n
            else:
                self.data["used_global"].pop(key, None)
        self.save()


# ---------------------------------------------------------------------- helpers
def _get(url: str, retries: int = 3, **kw) -> requests.Response:
    """GET with retries (NASA's server occasionally resets connections)."""
    last: Exception | None = None
    for i in range(retries):
        try:
            r = requests.get(url, timeout=HTTP_TIMEOUT, headers=UA, **kw)
            r.raise_for_status()
            return r
        except Exception as e:
            last = e
            time.sleep(1.5 * (i + 1))
    raise last  # type: ignore[misc]


def _download(url: str, dest: Path) -> bool:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".part")
    for attempt in range(3):
        res = _download_once(url, dest, tmp)
        if res == "ok":
            return True
        if res == "too_large":
            return False
        time.sleep(1.5 * (attempt + 1))
    return False


def _download_once(url: str, dest: Path, tmp: Path) -> str:
    try:
        with requests.get(url, stream=True, timeout=HTTP_TIMEOUT, headers=UA) as r:
            r.raise_for_status()
            size = int(r.headers.get("Content-Length") or 0)
            if size > MAX_DOWNLOAD_BYTES:
                print(f"    [download] skip ({size / 1e6:.0f} MB > limit)")
                return "too_large"
            with open(tmp, "wb") as f:
                for chunk in r.iter_content(1 << 16):
                    f.write(chunk)
        if tmp.stat().st_size < 1024:
            tmp.unlink(missing_ok=True)
            return "fail"
        tmp.replace(dest)
        return "ok"
    except Exception as e:
        print(f"    [download] failed: {e}")
        tmp.unlink(missing_ok=True)
        return "fail"


def image_quality_ok(path: str | Path) -> bool:
    """Reject images that would be visibly blurry at 1920x1080 (+16% Ken Burns zoom)
    or that are portrait-shaped (most of the picture would be cropped away)."""
    try:
        with Image.open(path) as im:
            w, h = im.size
    except Exception:
        return False
    if not w or not h:
        return False
    cover_scale = max(1920 / w, 1080 / h)
    ok = cover_scale <= MAX_UPSCALE and w / h >= MIN_ASPECT
    if not ok:
        print(f"    [quality] reject {w}x{h} (upscale x{cover_scale:.2f}, aspect {w / h:.2f})")
    return ok


def _single_word(query: str) -> str:
    words = [w for w in re.findall(r"[A-Za-z0-9]+", query)]
    content = [w for w in words if w.lower() not in STOPWORDS]
    pool = content or words
    return pool[0] if pool else query


def _order_candidates(cands: list[dict], cache: MediaCache, video_id: str) -> list[dict]:
    """Drop items already used in this video; prefer least-used globally,
    keep API relevance order otherwise (stable sort)."""
    fresh = [c for c in cands
             if not cache.used_in_video(video_id, c["key"]) and not cache.is_rejected(c["key"])]
    return sorted(fresh, key=lambda c: cache.global_uses(c["key"]))


# ---------------------------------------------------------------------- Pixabay
def search_pixabay(query: str, api_key: str) -> list[dict]:
    if not api_key:
        return []
    params = {
        "key": api_key, "q": query[:100], "per_page": 30,
        "safesearch": "true", "order": "popular",
    }
    try:
        r = _get(PIXABAY_VIDEO_URL, params=params)
        hits = r.json().get("hits", [])
    except Exception as e:
        print(f"    [pixabay] search error: {e}")
        return []
    out = []
    for h in hits:
        vids = h.get("videos") or {}
        chosen = None
        for size in ("large", "medium"):          # large.url may be "" -> medium
            v = vids.get(size) or {}
            if v.get("url"):
                chosen = v
                break
        if not chosen:
            continue
        w, hgt = int(chosen.get("width") or 0), int(chosen.get("height") or 0)
        if w and hgt and w <= hgt:                 # horizontal only
            continue
        if w and w < 1280:                         # HD only
            continue
        out.append({
            "key": f"pixabay:{h['id']}", "source": "pixabay", "type": "video",
            "url": chosen["url"], "ext": ".mp4",
            "credit": f"Pixabay video by {h.get('user', 'unknown')} ({h.get('pageURL', '')})",
        })
    return out


# ------------------------------------------------------------------------- NASA
def search_nasa(query: str) -> list[dict]:
    try:
        r = _get(NASA_SEARCH_URL, params={"media_type": "image", "q": query})
        items = r.json().get("collection", {}).get("items", [])
    except Exception as e:
        print(f"    [nasa] search error: {e}")
        return []
    out = []
    for it in items:
        data = (it.get("data") or [{}])[0]
        nid = data.get("nasa_id")
        if not nid or not it.get("href"):
            continue
        # skip maps, charts, logos, press-event / portrait photos, etc.
        meta_text = " ".join([data.get("title", "")] + [str(k) for k in data.get("keywords") or []])
        if NASA_EXCLUDE.search(meta_text):
            continue
        out.append({
            "key": f"nasa:{nid}", "source": "nasa", "type": "image",
            "collection": it["href"], "ext": ".jpg",
            "preview": ((it.get("links") or [{}])[0]).get("href"),
            "credit": f"NASA image '{data.get('title', nid)}' (images.nasa.gov, {nid})",
        })
    return out


def _nasa_urls(cand: dict) -> list[str]:
    """JPEG renditions from collection.json, largest first (~orig > ~large > ~medium)."""
    try:
        r = _get(cand["collection"])
        files = [f.replace("http://", "https://") for f in r.json()]
    except Exception:
        files = []
    urls = []
    for suffix in ("~orig.jpg", "~orig.jpeg", "~large.jpg", "~large.jpeg", "~medium.jpg"):
        for f in files:
            if f.lower().endswith(suffix):
                urls.append(f.replace(" ", "%20"))
    return urls


# --------------------------------------------------------------------- gradient
def make_gradient_bg(seconds: float = 12.0, tag: str = "default") -> str:
    """Dark, slowly moving gradient background video made only with FFmpeg."""
    out = MEDIA_DIR / f"gradient_{tag}.mp4"
    if out.exists() and out.stat().st_size > 0:
        return rel(out)
    out.parent.mkdir(parents=True, exist_ok=True)
    palettes = [
        ("0x0b1026", "0x1d0f3a", "0x05202b"),
        ("0x050b18", "0x12304a", "0x1a0a2a"),
        ("0x0d0d0d", "0x16213e", "0x0f3460"),
    ]
    c0, c1, c2 = random.choice(palettes)
    src = (f"gradients=s=1920x1080:r=30:d={seconds}:c0={c0}:c1={c1}:c2={c2}"
           f":nb_colors=3:speed=0.008:type=radial")
    cmd = ["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi", "-i", src,
           "-vf", "noise=alls=6:allf=t,vignette", "-c:v", "libx264", "-pix_fmt", "yuv420p",
           "-preset", "veryfast", "-crf", "20", rel(out)]
    res = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True)
    if res.returncode != 0:  # very old FFmpeg without `gradients`
        cmd = ["ffmpeg", "-y", "-loglevel", "error", "-f", "lavfi",
               "-i", f"color=c={c0}:s=1920x1080:r=30:d={seconds}",
               "-vf", "vignette", "-c:v", "libx264", "-pix_fmt", "yuv420p", rel(out)]
        subprocess.run(cmd, cwd=ROOT, check=True, capture_output=True)
    return rel(out)


# ------------------------------------------------------------------- main entry
class MediaFetcher:
    def __init__(self, video_id: str, pixabay_key: Optional[str] = None):
        load_env(ROOT / ".env")
        self.video_id = video_id
        self.pixabay_key = pixabay_key or os.environ.get("PIXABAY_API_KEY", "").strip()
        self.cache = MediaCache()
        if not self.pixabay_key:
            print("  [warn] PIXABAY_API_KEY not set - Pixabay scenes will use NASA/gradient fallback")

    def _search(self, source: str, query: str) -> list[dict]:
        if source == "pixabay":
            return search_pixabay(query, self.pixabay_key)
        return search_nasa(query)

    def _take(self, cands: list[dict]) -> Optional[dict]:
        for c in _order_candidates(cands, self.cache, self.video_id)[:10]:
            is_img = c["type"] == "image"
            path = self.cache.file_for(c["key"])
            if path and is_img and not image_quality_ok(path):
                self.cache.reject(c["key"])
                continue
            if not path:
                safe = re.sub(r"[^A-Za-z0-9_.-]", "_", c["key"])[:120]
                dest = MEDIA_DIR / c["source"] / f"{safe}{c['ext']}"
                urls = [c["url"]] if c.get("url") else _nasa_urls(c)
                low_quality = False
                for url in urls:
                    if not _download(url, dest):
                        continue          # e.g. ~orig too large -> try ~large
                    if is_img and not image_quality_ok(dest):
                        dest.unlink(missing_ok=True)
                        low_quality = True
                        break             # smaller renditions won't be better
                    path = rel(dest)
                    break
                if not path:
                    if low_quality:       # network failures are NOT remembered
                        self.cache.reject(c["key"])
                    continue
                self.cache.add_file(c["key"], path)
            self.cache.mark_used(self.video_id, c["key"])
            return {"type": c["type"], "path": path, "source": c["source"],
                    "key": c["key"], "credit": c["credit"]}
        return None

    def fetch(self, source: str, query: str, scene_index: int = 0) -> dict:
        """Always returns a usable media dict (never raises)."""
        source = (source or "pixabay").lower()
        if source not in ("pixabay", "nasa"):
            source = "pixabay"
        other = "nasa" if source == "pixabay" else "pixabay"
        word = _single_word(query)
        attempts = [(source, query)]
        if word.lower() != query.strip().lower():
            attempts.append((source, word))
        attempts += [(other, query)] + ([(other, word)] if word.lower() != query.strip().lower() else [])

        for src, q in attempts:
            try:
                cands = self._search(src, q)
                print(f"    [{src}] '{q}' -> {len(cands)} hits")
                got = self._take(cands) if cands else None
                if got:
                    return got
            except Exception as e:  # never stop the pipeline
                print(f"    [{src}] error: {e}")
            time.sleep(0.3)

        print("    [fallback] generating dark gradient background")
        try:
            path = make_gradient_bg(tag=str(scene_index % 3))
        except Exception as e:
            print(f"    [fallback] gradient failed ({e}); using solid color")
            path = ""
        return {"type": "gradient" if path else "color", "path": path,
                "source": "ffmpeg", "key": "gradient", "credit": ""}


if __name__ == "__main__":  # quick manual test: python fetch_media.py nasa "venus surface"
    import sys
    os.chdir(ROOT)
    src = sys.argv[1] if len(sys.argv) > 1 else "nasa"
    q = sys.argv[2] if len(sys.argv) > 2 else "Venus surface"
    print(MediaFetcher("manual_test").fetch(src, q))
