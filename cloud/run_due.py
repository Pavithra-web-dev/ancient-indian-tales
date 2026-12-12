#!/usr/bin/env python3
"""run_due.py - the daily cloud publisher (runs in GitHub Actions; channel settings come from env vars).

Every job is a folder jobs/<slug>/ with:
    meta.json    {"date": "2026-12-08", "title": ..., "description": ..., "tags": [...],
                  "privacy": "public", "category": "24", "made_for_kids": false,
                  "playlist": "PL... (optional)",
                  "video_asset": "<file> (optional: an already-rendered video stored on the
                                  GitHub release 'queued-videos'; then script.json is not needed)"}
    script.json  the story (format in pipeline/make_video.py) - images are generated here

Each run, oldest date first, up to MAX_PER_RUN jobs whose date has come (India time):
    1. get the video: download video_asset, or generate images + render from script.json
    2. upload to YouTube (description: {link:<slug>} -> that video's URL, {chapters} -> chapters)
    3. record it in state/uploaded.json, move the job's text files to done/<slug>/
The workflow then commits jobs/, done/ and state/.

    python cloud/run_due.py            # do it
    python cloud/run_due.py --dry-run  # list what is due, touch nothing
    python cloud/run_due.py --render-only <slug>   # render one job, no upload (testing)

Secrets come from environment variables: YT_TOKEN_JSON (contents of uploader/token.json),
CF_ACCOUNT_ID + CF_API_TOKEN (images), optional GEMINI_API_KEY, GH_TOKEN (release download).
"""
import datetime, json, os, shutil, subprocess, sys, time, traceback

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
JOBS = os.path.join(ROOT, "jobs")
DONE = os.path.join(ROOT, "done")
LEDGER = os.path.join(ROOT, "state", "uploaded.json")
LOG = os.path.join(ROOT, "state", "publish.log")
WORK = os.environ.get("RENDER_DIR", os.path.join(ROOT, "_render"))
MAX_PER_RUN = 4            # today's + tomorrow's videos (a long and a Short each)
GO_LIVE = json.loads(os.environ.get("GO_LIVE_JSON") or '{"long": "18:00", "short": "18:15", "comp": "18:00"}')   # India time; YouTube publishes them
AHEAD_DAYS = 1             # upload this many days early as private + scheduled
STOP_STARTING_AFTER = 4 * 3600   # seconds; leave time to finish inside the 340-min job limit
RELEASE = "queued-videos"
ARCHIVE = "published-longs"
SCOPES = ["https://www.googleapis.com/auth/youtube"]
IST = datetime.timezone(datetime.timedelta(hours=5, minutes=30))


def log(msg):
    line = f"{datetime.datetime.now(IST):%Y-%m-%d %H:%M} IST  {msg}"
    print(line, flush=True)
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def load(path, default):
    return json.load(open(path, encoding="utf-8-sig")) if os.path.exists(path) else default


def go_live_at(name, meta):
    """(publishAt UTC ISO string or None, India-time label). None = publish right away."""
    kind = "comp" if meta.get("compile") else ("long" if name.startswith("long") else "short")
    hhmm = meta.get("go_live", GO_LIVE[kind])
    h, m = map(int, hhmm.split(":"))
    d = datetime.date.fromisoformat(meta["date"])
    when = datetime.datetime(d.year, d.month, d.day, h, m, tzinfo=IST)
    if when - datetime.datetime.now(IST) < datetime.timedelta(minutes=20):
        return None, "now"
    return when.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),         when.strftime("%a %d %b, %I:%M %p IST")


def due_jobs(today, ledger):
    jobs = []
    for name in sorted(os.listdir(JOBS)) if os.path.isdir(JOBS) else []:
        meta = load(os.path.join(JOBS, name, "meta.json"), None)
        if not meta or name in ledger:
            continue
        ahead = (datetime.date.fromisoformat(today) + datetime.timedelta(days=AHEAD_DAYS)).isoformat()
        if meta.get("date", "9999") <= ahead:
            jobs.append((meta["date"], name, meta))
    jobs.sort()
    return jobs


def run(cmd, **kw):
    print("+", " ".join(cmd), flush=True)
    subprocess.run(cmd, check=True, **kw)


def probe_seconds(path):
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                          "-of", "default=nw=1:nk=1", path], capture_output=True, text=True)
    return float(out.stdout.strip())


