"""write_en.py - keeps the English channel's queue full using the free Gemini API (no Claude needed).

Schedule: a Short every day + a long video (10-12 min) on Mon/Wed/Fri, written up to AHEAD days ahead.
Topics come from guide/topics.json in order; used ones are recorded in state/topics-used.json.
Each job = jobs/<kind>-<MMDD>-<slug>/{meta.json, script.json} in the same format as the Tamil channel.
"""
import datetime, json, os, re, sys, time, urllib.error, urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
JOBS = os.path.join(ROOT, "jobs")
DONE = os.path.join(ROOT, "done")
USED = os.path.join(ROOT, "state", "topics-used.json")
TOPICS = os.path.join(ROOT, "guide", "topics.json")
AHEAD = int(os.environ.get("AHEAD_DAYS", "8"))
MAX_NEW = int(os.environ.get("MAX_NEW", "6"))
IST = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
MODELS = ["gemini-3.8-flash", "gemini-3.7-flash", "gemini-3.5-flash", "gemini-flash-latest",
          "gemini-3.5-flash-lite", "gemini-3.1-flash-lite"]
LONG_DAYS = {0, 2, 4}  # Mon, Wed, Fri

STYLE_RULES = """
You write for the YouTube channel "Ancient Indian Tales": Indian mythology, epics and temple legends
told in English for a global audience (US/UK/Canada/India). Faceless channel: AI paintings + narrator.

VOICE: a warm, gripping storyteller. Simple spoken English (grade 6-8), short sentences, present tense
for drama, rhetorical questions, cliffhangers before every chapter break. Explain every Sanskrit name
the first time ("Garuda, the giant eagle who carries Lord Vishnu"). Respectful to all traditions;
say "according to the Mahabharata / Bhagavata Purana / local legend" for sources. Never mock gods.
Stay faithful to the scriptures; when versions differ, say so. No invented "facts".

YOUTUBE RULES (monetization-safe): original script, family-friendly, advertiser-friendly. Violence only
implied, no gore, no nudity, no hate. No medical/financial claims. No clickbait that the video doesn't pay off.

HOOK: the first 2 beats must create a burning question or show the most shocking moment of the story,
then promise the answer ("By the end, you'll know why..."). No "hello friends", no channel intro.
Retention: a mini-reveal every 60-90 seconds. End with a one-line moral or mystery + ask a question for comments.

PICTURES ("screen" field, English): one vivid painting description per beat, 25-45 words: who, action,
emotion, setting, lighting, camera angle. Describe each recurring character with the SAME look every time
in brackets, e.g. "Garuda (giant golden eagle with a human-like face, red crest, jeweled necklace)".
Painting style is added automatically - don't write style words. Family friendly: no blood, no gore.
Beat 0 of a long video is the thumbnail: one striking close-up, strong emotion, empty dark area at lower left.

"mood" per beat: one of calm, suspense, reveal, action, sad, divine, battle.
"""

LONG_SPEC = """FORMAT: long video, 10-12 minutes = 1,500-1,800 words total, 85-110 beats, 1-2 sentences per beat
(about 15-22 words). 6-8 chapters: put "chapter": "<short chapter title>" on the first beat of each chapter
(beat 0 must have one)."""
SHORT_SPEC = """FORMAT: YouTube Short, 45-55 seconds = 120-140 words, 10-13 beats, 1 sentence per beat.
Beat 0 is the hook question. The last beat loops back to the hook or gives the twist. No chapters."""

OUTPUT = """Return ONLY JSON:
{"meta": {"title": "<max 70 chars, curiosity + main keyword, e.g. 'Why Did Lord Shiva Drink Poison? The Full Story'>",
          "description": "<3-5 sentences story summary with keywords + source scripture, then {chapters} on its own line (long only), then a comment question, then 4-6 hashtags>",
          "tags": ["<8-12 search phrases people type>"],
          "thumb_text": "<long only: 2-4 BIG words for the thumbnail, use \\n for 2 lines, e.g. 'SHIVA\\nDRANK POISON?'>"},
 "beats": [{"text": "...", "mood": "...", "screen": "...", "chapter": "...(only where a chapter starts)"}]}"""


def load(p, d):
    try:
        return json.load(open(p, encoding="utf-8-sig"))
    except Exception:
        return d


