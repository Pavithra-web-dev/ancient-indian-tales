#!/usr/bin/env python3
"""make_video.py - turn a Tamil story script.json into a finished YouTube video.

    py make_video.py ep05\\script.json            # renders ep05\\out\\video.mp4

script.json:
  format   "short" (1080x1920, 9:16) or "long" (1920x1080, 16:9)
  series   label burned at the top, e.g. "மகாபாரதம் • Part 5"
  voice    edge-tts voice (ta-IN-ValluvarNeural male, ta-IN-PallaviNeural female)
  rate / pitch   edge-tts prosody, e.g. "+6%" / "+0Hz"
  bgm      optional path to a royalty-free music file (mixed quietly under the voice);
           without one, a generated tanpura-style devotional drone is used ("music": "none" to skip)
  captions "words" (big 2-3 word captions, default for Shorts) or "none" (default for long
           videos, like the reference channels: viewers watch the scene, not read)
  sfx      true (default): soft whoosh on every scene change, deep boom on the opening beat
  beats    list of {text, image?, chapter?, screen?, mood?}
           text    what the narrator says (also becomes the captions)
           image   optional picture for this beat (varied camera move); without one,
                   a moving gradient background is used
           chapter optional chapter title (long videos) -> written to out\\chapters.txt
           screen  note on what should be on screen (for you / image generation)
           mood    calm | suspense | action | emotional | reveal - changes voice speed,
                   pitch and the pause after the line, so the narration doesn't sound flat

Needs: ffmpeg + ffprobe on PATH (with libass), `py -m pip install edge-tts`.
"""
import asyncio, json, os, re, subprocess, sys

import edge_tts

FPS = 30
GAP = 0.25  # silence after each beat, seconds
PALETTES = [  # deep, temple-lamp colours; cycled per beat when there is no image
    ("0x1a0505", "0x7a2a0c"), ("0x0b0820", "0x5a1f4a"), ("0x140b02", "0x8a5a10"),
    ("0x050f1a", "0x1f4a6a"), ("0x1a0a00", "0x9a3b00"), ("0x100010", "0x4a0f2a"),
]


# (rate change %, pitch change Hz, pause after the line s) added on top of the script's rate/pitch
MOODS = {
    "calm": (0, 0, 0.35), "suspense": (-12, -6, 0.8), "action": (+8, +3, 0.2),
    "emotional": (-10, -4, 0.7), "reveal": (-6, -8, 1.0),
}
MOTIONS = ["in", "out", "left", "right", "up"]


def shift(base, delta, unit):
    v = int(base.replace(unit, "").replace("+", "") or 0) + delta
    return f"{'+' if v >= 0 else ''}{v}{unit}"


def motion_filter(kind, frames, W, H, fast=False):
    amt = 0.18 if fast else 0.10
    p = f"on/{frames}"
    z, x, y = "1.10", "iw/2-(iw/zoom/2)", "ih/2-(ih/zoom/2)"
    if kind == "in":
        z = f"1+{amt}*{p}"
    elif kind == "out":
        z = f"1+{amt}-{amt}*{p}"
    elif kind == "left":
        x = f"(iw-iw/zoom)*(1-{p})"
    elif kind == "right":
        x = f"(iw-iw/zoom)*{p}"
    elif kind == "up":
        y = f"(ih-ih/zoom)*(1-{p})"
    return (f"scale={W * 2}:{H * 2}:force_original_aspect_ratio=increase,crop={W * 2}:{H * 2},"
            f"zoompan=z='{z}':x='{x}':y='{y}':d={frames}:s={W}x{H}:fps={FPS},"
            f"eq=contrast=1.06:saturation=1.12,vignette=PI/5,format=yuv420p")


