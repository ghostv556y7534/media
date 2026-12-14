import ipaddress
import os
import shutil
import socket
import subprocess
import tempfile
import threading
import uuid
from html.parser import HTMLParser
from urllib.error import HTTPError
from urllib.parse import urljoin, urlparse
from urllib.request import HTTPRedirectHandler, Request, build_opener

from flask import Flask, jsonify, request, send_file

MAX_PAGE_BYTES = 3 * 1024 * 1024
MEDIA_EXTENSIONS = {
    ".mp4": "MP4 Video", ".webm": "WebM Video", ".m3u8": "HLS Playlist",
    ".mpd": "MPEG-DASH Manifest", ".mp3": "MP3 Audio", ".m4a": "M4A Audio",
    ".aac": "AAC Audio", ".ogg": "Ogg Audio", ".wav": "WAV Audio",
    ".flac": "FLAC Audio", ".m4v": "M4V Video", ".mov": "QuickTime Video",
}
VIDEO_TYPES = {"MP4 Video", "WebM Video", "M4V Video", "QuickTime Video"}
AUDIO_TYPES = {"MP3 Audio", "M4A Audio", "AAC Audio", "Ogg Audio", "WAV Audio", "FLAC Audio"}

FFMPEG = shutil.which("ffmpeg")
MERGE_ENABLED = bool(FFMPEG) and os.environ.get("MSF_ENABLE_MERGE", "1") != "0"
WORK_DIR = tempfile.mkdtemp(prefix="msf_")
jobs = {}

app = Flask(__name__)


# ---------- scanning (same logic as the desktop version) ----------

def validate_public_url(url):
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return False, "Enter a valid http:// or https:// URL."
    if parsed.username or parsed.password:
        return False, "URLs containing embedded credentials are not supported."
    host = parsed.hostname.lower()
    if host == "localhost" or host.endswith(".localhost"):
        return False, "Localhost addresses are not scanned."
    try:
        records = socket.getaddrinfo(host, parsed.port or (443 if parsed.scheme == "https" else 80))
        for record in records:
            if not ipaddress.ip_address(record[4][0]).is_global:
                return False, "Private or local network addresses are not scanned."
    except (socket.gaierror, ValueError, OSError):
        return False, "The website address could not be resolved."
    return True, ""


