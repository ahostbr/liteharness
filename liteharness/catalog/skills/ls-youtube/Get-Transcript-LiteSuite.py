"""Read a YouTube video's captions through LiteSuite's headless browser (the default transcript route).

YouTube now answers yt-dlp and youtube-transcript-api with "Sign in to confirm you're not a bot"
(Ryan 2026-12-14: "make that the default path for the skill, youtube killed yt-dlp"). A real browser
page still opens the video's own "Show transcript" panel, so this script:

  1. opens a HEADLESS LiteSuite browser session (`lst run browser action=create headless=true`;
     never a visible tab, never focused),
  2. reads the title, channel, length and caption tracks from the page's player response,
  3. clicks "Show transcript" and reads every segment with its timestamp,
  4. destroys the session, and writes markdown to <MediaRoot>/<video_id>/transcript.md and stdout.

Exit codes: 0 transcript written; 3 no transcript (no panel button, or the panel never filled);
4 LiteSuite's browser unreachable or not headless-capable (fall back to Get-YouTube.ps1).
Usage: python Get-Transcript-LiteSuite.py <url> [--media-root DIR] [--output FILE]
"""
import argparse
import json
import os
import re
import subprocess
import sys
import time

META_JS = (
    "(()=>{const p=window.ytInitialPlayerResponse||{};const d=p.videoDetails||{};"
    "const t=(((p.captions||{}).playerCaptionsTracklistRenderer||{}).captionTracks)||[];"
    "return JSON.stringify({title:d.title||'',author:d.author||'',len:+(d.lengthSeconds||0),"
    "tracks:t.map(x=>({lang:x.languageCode,kind:x.kind||'manual'}))})})()"
)

PANEL_JS = r"""(async () => {
  const sleep = ms => new Promise(r => setTimeout(r, ms));
  const exp = document.querySelector("tp-yt-paper-button#expand, #description-inline-expander #expand");
  if (exp) { exp.click(); await sleep(800); }
  const btn = [...document.querySelectorAll("button, ytd-button-renderer button")]
    .find(b => /show transcript/i.test(b.innerText || b.getAttribute("aria-label") || ""));
  if (!btn) return "NO_BUTTON";
  btn.click();
  let last = -1, stable = 0;
  for (let i = 0; i < 60; i++) {
    await sleep(500);
    const segs = document.querySelectorAll("ytd-transcript-segment-renderer, transcript-segment-view-model");
    if (segs.length > 0 && segs.length === last) { if (++stable >= 3) break; } else { stable = 0; }
    last = segs.length;
  }
  const segs = [...document.querySelectorAll("ytd-transcript-segment-renderer, transcript-segment-view-model")];
  if (!segs.length) return "TIMEOUT";
  window.__tx = JSON.stringify(segs.map(s => {
    const ts = s.querySelector(".segment-timestamp, [class*='timestamp']");
    const tx = s.querySelector(".segment-text, [class*='segment-text'], span.yt-core-attributed-string");
    let text = (tx ? tx.innerText : s.innerText).trim();
    let stamp = ts ? ts.innerText.trim() : "";
    if (!stamp) { const m = text.match(/^\s*(\d+:\d+(?::\d+)?)\s*/); if (m) { stamp = m[1]; text = text.slice(m[0].length); } }
    text = text.replace(/^\s*(\d+\s+(hours?|minutes?|seconds?),?\s*)+/i, "");  // the panel's spoken timestamp
    return [stamp, text.replace(/\s+/g, " ")];
  }));
  return "segments=" + segs.length;
})()"""


def lst(*args, timeout=120):
    r = subprocess.run(["lst", "run", "browser", *args], capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=timeout)
    return ((r.stdout or "") + (r.stderr or "")).strip()


def result(out):
    if not out.startswith("Result:"):
        raise RuntimeError(out[:300])
    val = json.loads(out[len("Result:"):].strip())
    return val


def video_id(url):
    m = re.search(r"(?:v=|youtu\.be/|shorts/|embed/)([A-Za-z0-9_-]{11})", url)
    if not m:
        sys.exit(f"Could not find a video id in {url}")
    return m.group(1)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("url")
    ap.add_argument("--media-root", default=os.path.join(os.path.expanduser("~"), ".litesuite", "youtube"))
    ap.add_argument("--output")
    a = ap.parse_args()
    vid = video_id(a.url)

    try:
        out = lst("action=create", f"url=https://www.youtube.com/watch?v={vid}", "headless=true")
    except (OSError, subprocess.SubprocessError) as e:
        print(f"LiteSuite browser unreachable ({e}); use Get-YouTube.ps1", file=sys.stderr)
        sys.exit(4)
    m = re.search(r'"session_id":\s*"([^"]+)"', out)
    if not m:
        print("LiteSuite browser unreachable: " + out[:300], file=sys.stderr)
        sys.exit(4)
    sid = m.group(1)
    try:
        if not re.search(r'"headless":\s*true', out):
            print("This LiteSuite has no headless browser; refusing a visible tab", file=sys.stderr)
            sys.exit(4)
        time.sleep(4)
        meta = json.loads(result(lst("action=execute_js", f"session_id={sid}", f"code={META_JS}")))
        status = result(lst("action=execute_js", f"session_id={sid}", f"code={PANEL_JS}", timeout=180))
        if not str(status).startswith("segments="):
            print(f"No transcript panel for {vid}: {status}", file=sys.stderr)
            sys.exit(3)
        segs = json.loads(result(lst("action=execute_js", f"session_id={sid}", "code=window.__tx")))
    finally:
        lst("action=destroy", f"session_id={sid}")

    en = [t for t in meta["tracks"] if t["lang"].startswith("en")]
    kind = "uploaded English captions" if any(t["kind"] == "manual" for t in en) else (
        "automatic English captions" if en else "captions (not English: " + ", ".join(t["lang"] for t in meta["tracks"][:3]) + ")")
    mins, secs = divmod(int(meta["len"]), 60)
    lines = [f"# {meta['title']}", "",
             f"- Channel: {meta['author']}",
             f"- Length: {mins}:{secs:02d}",
             f"- URL: https://www.youtube.com/watch?v={vid}",
             f"- Route: litesuite-browser (Show transcript panel; {kind} listed)",
             f"- Segments: {len(segs)}", "", "## Transcript", ""]
    lines += [f"[{ts}] {tx}" if ts else tx for ts, tx in segs]
    md = "\n".join(lines) + "\n"

    path = a.output or os.path.join(a.media_root, vid, "transcript.md")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(md)
    sys.stdout.reconfigure(encoding="utf-8")
    print(md)
    print(f"Transcript file: {path}")


if __name__ == "__main__":
    main()