# Moving effects layered over each AI picture so scenes feel like clips, not slides.
# Picked from the beat's "screen" prompt (first matching rule wins), or set "fx" on a beat:
# embers | rain | rays | smoke | dust | none
FX_RULES = [
    ("embers", ("fire", "flame", "burn", "battle", "war ", "warrior", "yagna", "yajna", "homa",
                "lamp", "torch", "arrow", "sword", "lava", "blaze", "deepam")),
    ("rain", ("rain", "storm", "thunder", "lightning", "monsoon")),
    ("rays", ("temple", "divine", "deity", "god", "heaven", "sun", "glow", "golden light",
              "blessing", "vaikunta", "kailash", "halo", "radiant")),
    ("smoke", ("smoke", "mist", "fog", "night", "dark", "naraka", "hell", "yama", "death",
               "ghost", "forest", "cave", "river", "shadow", "cremation", "underworld")),
]


def pick_fx(beat):
    if beat.get("fx"):
        return beat["fx"]
    s = f" {(beat.get('screen') or '').lower()} "
    for fx, words in FX_RULES:
        if any(w in s for w in words):
            return fx
    return "dust"


def fx_layer(fx, W, H, d):
    """Return (source filter chain for the overlay, screen-blend opacity, extra filter on result)."""
    flicker = "eq=brightness='0.02*sin(2*PI*1.7*t)+0.012*sin(2*PI*4.1*t)':eval=frame"
    grey = f"color=c=0x808080:r={FPS}:d={d:.3f}"
    if fx == "embers":  # warm sparks rising, plus lamp-light flicker
        # (noise on grey spans ~76-175, so >174 keeps about 1% of pixels as sparks)
        return (f"{grey}:s={W // 6}x{H // 6},noise=alls=100:allf=u,"
                f"lutyuv=y='if(gt(val,174),255,0)':u=128:v=128,scroll=vertical=0.005,"
                f"scale={W}:{H}:flags=neighbor,gblur=sigma=3,format=gbrp,"
                "colorchannelmixer=rr=1:gg=0.55:bb=0.12"), 1.0, flicker
    if fx == "dust":  # slow golden motes in the air
        return (f"{grey}:s={W // 9}x{H // 9},noise=alls=100:allf=u,"
                f"lutyuv=y='if(gt(val,174),255,0)':u=128:v=128,scroll=vertical=0.0012:horizontal=0.0006,"
                f"scale={W}:{H}:flags=neighbor,gblur=sigma=3,format=gbrp,"
                "colorchannelmixer=rr=1:gg=0.85:bb=0.55"), 0.7, ""
    if fx == "rain":  # falling streaks
        return (f"{grey}:s={W // 4}x{H // 16},noise=alls=100:allf=u,"
                f"lutyuv=y='if(gt(val,172),255,0)':u=128:v=128,scroll=vertical=-0.03,"
                f"scale={W}:{H}:flags=bilinear,format=gbrp,"
                "colorchannelmixer=rr=0.75:gg=0.82:bb=1"), 0.35, ""
    if fx == "smoke":  # soft drifting mist
        return (f"color=c=0x303030:r={FPS}:d={d:.3f}:s={W // 8}x{H // 8},noise=alls=90:allf=u,"
                f"gblur=sigma=5,scroll=horizontal=0.0015,scale={W}:{H}:flags=bicubic,format=gbrp"), 0.45, ""
    if fx == "rays":  # slowly turning warm light
        return (f"gradients=s={W // 4}x{H // 4}:c0=0x000000:c1=0xffc864:n=2:speed=0.006:"
                f"r={FPS}:d={d:.3f},scale={W}:{H},format=gbrp"), 0.3, ""
    return None, 0, ""


def make_sfx(work):
    """Generate the whoosh, boom and drone ingredients once (all synthesized, no copyright)."""
    whoosh = os.path.join(work, "whoosh.wav")
    boom = os.path.join(work, "boom.wav")
    if not os.path.exists(whoosh):
        ff(["-f", "lavfi", "-i", "anoisesrc=d=0.7:c=pink:a=0.6", "-af",
            "highpass=f=300,lowpass=f=4000,afade=t=in:d=0.4,afade=t=out:st=0.4:d=0.3,volume=0.35",
            "-ar", "44100", "-ac", "2", whoosh])
    if not os.path.exists(boom):
        ff(["-f", "lavfi", "-i",
            "aevalsrc='0.9*sin(2*PI*(45+40*exp(-6*t))*t)*exp(-2.5*t)':d=2:s=44100", "-af",
            "aecho=0.8:0.7:60:0.3,volume=0.9", "-ar", "44100", "-ac", "2", boom])
    return whoosh, boom