class PublicRedirectHandler(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        ok, reason = validate_public_url(newurl)
        if not ok:
            raise HTTPError(newurl, code, reason, headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class MediaParser(HTMLParser):
    def __init__(self, page_url):
        super().__init__(convert_charrefs=True)
        self.page_url = page_url
        self.found = {}

    def add(self, raw_url, source):
        if not raw_url:
            return
        raw_url = raw_url.strip()
        if not raw_url or raw_url.startswith(("data:", "blob:", "javascript:")):
            return
        absolute = urljoin(self.page_url, raw_url)
        parsed = urlparse(absolute)
        if parsed.scheme not in ("http", "https"):
            return
        path = parsed.path.lower()
        kind = next((v for ext, v in MEDIA_EXTENSIONS.items() if path.endswith(ext)), None)
        if kind:
            self.found.setdefault(absolute, (kind, source))

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag in ("video", "audio", "source"):
            self.add(attrs.get("src"), tag)
            self.add(attrs.get("data-src"), tag + " data-src")
        if tag == "a":
            self.add(attrs.get("href"), "link")
        if tag == "meta":
            prop = (attrs.get("property") or attrs.get("name") or "").lower()
            if prop in ("og:video", "og:audio", "twitter:player:stream"):
                self.add(attrs.get("content"), "meta " + prop)
        for key in ("data-video", "data-stream", "data-hls", "data-src"):
            self.add(attrs.get(key), tag + " " + key)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)


def scan_page(url):
    ok, reason = validate_public_url(url)
    if not ok:
        raise ValueError(reason)
    opener = build_opener(PublicRedirectHandler())
    req = Request(url, headers={
        "User-Agent": "MediaStreamFinder/2.0",
        "Accept": "text/html,application/xhtml+xml",
    })
    with opener.open(req, timeout=15) as response:
        if response.headers.get_content_type() not in ("text/html", "application/xhtml+xml"):
            raise ValueError("That URL did not return an HTML webpage.")
        data = response.read(MAX_PAGE_BYTES + 1)
        if len(data) > MAX_PAGE_BYTES:
            raise ValueError("The webpage is larger than the 3 MB scan limit.")
        final_url = response.geturl()
    parser = MediaParser(final_url)
    parser.feed(data.decode("utf-8", errors="replace"))
    return sorted(
        [{"type": kind, "source": source, "url": media_url}
         for media_url, (kind, source) in parser.found.items()],
        key=lambda r: (r["type"], r["url"].lower()),
    )


# ---------- merging ----------

def merge_worker(job_id, video, audio):
    output = os.path.join(WORK_DIR, job_id + ".mp4")
    command = [
        FFMPEG, "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
        "-protocol_whitelist", "http,https,tcp,tls,crypto", "-i", video,
        "-protocol_whitelist", "http,https,tcp,tls,crypto", "-i", audio,
        "-map", "0:v:0", "-map", "1:a:0",
        "-c:v", "libx264", "-preset", "veryfast", "-crf", "23", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", output,
    ]
    try:
        done = subprocess.run(command, capture_output=True, text=True, timeout=7200)
        if done.returncode != 0:
            raise RuntimeError((done.stderr or "FFmpeg could not process the selected streams.")[-1500:])
        if not os.path.isfile(output) or os.path.getsize(output) == 0:
            raise RuntimeError("FFmpeg finished but no output MP4 was created.")
        jobs[job_id] = {"state": "done", "file": output}
    except subprocess.TimeoutExpired:
        jobs[job_id] = {"state": "error", "error": "Merge timed out after two hours."}
    except Exception as exc:
        jobs[job_id] = {"state": "error", "error": str(exc)}


@app.post("/api/scan")
def api_scan():
    url = ((request.get_json(silent=True) or {}).get("url") or "").strip()
    if not url:
        return jsonify(error="Enter a webpage URL first."), 400
    if "://" not in url:
        url = "https://" + url
    try:
        return jsonify(results=scan_page(url), videoTypes=sorted(VIDEO_TYPES), audioTypes=sorted(AUDIO_TYPES))
    except Exception as exc:
        return jsonify(error=str(exc)), 400


@app.get("/api/config")
def api_config():
    return jsonify(merge=MERGE_ENABLED, videoTypes=sorted(VIDEO_TYPES), audioTypes=sorted(AUDIO_TYPES))


@app.post("/api/merge")
def api_merge():
    if not MERGE_ENABLED:
        return jsonify(error="Merging is unavailable: FFmpeg is not installed or merging is disabled."), 400
    body = request.get_json(silent=True) or {}
    video, audio = body.get("video", ""), body.get("audio", "")
    if not video or not audio or video == audio:
        return jsonify(error="Choose one video URL and a different audio URL."), 400
    for u in (video, audio):
        ok, reason = validate_public_url(u)
        if not ok:
            return jsonify(error=reason), 400
    job_id = uuid.uuid4().hex
    jobs[job_id] = {"state": "running"}
    threading.Thread(target=merge_worker, args=(job_id, video, audio), daemon=True).start()
    return jsonify(job=job_id)


@app.get("/api/merge/<job_id>")
def api_merge_status(job_id):
    job = jobs.get(job_id)
    if not job:
        return jsonify(error="Unknown job."), 404
    return jsonify(state=job["state"], error=job.get("error"))


@app.get("/download/<job_id>")
def download(job_id):
    job = jobs.get(job_id)
    if not job or job.get("state") != "done":
        return jsonify(error="File not ready."), 404
    return send_file(job["file"], as_attachment=True, download_name="merged_video.mp4")


@app.get("/")
def index():
    return PAGE


PAGE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Media Stream Finder</title>
<style>
:root{--bg:#eef1f4;--panel:#fff;--ink:#14202b;--mute:#5b6b7a;--line:#d5dce3;--accent:#1f4fd8;--accent-ink:#fff;--bad:#b3261e;--chip:#e3e9f0}
@media (prefers-color-scheme:dark){:root{--bg:#10161d;--panel:#18212b;--ink:#e8eef4;--mute:#93a3b3;--line:#2b3846;--accent:#5b86ff;--accent-ink:#0b1220;--bad:#ff8a80;--chip:#243241}}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);font:16px/1.5 "Segoe UI",system-ui,sans-serif}
main{max-width:960px;margin:0 auto;padding:40px 20px 64px}
h1{font-size:2rem;margin:0 0 4px;letter-spacing:-.02em}
.sub{color:var(--mute);margin:0 0 28px}
form{display:flex;gap:10px}
input[type=text],select{font:inherit;color:var(--ink);background:var(--panel);border:1px solid var(--line);border-radius:6px;padding:11px 12px;width:100%}
button{font:inherit;font-weight:600;border:0;border-radius:6px;padding:11px 18px;background:var(--accent);color:var(--accent-ink);cursor:pointer}
button.quiet{background:var(--chip);color:var(--ink);padding:6px 12px;font-size:.875rem}
button:disabled{opacity:.55;cursor:wait}
:focus-visible{outline:3px solid var(--accent);outline-offset:2px}
#status{min-height:1.5em;margin:14px 0;color:var(--mute)}
#status.err{color:var(--bad)}
.bar{display:flex;align-items:center;gap:12px;margin:24px 0 8px}
.bar h2{font-size:1.1rem;margin:0}
.count{background:var(--chip);border-radius:99px;padding:2px 10px;font-size:.85rem}
.bar .push{margin-left:auto;display:flex;gap:8px}
.table{background:var(--panel);border:1px solid var(--line);border-radius:8px;overflow-x:auto}
table{border-collapse:collapse;width:100%}
th,td{text-align:left;padding:10px 14px;border-bottom:1px solid var(--line);vertical-align:top}
th{font-weight:600;color:var(--mute);font-size:.875rem}
tr:last-child td{border-bottom:0}
td.url{font:.85rem/1.4 ui-monospace,Consolas,monospace;word-break:break-all;min-width:260px}
td.act{white-space:nowrap}
.empty{padding:28px 14px;color:var(--mute)}
section.merge{margin-top:32px;background:var(--panel);border:1px solid var(--line);border-radius:8px;padding:20px}
section.merge h2{margin:0 0 4px;font-size:1.1rem}
section.merge p{margin:0 0 14px;color:var(--mute);font-size:.9rem}
.pair{display:grid;grid-template-columns:1fr 1fr;gap:12px;margin-bottom:14px}
label{display:block;font-size:.875rem;color:var(--mute);margin-bottom:4px}
a.dl{display:inline-block;margin-left:12px;color:var(--accent);font-weight:600}
@media (max-width:640px){form{flex-direction:column}.pair{grid-template-columns:1fr}}
</style>
</head>
<body>
<main>
  <h1>Media Stream Finder</h1>
  <p class="sub">Find audio and video URLs that a public webpage exposes in its HTML.</p>

  <form id="scan-form">
    <input type="text" id="url" placeholder="https://example.com/page" aria-label="Webpage URL" autocomplete="off" required>
    <button id="scan-btn" type="submit">Scan website</button>
  </form>
  <div id="status" role="status" aria-live="polite">Enter a public webpage URL to begin.</div>

  <div class="bar">
    <h2>Detected streams</h2><span class="count" id="count">0 found</span>
    <span class="push">
      <button class="quiet" id="export" type="button">Export .txt</button>
      <button class="quiet" id="clear" type="button">Clear</button>
    </span>
  </div>
  <div class="table">
    <table>
      <thead><tr><th>Type</th><th>Found in</th><th>Media URL</th><th></th></tr></thead>
      <tbody id="rows"><tr><td colspan="4" class="empty">No results yet.</td></tr></tbody>
    </table>
  </div>

  <section class="merge" id="merge" hidden>
    <h2>Merge video and audio</h2>
    <p>Combine one detected video and one detected audio stream into an MP4. Only use streams you own or have permission to save.</p>
    <div class="pair">
      <div><label for="vsel">Video</label><select id="vsel"></select></div>
      <div><label for="asel">Audio</label><select id="asel"></select></div>
    </div>
    <button id="merge-btn" type="button">Merge to MP4</button><span id="merge-out"></span>
  </section>
</main>

<script>
const $ = id => document.getElementById(id);
let results = [], types = {video: [], audio: []}, mergeOn = false;

function setStatus(msg, err){ const s = $("status"); s.textContent = msg; s.className = err ? "err" : ""; }

async function post(path, body){
  const r = await fetch(path, {method: "POST", headers: {"Content-Type": "application/json"}, body: JSON.stringify(body)});
  const data = await r.json();
  if (!r.ok) throw new Error(data.error || "Request failed.");
  return data;
}

function render(){
  $("count").textContent = results.length + " found";
  const tbody = $("rows");
  tbody.textContent = "";
  if (!results.length){
    tbody.innerHTML = '<tr><td colspan="4" class="empty">No results yet.</td></tr>';
  }
  results.forEach(r => {
    const tr = document.createElement("tr");
    [r.type, r.source].forEach(t => { const td = document.createElement("td"); td.textContent = t; tr.append(td); });
    const u = document.createElement("td"); u.className = "url"; u.textContent = r.url; tr.append(u);
    const a = document.createElement("td"); a.className = "act";
    const copy = document.createElement("button"); copy.className = "quiet"; copy.textContent = "Copy";
    copy.onclick = async () => { try { await navigator.clipboard.writeText(r.url); setStatus("URL copied to clipboard."); } catch { setStatus("Copy failed. Select the URL and copy it manually.", true); } };
    const open = document.createElement("a"); open.href = r.url; open.target = "_blank"; open.rel = "noopener noreferrer";
    const ob = document.createElement("button"); ob.className = "quiet"; ob.textContent = "Open"; ob.style.marginLeft = "6px";
    open.append(ob); a.append(copy, open); tr.append(a); tbody.append(tr);
  });
  fillMerge();
}

function fillMerge(){
  const v = results.filter(r => types.video.includes(r.type)), a = results.filter(r => types.audio.includes(r.type));
  const opts = list => list.map(r => { const o = document.createElement("option"); o.value = r.url; o.textContent = r.type + " — " + r.url.slice(0, 80); return o; });
  $("vsel").replaceChildren(...opts(v)); $("asel").replaceChildren(...opts(a));
  $("merge").hidden = !(mergeOn && v.length && a.length);
}

$("scan-form").addEventListener("submit", async e => {
  e.preventDefault();
  $("scan-btn").disabled = true; setStatus("Scanning webpage HTML…");
  try {
    const data = await post("/api/scan", {url: $("url").value});
    results = data.results; render();
    setStatus(results.length ? "Scan complete." : "No matching media URLs found in the page HTML.");
  } catch (err) { setStatus(err.message, true); }
  $("scan-btn").disabled = false;
});

$("clear").onclick = () => { results = []; render(); setStatus("Results cleared."); };

$("export").onclick = () => {
  if (!results.length){ setStatus("Scan a webpage before exporting.", true); return; }
  const text = results.map(r => `${r.type} | Found in: ${r.source}\n${r.url}\n`).join("\n");
  const a = document.createElement("a");
  a.href = URL.createObjectURL(new Blob([text], {type: "text/plain"})); a.download = "media_streams.txt"; a.click();
  URL.revokeObjectURL(a.href);
};

$("merge-btn").onclick = async () => {
  const out = $("merge-out"); out.textContent = "";
  $("merge-btn").disabled = true; setStatus("Merging streams. This can take a while…");
  try {
    const {job} = await post("/api/merge", {video: $("vsel").value, audio: $("asel").value});
    while (true){
      await new Promise(r => setTimeout(r, 2000));
      const s = await (await fetch("/api/merge/" + job)).json();
      if (s.state === "done"){
        setStatus("MP4 created.");
        const a = document.createElement("a"); a.className = "dl"; a.href = "/download/" + job; a.textContent = "Download MP4";
        out.append(a); break;
      }
      if (s.state === "error") throw new Error(s.error);
    }
  } catch (err) { setStatus(err.message, true); }
  $("merge-btn").disabled = false;
};

fetch("/api/config").then(r => r.json()).then(c => { mergeOn = c.merge; types = {video: c.videoTypes, audio: c.audioTypes}; });
</script>
</body>
</html>
"""

if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5000, debug=False)