def stamp(t):
    t = int(t)
    return f"{t // 3600}:{t % 3600 // 60:02d}:{t % 60:02d}" if t >= 3600 else f"{t // 60}:{t % 60:02d}"


def build_compilation(name, meta, out_dir, ledger):
    """Join already-published long videos (kept on release ARCHIVE) into one video."""
    parts, lines, t = [], [], 0.0
    for slug in meta["compile"]:
        run(["gh", "release", "download", ARCHIVE, "-p", f"{slug}.mp4", "-D", out_dir, "--clobber"])
        p = os.path.join(out_dir, f"{slug}.mp4")
        title = (meta.get("part_titles") or {}).get(slug) or ledger.get(slug, {}).get("title", slug)
        lines.append(f"{stamp(t)} {title.split('|')[0].strip()}")
        t += probe_seconds(p)
        parts.append(p)
    lst = os.path.join(out_dir, "parts.txt")
    with open(lst, "w", encoding="utf-8") as f:
        f.writelines(f"file '{os.path.basename(p)}'\n" for p in parts)
    out = os.path.join(out_dir, "compilation.mp4")
    run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", "-f", "concat", "-safe", "0",
         "-i", "parts.txt", "-c", "copy", "-movflags", "+faststart", "compilation.mp4"], cwd=out_dir)
    log(f"  {name}: joined {len(parts)} parts, {stamp(t)} long")
    return out, "\n".join(lines)


def archive_long(name, video):
    """Keep a copy of each long video on release ARCHIVE so compilations can join them later."""
    try:
        if subprocess.run(["gh", "release", "view", ARCHIVE], capture_output=True).returncode:
            run(["gh", "release", "create", ARCHIVE, "--title", "Published long videos",
                 "--notes", "Copies of uploaded long videos, joined into monthly compilations."])
        named = os.path.join(os.path.dirname(video), f"{name}.mp4")
        if os.path.abspath(named) != os.path.abspath(video):
            shutil.copy(video, named)
        run(["gh", "release", "upload", ARCHIVE, named, "--clobber"])
    except Exception as e:
        log(f"  {name}: could not archive for compilations ({e})")


def notify(title, body):
    """Open (and close) a GitHub issue: the repo owner gets an email and a GitHub-app notification."""
    if not os.environ.get("GH_TOKEN"):
        return
    try:
        owner = os.environ.get("GITHUB_REPOSITORY_OWNER", "")
        body = f"{body}\n\n@{owner}" if owner else body   # the mention makes sure it notifies
        out = subprocess.run(["gh", "issue", "create", "--title", title, "--body", body],
                             capture_output=True, text=True, check=True).stdout.strip()
        subprocess.run(["gh", "issue", "close", out.split("/")[-1]], capture_output=True)
    except Exception as e:
        log(f"  notification skipped: {e}")


LOGIN_TITLE = "🔑 YouTube login expired - run reconnect_youtube.py"


def login_issue(open_it):
    """Keep ONE open issue while the YouTube login is broken (one phone alert, not one per run)."""
    if not os.environ.get("GH_TOKEN"):
        return
    try:
        nums = subprocess.run(["gh", "issue", "list", "--state", "open", "--search", "YouTube login expired in:title",
                               "--json", "number", "--jq", ".[].number"],
                              capture_output=True, text=True).stdout.split()
        if open_it and not nums:
            notify_body = ("Uploads are paused because Google ended the YouTube login.\n\n"
                           "On any laptop follow tools/NEW-LAPTOP.md in the Tamil repo (reconnect_youtube.py).\n"
                           "Pick theriyamapoita@gmail.com. Videos catch up automatically after that.")
            owner = os.environ.get("GITHUB_REPOSITORY_OWNER", "")
            subprocess.run(["gh", "issue", "create", "--title", LOGIN_TITLE,
                            "--body", notify_body + (f"\n\n@{owner}" if owner else "")], capture_output=True)
        if not open_it:
            for n in nums:
                subprocess.run(["gh", "issue", "close", n, "--comment", "Login works again."], capture_output=True)
    except Exception as e:
        log(f"  login issue skipped: {e}")


class NotReady(Exception):
    pass


VOICE = os.path.join(ROOT, "voice")
AUDIO_EXT = (".m4a", ".mp3", ".wav", ".aac", ".ogg", ".opus", ".amr", ".3gp", ".flac", ".webm", ".mp4")
VOICE_FALLBACK_DAYS = 2   # a long video waits this many days past its date for a recording, then uses the AI voice
REPO_URL = "https://github.com/" + os.environ.get("GITHUB_REPOSITORY", "Pavithra-web-dev/tamil-kadhai-auto")


