"""Validate queue scripts and check footage queries.
usage:  python queue/check_script.py queue/01_x.json [more.json]      (structure only)
        python queue/check_script.py --media queue/01_x.json          (also query Pixabay/NASA)
Run from the repo root (D:/youtube). Uses PIXABAY_API_KEY from .env."""
import json, os, re, sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.chdir(Path(__file__).resolve().parent.parent)

def check(path, media):
    d = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    errs = []
    for k in ("video_id", "title", "description", "tags", "sources", "scenes"):
        if k not in d: errs.append(f"missing {k}")
    sc = d.get("scenes", [])
    words = sum(len(s.get("narration", "").split()) for s in sc)
    if not 15 <= len(sc) <= 17: errs.append(f"{len(sc)} scenes (need 15-17)")
    if not 470 <= words <= 500: errs.append(f"{words} words (need 470-500)")
    if len(d.get("title", "")) > 70: errs.append("title > 70 chars")
    if not 10 <= len(d.get("tags", [])) <= 15: errs.append("tags not 10-15")
    if not d.get("sources"): errs.append("no sources")
    stem = Path(path).stem
    if not re.fullmatch(r"\d\d_" + re.escape(d.get("video_id", "?")), stem): errs.append("file name != NN_<video_id>")
    qs = [s.get("query") for s in sc]
    if len(set(qs)) != len(qs): errs.append("duplicate query")
    for i, s in enumerate(sc, 1):
        for k in ("source", "query", "highlight_text", "narration"):
            if not str(s.get(k, "")).strip(): errs.append(f"scene {i}: missing {k}")
        if s.get("source") not in ("pixabay", "nasa"): errs.append(f"scene {i}: bad source")
        if len(s.get("highlight_text", "")) > 24: errs.append(f"scene {i}: highlight > 24 chars")
        n = len(s.get("narration", "").split())
        if not 22 <= n <= 40: errs.append(f"scene {i}: {n} words (need 22-40)")
        if re.search(r"[()\[\]]", s.get("narration", "")): errs.append(f"scene {i}: brackets in narration")
    print(f"{path}: {len(sc)} scenes, {words} words -> " + ("OK" if not errs else "FIX: " + "; ".join(errs)))
    if media:
        import fetch_media as m
        m.load_env(".env"); key = os.environ.get("PIXABAY_API_KEY", "")
        import requests
        for i, s in enumerate(sc, 1):
            if s["source"] == "pixabay":
                r = requests.get(m.PIXABAY_VIDEO_URL, params={"key": key, "q": s["query"], "per_page": 3, "safesearch": "true", "order": "popular"}, timeout=30).json()
                tags = " | ".join(h["tags"][:60] for h in r.get("hits", [])[:2])
                print(f"   {i:2d} pixabay '{s['query']}': {r.get('totalHits', 0)} hits  [{tags}]")
            else:
                hits = m.search_nasa(s["query"])
                print(f"   {i:2d} nasa '{s['query']}': {len(hits)} hits")
    return not errs

if __name__ == "__main__":
    media = "--media" in sys.argv
    ok = all([check(p, media) for p in sys.argv[1:] if p != "--media"])
    sys.exit(0 if ok else 1)