def make_drone(work, seconds):
    """Tanpura-style drone (Sa, Pa, upper Sa, low Sa) with slow swells and reverb."""
    out = os.path.join(work, "drone.wav")
    sa = 138.59
    tones = [(sa / 2, 0.20, 0.07), (sa, 0.22, 0.11), (sa * 1.5, 0.14, 0.17), (sa * 2, 0.10, 0.05),
             (sa * 3, 0.04, 0.13)]
    expr = "+".join(f"{a}*sin(2*PI*{f:.2f}*t)*(0.65+0.35*sin(2*PI*{m}*t+{k}))"
                    for k, (f, a, m) in enumerate(tones))
    ff(["-f", "lavfi", "-i", f"aevalsrc='{expr}':d={seconds + 2:.1f}:s=44100", "-af",
        "lowpass=f=2500,aecho=0.8:0.85:400|700:0.35|0.25,afade=t=in:d=3,volume=0.55",
        "-ac", "2", out])
    return out


def ff(args, cwd=None):
    r = subprocess.run(["ffmpeg", "-hide_banner", "-loglevel", "error", "-y", *args],
                       cwd=cwd, capture_output=True, text=True)
    if r.returncode:
        sys.exit("ffmpeg failed:\n" + " ".join(args) + "\n" + r.stderr)


def duration(path):
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                          "-of", "default=nw=1:nk=1", path], capture_output=True, text=True)
    return float(out.stdout.strip())


async def speak(text, voice, rate, pitch, out):
    await edge_tts.Communicate(text, voice, rate=rate, pitch=pitch).save(out)


def ts(t):
    return f"{int(t // 3600)}:{int(t % 3600 // 60):02d}:{t % 60:05.2f}"


def caption_chunks(text, per):
    words = text.split()
    return [" ".join(words[i:i + per]) for i in range(0, len(words), per)]


FONT = os.environ.get("CAPTION_FONT", "Nirmala UI")  # Linux/cloud: "Noto Sans Tamil"