def voice_files():
    if not os.path.isdir(VOICE):
        return []
    return [f for f in os.listdir(VOICE) if f.lower().endswith(AUDIO_EXT)]


def find_voice(name):
    for f in voice_files():
        if os.path.splitext(f)[0] == name:
            return os.path.join(VOICE, f)
    return None


def waiting_for_voice(ledger):
    out = []
    if not os.path.isdir(JOBS):
        return out
    for n in os.listdir(JOBS):
        m = load(os.path.join(JOBS, n, "meta.json"), {})
        if m.get("voice") == "human" and n not in ledger and not find_voice(n):
            out.append((m.get("date", ""), n, m))
    return sorted(out)


def assign_recordings(ledger):
    """Recordings uploaded with any file name: match by job name or MMDD in the name, otherwise
    give them, oldest upload first, to the waiting long videos in date order."""
    waiting = waiting_for_voice(ledger)
    names = {n for _, n, _ in waiting}
    loose = [f for f in voice_files() if os.path.splitext(f)[0] not in
             (set(os.listdir(JOBS)) if os.path.isdir(JOBS) else set())]
    def uploaded_at(f):
        r = subprocess.run(["git", "log", "--format=%ct", "-1", "--", os.path.join("voice", f)],
                           capture_output=True, text=True, cwd=ROOT)
        return int(r.stdout.strip() or 0)
    loose.sort(key=uploaded_at)
    for f in list(loose):
        hit = next((n for n in names if n in f or n.split("-")[1] in f), None)
        if hit:
            loose.remove(f); names.discard(hit); _rename(f, hit)
    for (_, n, _) in waiting:
        if n in names and loose:
            _rename(loose.pop(0), n); names.discard(n)


def _rename(f, name):
    new = name + os.path.splitext(f)[1].lower()
    os.replace(os.path.join(VOICE, f), os.path.join(VOICE, new))
    log(f"  recording {f} -> {new}")


def reading_script(name):
    s = load(os.path.join(JOBS, name, "script.json"), {})
    parts = []
    for b in s.get("beats", []):
        if b.get("chapter"):
            parts.append(f"\n### 🔸 {b['chapter']}  _(2 second pause)_\n")
        parts.append(b["text"].strip())
    return "\n\n".join(parts)


def ask_for_voice(ledger, today):
    """Open one issue per long video that needs the creator's recording (within the next 9 days)."""
    if not os.environ.get("GH_TOKEN"):
        return
    soon = (datetime.date.fromisoformat(today) + datetime.timedelta(days=9)).isoformat()
    for date, n, m in waiting_for_voice(ledger):
        marker = os.path.join(JOBS, n, ".voice-asked")
        if date > soon or os.path.exists(marker):
            continue
        words = len(reading_script(n).split())
        body = (f"**Posts on {date}** · about {max(1, round(words / 95))} min of reading\n\n"
                f"1. Open your phone's voice recorder, quiet room, phone 15 cm from your mouth.\n"
                f"2. Read the text below slowly, like telling a story to family. "
                f"Take a short breath between paragraphs; pause 2 seconds at each 🔸 heading.\n"
                f"3. Small mistakes are fine - keep going, don't restart.\n"
                f"4. Upload the recording here: {REPO_URL}/upload/main/voice "
                f"(any file name; record in date order). Then press **Commit changes**.\n\n"
                f"Title: {m.get('title', '')}\n\n---\n\n{reading_script(n)}")
        try:
            owner = os.environ.get("GITHUB_REPOSITORY_OWNER", "")
            subprocess.run(["gh", "issue", "create", "--title", f"🎙️ Record: {date} · {n}",
                            "--body", body[:64000] + (f"\n\n@{owner}" if owner else "")],
                           capture_output=True, text=True, check=True)
            open(marker, "w").write(today)
            log(f"  asked for your recording: {n}")
        except Exception as e:
            log(f"  recording request skipped: {e}")


def close_voice_issue(name):
    try:
        r = subprocess.run(["gh", "issue", "list", "--state", "open", "--search", f"{name} in:title",
                            "--json", "number", "-q", ".[].number"], capture_output=True, text=True)
        for num in r.stdout.split():
            subprocess.run(["gh", "issue", "close", num, "-c", "Recording used - video is live."],
                           capture_output=True)
    except Exception:
        pass


