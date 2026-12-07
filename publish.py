"""
publish.py - Run after generate_video.py on GitHub Actions.

For every finished video in output/:
  1. create a GitHub Release with the MP4, thumbnail and meta.txt as assets
     (public repo -> the MP4 link downloads on a phone without logging in)
  2. post a Discord message (webhook) with the thumbnail, title, download link
     and meta.txt attached (to copy title/description/tags on the phone)
Scripts that failed (still in input/) are reported to Discord with a link to the run log.

Env: GH_TOKEN, GITHUB_REPOSITORY, GITHUB_SERVER_URL, GITHUB_RUN_ID (set by Actions),
     DISCORD_WEBHOOK_URL (repo secret; optional - skipped if empty)
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent
os.chdir(ROOT)
OUTPUT, INPUT = Path("output"), Path("input")
REPO = os.environ.get("GITHUB_REPOSITORY", "")
SERVER = os.environ.get("GITHUB_SERVER_URL", "https://github.com")
RUN_URL = f"{SERVER}/{REPO}/actions/runs/{os.environ.get('GITHUB_RUN_ID', '')}"
WEBHOOK = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()


def probe(path: Path) -> float:
    r = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                        "-of", "default=nw=1:nk=1", str(path)], capture_output=True, text=True)
    try:
        return float(r.stdout.strip())
    except ValueError:
        return 0.0


def meta_parts(meta: Path) -> tuple[str, str]:
    text = meta.read_text(encoding="utf-8")
    title = re.search(r"=== TITLE ===\n(.*?)\n", text)
    desc = re.search(r"=== DESCRIPTION ===\n(.*?)\n\n", text, re.S)
    return (title.group(1).strip() if title else meta.stem,
            desc.group(1).strip() if desc else "")


def discord(payload: dict, files: list[Path] | None = None) -> None:
    if not WEBHOOK:
        print("  DISCORD_WEBHOOK_URL not set - skip Discord")
        return
    for attempt in range(3):
        handles = [(f"files[{i}]", (p.name, open(p, "rb"))) for i, p in enumerate(files or [])]
        try:
            r = requests.post(WEBHOOK, data={"payload_json": json.dumps(payload)},
                              files=handles or None, timeout=60)
            if r.status_code == 429:
                time.sleep(float(r.json().get("retry_after", 2)) + 0.5)
                continue
            r.raise_for_status()
            print("  Discord: posted")
            return
        except Exception as e:
            print(f"  Discord error: {e}")
            time.sleep(3)
        finally:
            for _, (_, fh) in handles:
                fh.close()


def publish(mp4: Path) -> None:
    vid = mp4.stem
    meta, thumb = OUTPUT / f"{vid}_meta.txt", OUTPUT / f"{vid}_thumb.jpg"
    title, desc = meta_parts(meta) if meta.exists() else (vid, "")
    tag = f"{vid}-{time.strftime('%Y%m%d-%H%M')}"
    assets = [str(p) for p in (mp4, thumb, meta) if p.exists()]
    print(f"release {tag}")
    subprocess.run(["gh", "release", "create", tag, *assets, "--title", title[:120],
                    "--notes", f"{desc}\n\nRun: {RUN_URL}"], check=True)
    url = f"{SERVER}/{REPO}/releases/download/{tag}/{mp4.name}"
    dur = probe(mp4)
    size_mb = mp4.stat().st_size / 1e6
    embed = {
        "title": title[:250],
        "url": f"{SERVER}/{REPO}/releases/tag/{tag}",
        "description": (desc[:600] + ("…" if len(desc) > 600 else "")),
        "color": 0x00E5FF,
        "fields": [
            {"name": "MP4 をダウンロード", "value": f"[{mp4.name}]({url})", "inline": False},
            {"name": "長さ", "value": f"{int(dur // 60)}:{int(dur % 60):02d}", "inline": True},
            {"name": "サイズ", "value": f"{size_mb:.0f} MB", "inline": True},
        ],
    }
    files = [p for p in (thumb, meta) if p.exists()]
    if thumb.exists():
        embed["image"] = {"url": f"attachment://{thumb.name}"}
    discord({"content": "🎬 今日の動画ができました。リンクからMP4をダウンロードして内容を確認し、"
                        "YouTube アプリから投稿してください。タイトル・概要欄・タグは添付の meta.txt にあります。",
             "embeds": [embed]}, files)


def main() -> int:
    videos = sorted(OUTPUT.glob("*.mp4"))
    failed = sorted(INPUT.glob("*.json"))
    for mp4 in videos:
        try:
            publish(mp4)
        except Exception as e:
            print(f"publish failed for {mp4}: {e}")
            failed.append(mp4)
    if failed:
        names = "\n".join(f"- {p.name}" for p in failed)
        discord({"content": f"⚠️ 動画の作成に失敗しました:\n{names}\n"
                            f"台本は input/ に残っているので、翌朝の実行で自動的にやり直します。ログ: {RUN_URL}"})
    if not videos and not failed:
        print("nothing to publish")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