def gemini(prompt):
    key = (os.environ.get("GEMINI_API_KEY") or "").strip().lstrip("﻿")
    if not key:
        sys.exit("GEMINI_API_KEY missing")
    body = json.dumps({"contents": [{"parts": [{"text": prompt}]}],
                       "generationConfig": {"responseMimeType": "application/json", "temperature": 0.9,
                                            "maxOutputTokens": 32000}}).encode()
    last = None
    for model in MODELS:
        for attempt in range(3):
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={key}"
            try:
                r = urllib.request.urlopen(urllib.request.Request(
                    url, body, {"Content-Type": "application/json"}), timeout=300)
                d = json.load(r)
                text = "".join(p.get("text", "") for p in d["candidates"][0]["content"]["parts"])
                return json.loads(text)
            except urllib.error.HTTPError as e:
                last = f"{model} HTTP {e.code}"
                if e.code in (404, 429):  # missing model or daily quota used: try the next model
                    break
                time.sleep(20 * (attempt + 1))
            except Exception as e:
                last = f"{model} {type(e).__name__}: {e}"
                time.sleep(10)
    raise RuntimeError(f"Gemini failed: {last}")


def check(job, kind):
    beats = job.get("beats") or []
    words = sum(len(b.get("text", "").split()) for b in beats)
    lo, hi = (1300, 2100) if kind == "long" else (95, 170)
    if not (lo <= words <= hi):
        return f"{words} words (want {lo}-{hi})"
    if any(not b.get("text") or not b.get("screen") for b in beats):
        return "a beat is missing text or screen"
    if kind == "long" and not beats[0].get("chapter"):
        return "beat 0 has no chapter"
    m = job.get("meta") or {}
    if not m.get("title") or len(m["title"]) > 100:
        return "bad title"
    return None


def existing_dates():
    seen = set()
    for d in (JOBS, DONE):
        if os.path.isdir(d):
            for name in os.listdir(d):
                m = re.match(r"(long|short)-(\d{8})-", name)
                if m:
                    seen.add((m.group(1), m.group(2)))
    return seen


def slugify(s):
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-")[:40]


def main():
    topics = load(TOPICS, {})
    used = load(USED, {"long": [], "short": []})
    have = existing_dates()
    today = datetime.datetime.now(IST).date()
    made = 0
    for i in range(1, AHEAD + 1):
        day = today + datetime.timedelta(days=i)
        kinds = ["short"] + (["long"] if day.weekday() in LONG_DAYS else [])
        for kind in kinds:
            if made >= MAX_NEW:
                print(f"made {made}; the rest next run"); return
            if (kind, day.strftime("%Y%m%d")) in have:
                continue
            pool = [t for t in topics.get(kind, []) if t not in used[kind]]
            if not pool:
                print(f"no unused {kind} topics left - add more to guide/topics.json"); continue
            topic = pool[0]
            spec = LONG_SPEC if kind == "long" else SHORT_SPEC
            job, err = None, None
            for attempt in range(3):
                try:
                    job = gemini(f"{STYLE_RULES}\n{spec}\n\nSTORY: {topic}\n\n{OUTPUT}")
                    err = check(job, kind)
                except Exception as e:
                    err = str(e)
                if not err:
                    break
                print(f"  {kind} {day} retry {attempt + 1}: {err}")
            if err:
                print(f"SKIPPED {kind} {day} '{topic}': {err}"); continue
            m = job["meta"]
            meta = {"date": day.isoformat(), "title": m["title"], "description": m.get("description", ""),
                    "tags": m.get("tags", [])[:15], "privacy": "public", "category": "24",
                    "made_for_kids": False}
            if kind == "long":
                meta["thumb_text"] = m.get("thumb_text", "")
                meta["thumb_beat"] = 0
            script = {"format": kind, "series": "Ancient Indian Tales",
                      "voice": "en-US-AndrewNeural", "rate": "+0%" if kind == "long" else "+6%",
                      "pitch": "+0Hz", "captions": "words" if kind == "short" else "none",
                      "beats": [{k: v for k, v in b.items() if k in ("text", "mood", "screen", "chapter", "fx")}
                                for b in job["beats"]]}
            folder = os.path.join(JOBS, f"{kind}-{day:%Y%m%d}-{slugify(m['title'])}")
            os.makedirs(folder, exist_ok=True)
            json.dump(meta, open(os.path.join(folder, "meta.json"), "w", encoding="utf-8"), ensure_ascii=False, indent=1)
            json.dump(script, open(os.path.join(folder, "script.json"), "w", encoding="utf-8"), ensure_ascii=False, indent=1)
            used[kind].append(topic)
            os.makedirs(os.path.dirname(USED), exist_ok=True)
            json.dump(used, open(USED, "w", encoding="utf-8"), indent=1)
            made += 1
            print(f"wrote {os.path.basename(folder)}: {m['title']}")
            time.sleep(8)
    print(f"done, {made} new jobs")


if __name__ == "__main__":
    main()