def ass_header(W, H, short):
    cap_size, cap_margin = (84, 560) if short else (64, 90)
    top_size = 58 if short else 44
    font = FONT
    return f"""[Script Info]
ScriptType: v4.00+
PlayResX: {W}
PlayResY: {H}
WrapStyle: 0

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Cap,{font},{cap_size},&H00FFFFFF,&H00FFFFFF,&H00000000,&H96000000,1,0,0,0,100,100,0,0,1,6,3,2,70,70,{cap_margin},1
Style: Top,{font},{top_size},&H0033D4FF,&H0033D4FF,&H00000000,&H96000000,1,0,0,0,100,100,0,0,1,4,2,8,40,40,{140 if short else 50},1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""


def tts_beat(cfg, beat, i, work, short, voice, rate, pitch, W):
    """AI voice for one beat (edge-tts). Returns text, mood, gap, cache key, key file, cached."""
    text = beat["text"].strip()
    mood = beat.get("mood", "calm")
    dr, dp, gap = MOODS.get(mood, MOODS["calm"])
    if short:  # Shorts: keep the mood, halve the drama pauses and slow-downs
        dr, gap = dr // 2, gap * 0.5
    b_rate, b_pitch = shift(rate, dr, "%"), shift(pitch, dp, "Hz")
    mp3 = os.path.join(work, f"b{i:03d}.mp3")
    key = f"v3|{pick_fx(beat)}|{voice}|{b_rate}|{b_pitch}|{text}|{beat.get('image', '')}|{W}"
    key_file = os.path.join(work, f"b{i:03d}.key")
    cached = (os.path.exists(key_file) and open(key_file, encoding="utf-8").read() == key
              and os.path.exists(mp3) and os.path.exists(os.path.join(work, f"s{i:03d}.mp4")))
    print(f"[{i + 1}/{len(cfg['beats'])}] {'cached' if cached else 'voice'}", flush=True)
    if not cached:
        for attempt in range(3):
            try:
                asyncio.run(speak(text, voice, b_rate, b_pitch, mp3))
                break
            except Exception as e:  # edge-tts is a network call; retry blips
                if attempt == 2:
                    sys.exit(f"voice failed on beat {i + 1}: {e}")
    return text, mood, gap, key, key_file, cached


def human_timing(src, beats, work, denoise=True):
    """The creator's own recording: clean it into work/human.wav and split its length across the
    beats by how much text each has, snapping every cut to the nearest real pause."""
    clean = os.path.join(work, "human.wav")
    trim = os.path.join(work, "human_trim.wav")
    denoise = "afftdn=nf=-25," if denoise else ""
    ff(["-i", src, "-vn", "-af",
        f"highpass=f=80,lowpass=f=12000,{denoise}"
        "silenceremove=start_periods=1:start_threshold=-45dB:start_silence=0.2,"
        "areverse,silenceremove=start_periods=1:start_threshold=-45dB:start_silence=0.4,areverse",
        "-ar", "44100", "-ac", "2", trim])
    ff(["-i", trim, "-af", "acompressor=threshold=-20dB:ratio=3:attack=5:release=120", clean])
    total = duration(clean)
    # pauses (midpoints), found before compression (the compressor fills the quiet gaps)
    r = subprocess.run(["ffmpeg", "-hide_banner", "-i", trim, "-af",
                        "silencedetect=noise=-35dB:d=0.30", "-f", "null", "-"],
                       capture_output=True, text=True, encoding="utf-8", errors="replace")
    starts = [float(x) for x in re.findall(r"silence_start: ([\d.]+)", r.stderr)]
    ends = [float(x) for x in re.findall(r"silence_end: ([\d.]+)", r.stderr)]
    pauses = [(a + b) / 2 for a, b in zip(starts, ends)]
    weights = [max(len(b["text"].strip()), 1) for b in beats]
    W = sum(weights)
    cuts, acc, prev = [], 0, 0.0
    for w in weights[:-1]:
        acc += w
        guess = total * acc / W
        near = [p for p in pauses if abs(p - guess) <= 3.0 and p > prev + 1.0]
        cut = min(near, key=lambda p: abs(p - guess)) if near else max(guess, prev + 1.0)
        cuts.append(cut)
        prev = cut
    edges = [0.0] + cuts + [total]
    d = [max(edges[k + 1] - edges[k], 0.8) for k in range(len(beats))]
    scale = total / sum(d)  # keep the pictures exactly as long as the voice
    print(f"voice track: {total:.1f}s, {len(pauses)} pauses found, {len(beats)} scenes", flush=True)
    return [x * scale for x in d]


GEMINI_TTS_MODELS = ["gemini-3.8-flash-tts", "gemini-3.1-flash-tts-preview", "gemini-2.5-flash-preview-tts"]
GEMINI_STYLE = os.environ.get("GEMINI_STYLE") or ("Read this in Tamil like a warm, gripping village storyteller narrating a Hindu "
                "mythology story to family at night: natural pauses, emotion, slightly slow, "
                "dramatic at reveals:\n\n")


def gemini_voice(beats, work, voice_name="Orus"):
    """Natural Google voice for long videos. Beats are sent in chunks (~1,400 characters, cut only
    between beats) so a 15-min video needs ~15 requests; chunks are cached so a retry resumes.
    Returns one wav, or raises if the free limit is used up (the caller falls back to edge-tts)."""
    import base64, hashlib, time, urllib.error, urllib.request
    key = (os.environ.get("GEMINI_API_KEY") or "").strip().lstrip("﻿")
    if not key:
        raise RuntimeError("no GEMINI_API_KEY")
    chunks, cur = [], []
    for b in beats:
        cur.append(b["text"].strip())
        if sum(len(x) for x in cur) >= 1400:
            chunks.append(" ".join(cur)); cur = []
    if cur:
        chunks.append(" ".join(cur))
    gap = os.path.join(work, "g_gap.wav")
    ff(["-f", "lavfi", "-i", "anullsrc=r=24000:cl=mono", "-t", "0.7", gap])
    parts = []
    for n, text in enumerate(chunks):
        h = hashlib.sha1(f"{voice_name}|{text}".encode()).hexdigest()[:12]
        wav = os.path.join(work, f"g{n:03d}_{h}.wav")
        if not os.path.exists(wav):
            body = {"contents": [{"parts": [{"text": GEMINI_STYLE + text}]}],
                    "generationConfig": {"responseModalities": ["AUDIO"], "speechConfig": {
                        "voiceConfig": {"prebuiltVoiceConfig": {"voiceName": voice_name}}}}}
            data, last = None, ""
            for model in GEMINI_TTS_MODELS:
                for attempt in range(4):
                    req = urllib.request.Request(
                        f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                        data=json.dumps(body).encode(),
                        headers={"x-goog-api-key": key, "Content-Type": "application/json"})
                    try:
                        r = json.load(urllib.request.urlopen(req, timeout=300))
                        data = r["candidates"][0]["content"]["parts"][0]["inlineData"]["data"]
                        break
                    except urllib.error.HTTPError as e:
                        last = f"{model} HTTP {e.code}"
                        if e.code == 429 and attempt < 3:
                            time.sleep(25 * (attempt + 1)); continue
                        break
                    except Exception as e:  # network blip or empty answer
                        last = f"{model} {type(e).__name__}"
                        time.sleep(5)
                if data:
                    break
            if not data:
                raise RuntimeError(f"Google voice failed on part {n + 1}/{len(chunks)}: {last}")
            pcm = wav[:-4] + ".pcm"
            open(pcm, "wb").write(base64.b64decode(data))
            ff(["-f", "s16le", "-ar", "24000", "-ac", "1", "-i", pcm, wav])
            os.remove(pcm)
            time.sleep(4)   # stay under the free per-minute limit
        print(f"Google voice part {n + 1}/{len(chunks)} ok", flush=True)
        parts += [wav, gap]
    lst = os.path.join(work, "g_list.txt")
    with open(lst, "w", encoding="utf-8") as f:
        f.writelines(f"file '{os.path.basename(p)}'\n" for p in parts[:-1])
    out = os.path.join(work, "g_voice.wav")
    ff(["-f", "concat", "-safe", "0", "-i", "g_list.txt", "-c", "copy", "g_voice.wav"], cwd=work)
    return out


def main():
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    script_path = os.path.abspath(sys.argv[1])
    base = os.path.dirname(script_path)
    cfg = json.load(open(script_path, encoding="utf-8-sig"))
    short = cfg.get("format", "short") == "short"
    W, H = (1080, 1920) if short else (1920, 1080)
    per_chunk = 3 if short else 6
    voice = cfg.get("voice", os.environ.get("DEFAULT_VOICE", "ta-IN-ValluvarNeural"))
    rate, pitch = cfg.get("rate", "+0%"), cfg.get("pitch", "+0Hz")
    captions = cfg.get("captions", "words" if short else "none")
    use_sfx = cfg.get("sfx", True)
    work = os.path.join(base, "out", "work")
    os.makedirs(work, exist_ok=True)
    whoosh, boom = make_sfx(work)

    human = cfg.get("voice_file")
    if human and not os.path.isabs(human):
        human = os.path.join(base, human)
    # Long videos: Google's natural "Orus" voice (picked by the creator 2026-12-05).
    # Set "voice_engine": "edge" in script.json, or TTS_ENGINE=edge, to use the old voice.
    clean_rec = True
    engine = cfg.get("voice_engine") or os.environ.get("TTS_ENGINE") or ("edge" if short else "gemini")
    if not human and engine == "gemini":
        try:
            human = gemini_voice(cfg["beats"], work, cfg.get("gemini_voice", "Orus"))
            clean_rec = False
        except Exception as e:
            print(f"WARNING: {e} - using the standard AI voice for this video", flush=True)
    human_d = human_timing(human, cfg["beats"], work, denoise=clean_rec) if human else None

    events, chapters, seg_list, wav_list, sfx_list = [], [], [], [], []
    t = 0.0
    for i, beat in enumerate(cfg["beats"]):
        if human_d:
            d = human_d[i]
            gap, mood = 0.0, beat.get("mood", "calm")
            text = beat["text"].strip()
            key = f"h1|{pick_fx(beat)}|{d:.3f}|{beat.get('image', '')}|{W}"
            key_file = os.path.join(work, f"b{i:03d}.key")
            cached = (os.path.exists(key_file) and open(key_file, encoding="utf-8").read() == key
                      and os.path.exists(os.path.join(work, f"s{i:03d}.mp4")))
            print(f"[{i + 1}/{len(cfg['beats'])}] {'cached' if cached else 'picture'} {d:.1f}s", flush=True)
        else:
            d = None
        if d is None:
            text, mood, gap, key, key_file, cached = tts_beat(cfg, beat, i, work, short, voice,
                                                              rate, pitch, W)
            mp3 = os.path.join(work, f"b{i:03d}.mp3")
            d = duration(mp3) + gap
            wav = os.path.join(work, f"b{i:03d}.wav")
            ff(["-i", mp3, "-af", f"apad=whole_dur={d:.3f}", "-ar", "44100", "-ac", "2", wav])
            wav_list.append(wav)
        # sound-effects lane: boom on the opening beat, whoosh on every scene change
        sfx = os.path.join(work, f"x{i:03d}.wav")
        src = boom if i == 0 else whoosh
        ff(["-i", src, "-af", f"atrim=0:{d:.3f},apad=whole_dur={d:.3f}", "-ar", "44100", "-ac", "2", sfx])
        sfx_list.append(sfx)

        # background segment
        seg = os.path.join(work, f"s{i:03d}.mp4")
        frames = int(round(d * FPS))
        img = beat.get("image")
        if img and not os.path.isabs(img):
            img = os.path.join(base, img)
        if cached:
            pass
        elif img and os.path.exists(img):
            kind = "in" if i == 0 else MOTIONS[(i * 3) % len(MOTIONS)]
            vf = motion_filter(kind, frames, W, H, fast=(i == 0 or mood in ("action", "reveal")))
            layer, opacity, post = fx_layer(pick_fx(beat), W, H, d)
            if layer:
                graph = (f"[0:v]{vf},format=gbrp[b];{layer}[l];"
                         f"[b][l]blend=all_mode=screen:all_opacity={opacity}"
                         f"{',' + post if post else ''},format=yuv420p[v]")
                args = ["-filter_complex", graph, "-map", "[v]"]
            else:
                args = ["-vf", vf]
            ff(["-loop", "1", "-i", img, *args, "-frames:v", str(frames),
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", seg])
        else:
            c0, c1 = PALETTES[i % len(PALETTES)]
            src = f"gradients=s={W}x{H}:c0={c0}:c1={c1}:n=2:speed=0.008:r={FPS}:d={d:.3f}"
            ff(["-f", "lavfi", "-i", src, "-vf", "vignette=PI/4,format=yuv420p",
                "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", seg])
        seg_list.append(seg)
        if not cached:
            with open(key_file, "w", encoding="utf-8") as f:
                f.write(key)

        # captions, timed by character share inside the spoken part of the beat
        parts = caption_chunks(text, per_chunk) if captions == "words" else []
        speak_d = d - gap
        total_chars = sum(len(p) for p in parts) or 1
        ct = t
        for p in parts:
            pd = speak_d * len(p) / total_chars
            events.append(f"Dialogue: 0,{ts(ct)},{ts(ct + pd)},Cap,,0,0,0,,{p}")
            ct += pd
        if beat.get("chapter"):
            chapters.append((t, beat["chapter"]))
        t += d

    total = t
    if cfg.get("series"):
        events.insert(0, f"Dialogue: 1,{ts(0)},{ts(total)},Top,,0,0,0,,{cfg['series']}")
    with open(os.path.join(work, "subs.ass"), "w", encoding="utf-8-sig") as f:
        f.write(ass_header(W, H, short) + "\n".join(events) + "\n")
    with open(os.path.join(work, "segs.txt"), "w", encoding="utf-8") as f:
        f.writelines(f"file '{os.path.basename(s)}'\n" for s in seg_list)
    with open(os.path.join(work, "wavs.txt"), "w", encoding="utf-8") as f:
        f.writelines(f"file '{os.path.basename(w)}'\n" for w in wav_list)
    with open(os.path.join(work, "sfx.txt"), "w", encoding="utf-8") as f:
        f.writelines(f"file '{os.path.basename(w)}'\n" for w in sfx_list)

    print("assembling", flush=True)
    ff(["-f", "concat", "-safe", "0", "-i", "segs.txt", "-c", "copy", "bg.mp4"], cwd=work)
    if human_d:
        ff(["-i", "human.wav", "-af", f"apad=whole_dur={total:.3f}", "-t", f"{total:.3f}",
            "voice.wav"], cwd=work)
    else:
        ff(["-f", "concat", "-safe", "0", "-i", "wavs.txt", "-c", "copy", "voice.wav"], cwd=work)
    ff(["-f", "concat", "-safe", "0", "-i", "sfx.txt", "-c", "copy", "sfx.wav"], cwd=work)

    # burn captions in 60 s chunks: one long libass+x264 pass can run a low-memory PC out of RAM
    chunk_files = []
    for k in range(int(total // 60) + 1 if events else 0):
        start = k * 60
        if start >= total - 0.05:
            break
        cf = f"cap{k:03d}.mp4"
        ff(["-ss", f"{start}", "-t", "60", "-i", "bg.mp4", "-an",
            "-vf", f"setpts=PTS+{start}/TB,ass=subs.ass,setpts=PTS-STARTPTS",
            "-threads", "2", "-c:v", "libx264", "-preset", "fast", "-crf", "19",
            "-pix_fmt", "yuv420p", "-r", str(FPS), cf], cwd=work)
        chunk_files.append(cf)
        print(f"captions {min(start + 60, total):.0f}/{total:.0f}s", flush=True)
    if chunk_files:
        with open(os.path.join(work, "caps.txt"), "w", encoding="utf-8") as f:
            f.writelines(f"file '{c}'\n" for c in chunk_files)
        ff(["-f", "concat", "-safe", "0", "-i", "caps.txt", "-c", "copy", "captioned.mp4"], cwd=work)
    else:
        ff(["-i", "bg.mp4", "-c", "copy", "captioned.mp4"], cwd=work)

    out = os.path.join(base, "out", "video.mp4")
    bgm = cfg.get("bgm")
    if bgm and not os.path.isabs(bgm):
        bgm = os.path.join(base, bgm)
    if not (bgm and os.path.exists(bgm)) and cfg.get("music", "drone") == "drone":
        bgm = make_drone(work, total)
    inputs = ["-i", "captioned.mp4", "-i", "voice.wav", "-i", "sfx.wav"]
    sfx_vol = 0.8 if use_sfx else 0.0
    if bgm and os.path.exists(bgm):
        inputs += ["-stream_loop", "-1", "-i", bgm]
        mix = (f"[2:a]volume={sfx_vol}[s];[3:a]volume=0.22[m];"
               "[1:a][s][m]amix=inputs=3:duration=first:dropout_transition=0:normalize=0[a]")
    else:
        mix = f"[2:a]volume={sfx_vol}[s];[1:a][s]amix=inputs=2:duration=first:normalize=0[a]"
    mix = mix.replace("[a]", "[mx];[mx]loudnorm=I=-14:TP=-1.5:LRA=11[a]")  # YouTube's playback loudness
    audio = ["-filter_complex", mix, "-map", "0:v", "-map", "[a]"]
    ff([*inputs, *audio, "-c:v", "copy", "-c:a", "aac", "-b:a", "192k",
        "-movflags", "+faststart", "-shortest", out], cwd=work)

    if chapters:
        with open(os.path.join(base, "out", "chapters.txt"), "w", encoding="utf-8") as f:
            for ct, name in chapters:
                f.write(f"{int(ct // 60)}:{int(ct % 60):02d} {name}\n")
    print(f"done: {out}  ({total:.1f}s)")
    if short and total > 90:
        print("WARNING: over 90s - aim for 45-75s (YouTube's hard limit for Shorts is 3 min).")


if __name__ == "__main__":
    main()