def build_video(name, meta, ledger=None):
    """Return (video_path, chapters_text) for a job."""
    job_dir = os.path.join(JOBS, name)
    out_dir = os.path.join(WORK, name)
    os.makedirs(out_dir, exist_ok=True)
    if meta.get("compile"):
        return build_compilation(name, meta, out_dir, ledger or {})
    if meta.get("video_asset"):
        # Never again: old pre-rendered videos have no pictures. Every video is built
        # fresh from script.json with AI pictures, or it waits in the queue.
        raise NotReady(f"{name}: has an old pre-rendered video_asset (no pictures) - "
                       "needs a script.json; kept in the queue, NOT posted")
    script = os.path.join(job_dir, "script.json")
    if not os.path.exists(script):
        raise NotReady(f"{name}: no script.json yet - kept in the queue")
    shutil.copy(script, os.path.join(out_dir, "script.json"))
    s = os.path.join(out_dir, "script.json")
    if meta.get("voice") == "human":
        rec = find_voice(name)
        late = (datetime.datetime.now(IST).date() - datetime.date.fromisoformat(meta["date"])).days
        if rec:
            cfg = json.load(open(s, encoding="utf-8"))
            cfg["voice_file"] = os.path.abspath(rec)
            json.dump(cfg, open(s, "w", encoding="utf-8"), ensure_ascii=False)
            log(f"  {name}: using YOUR recording {os.path.basename(rec)}")
        elif late < VOICE_FALLBACK_DAYS:
            raise NotReady(f"{name}: waiting for your voice recording (AI voice after "
                           f"{VOICE_FALLBACK_DAYS} days late)")
        else:
            log(f"  {name}: no recording {late} days after its date - using the AI voice")
    py = sys.executable
    try:
        run([py, os.path.join(ROOT, "pipeline", "gen_image.py"), "fill", s])
    except subprocess.CalledProcessError:
        # Never publish a video without pictures: leave it queued for the next run.
        raise NotReady(f"{name}: no pictures could be made (Cloudflare free limit?) - kept in the queue")
    run([py, os.path.join(ROOT, "pipeline", "make_video.py"), s])
    try:
        make_thumbnail(s, meta, out_dir)
    except Exception as e:
        log(f"  {name}: thumbnail skipped ({e})")
    ch_path = os.path.join(out_dir, "out", "chapters.txt")
    chapters = open(ch_path, encoding="utf-8").read().strip() if os.path.exists(ch_path) else ""
    return os.path.join(out_dir, "out", "video.mp4"), chapters


def make_thumbnail(script_path, meta, out_dir):
    """Long videos only: a 1280x720 thumbnail from the strongest picture + 2-3 big Tamil words.
    meta: "thumb_text" (<=3 words, NOT a copy of the title), optional "thumb_beat" (beat index)."""
    s = json.load(open(script_path, encoding="utf-8"))
    if s.get("format") == "short":
        return
    beats = s.get("beats", [])
    idx = int(meta.get("thumb_beat", 0))
    imgs = [b.get("image") for b in beats if b.get("image") and os.path.exists(b["image"])]
    pick = beats[idx].get("image") if idx < len(beats) else None
    pick = pick if pick and os.path.exists(pick) else (imgs[0] if imgs else None)
    if not pick:
        return
    text = (meta.get("thumb_text") or "").strip()
    font = os.environ.get("CAPTION_FONT", "Noto Sans Tamil")
    ass = os.path.join(out_dir, "thumb.ass")
    lines = text.replace("\\n", "\n").split("\n")
    body = "\\N".join(l.strip() for l in lines if l.strip())
    with open(ass, "w", encoding="utf-8") as f:
        f.write("[Script Info]\nScriptType: v4.00+\nPlayResX: 1280\nPlayResY: 720\n\n"
                "[V4+ Styles]\nFormat: Name, Fontname, Fontsize, PrimaryColour, OutlineColour, "
                "BackColour, Bold, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV\n"
                f"Style: T,{font},118,&H0000F0FF,&H00000000,&H96000000,1,1,9,4,1,40,40,46\n\n"
                "[Events]\nFormat: Layer, Start, End, Style, Text\n"
                f"Dialogue: 0,0:00:00.00,0:00:05.00,T,{body}\n")
    out = os.path.join(out_dir, "thumb.jpg")
    vf = ("scale=1280:720:force_original_aspect_ratio=increase,crop=1280:720,"
          "eq=contrast=1.12:saturation=1.25,vignette=PI/5")
    if body:
        vf += ",subtitles=thumb.ass"
    run(["ffmpeg", "-y", "-loglevel", "error", "-i", os.path.abspath(pick), "-vf", vf,
         "-frames:v", "1", "-q:v", "3", "thumb.jpg"], cwd=out_dir)


def youtube():
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build
    info = (os.environ.get("YT_TOKEN_JSON") or "").strip().lstrip("﻿")
    if not info:
        raise SystemExit("YT_TOKEN_JSON secret is missing")
    try:
        data = json.loads(info)
    except ValueError:  # say what's wrong without printing the secret
        raise SystemExit(f"YT_TOKEN_JSON is not the token.json file's text: {len(info)} characters, "
                         f"starts with '{{': {info.startswith('{')}, "
                         f"has refresh_token: {'refresh_token' in info}")
    creds = Credentials.from_authorized_user_info(data, SCOPES)
    if not creds.valid:
        creds.refresh(Request())
    return build("youtube", "v3", credentials=creds, cache_discovery=False)


def upload(yt, name, meta, video, chapters, ledger):
    from googleapiclient.http import MediaFileUpload
    desc = meta.get("description", "")
    for folder, info in ledger.items():
        desc = desc.replace("{link:" + folder + "}", info["url"])
    if "{chapters}" in desc:
        desc = desc.replace("{chapters}", chapters)
    elif chapters and meta.get("add_chapters", True):
        desc = desc.rstrip() + "\n\n" + chapters
    footer = (os.environ.get("DESC_FOOTER") or "").strip()   # repo variable: affiliate / sponsor lines
    if footer and footer not in desc:
        desc = desc.rstrip() + "\n\n" + footer.replace("\\n", "\n")
    if "{link:" in desc:
        log(f"  {name}: a {{link:...}} target isn't uploaded yet; removing that line")
        desc = "\n".join(l for l in desc.splitlines() if "{link:" not in l)
    body = {
        "snippet": {"title": meta["title"][:100], "description": desc[:5000],
                    "tags": meta.get("tags", []), "categoryId": str(meta.get("category", "24")),
                    "defaultLanguage": os.environ.get("VIDEO_LANG", "ta"), "defaultAudioLanguage": os.environ.get("VIDEO_LANG", "ta")},
        "status": {"privacyStatus": meta.get("privacy", "public"),
                   "selfDeclaredMadeForKids": bool(meta.get("made_for_kids", False))},
    }
    publish_at, live_label = go_live_at(name, meta)
    if publish_at and meta.get("privacy", "public") == "public":
        body["status"].update({"privacyStatus": "private", "publishAt": publish_at})
    media = MediaFileUpload(video, chunksize=8 * 1024 * 1024, resumable=True, mimetype="video/mp4")
    req = yt.videos().insert(part="snippet,status", body=body, media_body=media)
    resp, errors = None, 0
    while resp is None:
        try:
            _, resp = req.next_chunk(num_retries=5)   # resumable: a dropped chunk is re-sent
        except Exception as e:                       # network drop mid-upload
            errors += 1
            if errors > 8:
                raise
            log(f"  {name}: upload hiccup ({type(e).__name__}), retrying in {15 * errors}s")
            time.sleep(15 * errors)
    vid = resp["id"]
    url = f"https://youtu.be/{vid}"
    when = f"goes live {live_label}" if publish_at else "public now"
    log(f"UPLOADED {name} -> {url} ({when})")
    notify(("⏰ Scheduled: " if publish_at else "✅ Live: ") + meta["title"][:85],
           f"{url}\n\n{when} · job {name} · date {meta.get('date')}")
    thumb = os.path.join(WORK, name, "thumb.jpg")
    if os.path.exists(thumb):
        try:
            from googleapiclient.http import MediaFileUpload as MFU
            yt.thumbnails().set(videoId=vid, media_body=MFU(thumb, mimetype="image/jpeg")).execute()
            log(f"  {name}: custom thumbnail set")
        except Exception as e:
            log(f"  {name}: thumbnail upload skipped ({str(e)[:160]})")
    if meta.get("playlist"):
        try:
            yt.playlistItems().insert(part="snippet", body={"snippet": {
                "playlistId": meta["playlist"],
                "resourceId": {"kind": "youtube#video", "videoId": vid}}}).execute()
        except Exception as e:
            log(f"  playlist skipped: {e}")
    ledger[name] = {"id": vid, "url": url, "date": datetime.date.today().isoformat(),
                    "title": meta["title"]}
    json.dump(ledger, open(LEDGER, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    os.makedirs(DONE, exist_ok=True)
    dest = os.path.join(DONE, name)
    if os.path.exists(dest):
        shutil.rmtree(dest)
    shutil.move(os.path.join(JOBS, name), dest)


def clean_secrets():
    """Secrets set from Windows PowerShell arrive with a BOM / newline; strip them for all steps."""
    for k in ("YT_TOKEN_JSON", "CF_ACCOUNT_ID", "CF_API_TOKEN", "GEMINI_API_KEY"):
        if os.environ.get(k):
            os.environ[k] = os.environ[k].strip().lstrip("﻿").strip()


def main():
    clean_secrets()
    args = sys.argv[1:]
    os.makedirs(os.path.dirname(LEDGER), exist_ok=True)
    ledger = load(LEDGER, {})
    if "--render-only" in args:
        name = args[args.index("--render-only") + 1]
        video, chapters = build_video(name, load(os.path.join(JOBS, name, "meta.json"), {}))
        print(f"rendered {video}\n{chapters}")
        return
    today = datetime.datetime.now(IST).date().isoformat()
    jobs = due_jobs(today, ledger)
    upcoming = sum(1 for n in os.listdir(JOBS) if n not in ledger) if os.path.isdir(JOBS) else 0
    if "--dry-run" in args:
        import re  # shape check of each secret, never printing a value
        e = {k: (os.environ.get(k) or "").strip() for k in
             ("YT_TOKEN_JSON", "CF_ACCOUNT_ID", "CF_API_TOKEN", "GEMINI_API_KEY")}
        print("secret check:",
              "YT_TOKEN_JSON", "OK" if e["YT_TOKEN_JSON"].startswith("{") and "refresh_token" in e["YT_TOKEN_JSON"] else "WRONG",
              "| CF_ACCOUNT_ID", "OK" if re.fullmatch(r"[0-9a-f]{32}", e["CF_ACCOUNT_ID"]) else "WRONG",
              "| CF_API_TOKEN", "OK" if re.fullmatch(r"[A-Za-z0-9_\-]{30,60}", e["CF_API_TOKEN"]) else "WRONG",
              "| GEMINI_API_KEY", "OK" if re.fullmatch(r"(AIza|AQ\.)[A-Za-z0-9_\-.]{20,}", e["GEMINI_API_KEY"]) else "WRONG")
        if os.environ.get("YT_TOKEN_JSON", "").strip().startswith("{"):  # read-only YouTube check
            ch = youtube().channels().list(part="snippet", mine=True).execute()
            print("YouTube sign-in OK:", [c["snippet"]["title"] for c in ch.get("items", [])])
        print(f"due on {today}: {len(jobs)} (queued in total: {upcoming})")
        for date, name, meta in jobs:
            print(f"  {date}  {name}  ->  {meta['title']}")
        return
    assign_recordings(ledger)
    ask_for_voice(ledger, today)
    if not jobs:
        log(f"nothing due today or tomorrow ({upcoming} queued for later)")
        return
    try:
        yt = youtube()
    except Exception as e:
        if "invalid_grant" in str(e) or "expired or revoked" in str(e):
            log("YouTube login expired - nothing uploaded; waiting for reconnect_youtube.py")
            login_issue(True)
            return
        raise
    login_issue(False)
    failed = done = 0
    started = time.time()
    for _, name, meta in jobs:
        if done >= MAX_PER_RUN or time.time() - started > STOP_STARTING_AFTER:
            break
        try:
            video, chapters = build_video(name, meta, ledger)
            upload(yt, name, meta, video, chapters, ledger)
            done += 1
            if name.startswith("long") and not meta.get("compile"):
                archive_long(name, video)
            rec = find_voice(name)
            if rec:   # the video holds it now; keep the repo small
                os.remove(rec)
                close_voice_issue(name)
        except NotReady as e:
            log(f"WAITING {e}")
        except BaseException:
            failed += 1
            log(f"FAILED {name}\n{traceback.format_exc()}")
        shutil.rmtree(os.path.join(WORK, name), ignore_errors=True)
    if failed:
        sys.exit(f"{failed} job(s) failed - see state/publish.log")


if __name__ == "__main__":
    main()
