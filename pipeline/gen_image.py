#!/usr/bin/env python3
"""gen_image.py - cinematic mythology scene images via Cloudflare Workers AI (free, FLUX)
or Google Gemini (Nano Banana, paid).

    py gen_image.py one out.jpg "prompt" [--aspect 9:16]
    py gen_image.py fill path\\script.json          # one image per beat, from its "screen" note
                                                     # (or its text), saved next to script.json and
                                                     # written into the beat's "image" field
API key: env GEMINI_API_KEY, or the first line of D:\\tamil-kadhai\\secrets\\gemini_key.txt
Model:   env GEMINI_IMAGE_MODEL (default gemini-2.5-flash-image)
Only the prompt text is sent to Google. Images already made are reused.
"""
import argparse, re, base64, json, os, sys, time, urllib.error, urllib.request
from pathlib import Path

KEY_FILE = Path(r"D:\tamil-kadhai\secrets\gemini_key.txt")
MODEL = os.environ.get("GEMINI_IMAGE_MODEL", "gemini-2.5-flash-image")
# Free option: Cloudflare Workers AI. Used whenever this file exists (line 1 account ID,
# line 2 API token), unless IMAGE_PROVIDER=gemini.
CF_FILE = Path(r"D:\tamil-kadhai\secrets\cloudflare.txt")
CF_MODEL = os.environ.get("CF_IMAGE_MODEL", "@cf/black-forest-labs/flux-1-schnell")
STYLE = ("Cinematic digital painting in the style of Indian devotional epic art. Warm golden "
         "lamp-light and volumetric sun rays, rich saffron, maroon and gold tones, misty temple "
         "or mountain backdrop, traditional Indian clothing, jewellery and ornaments, expressive "
         "faces, epic composition, highly detailed. Respectful depiction of Hindu deities. "
         "No text, no letters, no watermark, no logo. "
         # YouTube advertiser-friendly: nothing graphic, ever
         "Family-friendly and advertiser-friendly: no blood, no gore, no wounds, no torture, "
         "no nudity, all figures modestly and fully clothed, violence only implied or symbolic.")


def api_key():
    k = os.environ.get("GEMINI_API_KEY")
    if not k and KEY_FILE.exists():
        lines = KEY_FILE.read_text(encoding="utf-8-sig").strip().splitlines()
        k = lines[0].strip() if lines else ""
    if not k:
        sys.exit(f"No Gemini key. Save it as the only line of {KEY_FILE}")
    return k


def cf_creds():
    if os.environ.get("CF_ACCOUNT_ID") and os.environ.get("CF_API_TOKEN"):  # cloud runs
        return os.environ["CF_ACCOUNT_ID"].strip(), os.environ["CF_API_TOKEN"].strip()
    if not CF_FILE.exists():
        return None
    lines = [l.strip() for l in CF_FILE.read_text(encoding="utf-8-sig").splitlines() if l.strip()]
    return (lines[0], lines[1]) if len(lines) >= 2 else None


def generate_cf(out, prompt, aspect, creds, tries=4):
    """Cloudflare Workers AI, FLUX.1 schnell (free daily allowance). Makes a square image;
    make_video.py crops it to the video's shape, so the subject is asked to stay centred."""
    acct, token = creds
    url = f"https://api.cloudflare.com/client/v4/accounts/{acct}/ai/run/{CF_MODEL}"
    framing = ("Subject centred in the middle of the frame, full figure visible in the centre."
               if aspect == "9:16" else "Wide cinematic framing.")
    body = {"prompt": f"{prompt}\n\n{framing} {STYLE}", "steps": 8}
    for i in range(tries):
        try:
            req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                         headers={"Content-Type": "application/json",
                                                  "Authorization": f"Bearer {token}"})
            r = json.loads(urllib.request.urlopen(req, timeout=180).read())
            img = (r.get("result") or {}).get("image")
            if img:
                Path(out).write_bytes(base64.b64decode(img))
                return out
            print(f"  no image returned: {json.dumps(r)[:300]}")
        except urllib.error.HTTPError as e:
            msg = e.read().decode("utf-8", "replace")[:400]
            print(f"  HTTP {e.code}: {msg}")
            if e.code == 400 and ("NSFW" in msg or "8007" in msg):
                raise ContentRejected(msg)
            if e.code in (400, 401, 403):
                sys.exit("Stopping: Cloudflare refused the account ID or token (see message above).")
            if e.code == 429:
                print("  Cloudflare's free daily allowance may be used up; it resets at 00:00 UTC.")
                if "4006" in msg or "daily free allocation" in msg:
                    raise QuotaUsedUp(msg)
        except Exception as e:
            print(f"  retry {i + 1}: {e}")
        time.sleep(8 * (i + 1))
    raise RuntimeError("image generation failed: " + prompt[:60])


class QuotaUsedUp(RuntimeError):
    pass


class ContentRejected(RuntimeError):
    """The safety filter refused one prompt (e.g. hell punishments). Soften it and carry on."""


_HARSH = re.compile(r"\b(blood\w*|gor\w*|tortur\w*|naked|nude|corpse\w*|flesh|pierc\w*|impal\w*|"
                    r"boil\w*|burn\w*|skull\w*|severed|dismember\w*|scream\w*|agony|wound\w*|"
                    r"beat\w*|whip\w*|kill\w*|dead|death|dying|bod(y|ies)|sinners?|hell|naraka\w*|"
                    r"demons?|devour\w*|eaten|eating|worms?|snakes? biting|chain\w*)\b", re.I)


def soften(prompt):
    calm = _HARSH.sub("", prompt)
    calm = re.sub(r"\s*([,.])(\s*[,.])+", r"", calm)        # tidy ", ," left behind
    calm = re.sub(r"\b(a|an|the|in|of|with)\s*([,.]|$)", r"", calm, flags=re.I)
    calm = re.sub(r"\s{2,}", " ", calm).strip(" ,.")
    return (f"{calm}. Symbolic, non-graphic devotional temple mural style, fully clothed figures, "
            "no violence shown, solemn mood, glowing divine light")


_CF_DEAD = False
_LOCAL = None


def generate_local(out, prompt, aspect):
    """Free fallback that runs on the machine itself (GitHub's computers): SD-Turbo on CPU.
    Square 512px like Cloudflare's output, upscaled to 1024 so make_video.py can crop it."""
    global _LOCAL
    import torch
    from diffusers import AutoPipelineForText2Image
    if _LOCAL is None:
        print("  loading the free local picture model (SD-Turbo)...", flush=True)
        torch.set_num_threads(os.cpu_count() or 4)
        _LOCAL = AutoPipelineForText2Image.from_pretrained(
            os.environ.get("LOCAL_IMAGE_MODEL", "stabilityai/sd-turbo"), torch_dtype=torch.float32)
        _LOCAL.set_progress_bar_config(disable=True)
    framing = "centred subject, full figure" if aspect == "9:16" else "wide cinematic shot"
    # SD-Turbo reads at most 77 tokens, so the scene comes first and the style is kept short.
    text = (f"{prompt}. {framing}, Indian devotional epic painting, warm golden lamp light, "
            "saffron maroon and gold, highly detailed, cinematic, family friendly, no blood")
    img = _LOCAL(prompt=text, num_inference_steps=int(os.environ.get("LOCAL_STEPS", "2")),
                 guidance_scale=0.0, width=512, height=512).images[0]
    from PIL import Image, ImageFilter
    img = img.resize((1024, 1024), Image.LANCZOS).filter(ImageFilter.UnsharpMask(2, 60, 2))
    img.convert("RGB").save(out, quality=92)
    return out


# Words that make a picture graphic. Removed from EVERY prompt before it is drawn, so pictures
# stay within YouTube's community guidelines and advertiser-friendly rules (monetization).
_GRAPHIC = re.compile(r"\b(blood\w*|bleed\w*|gor(e|y)|gruesome|tortur\w*|mutilat\w*|naked|nude|"
                      r"topless|bare[- ]chested women|corpses?|severed|dismember\w*|decapitat\w*|"
                      r"impal\w*|flesh|wounds?|wounded|entrails|guts|skinned|maggots?|vomit\w*)\b", re.I)


def youtube_safe(prompt):
    p = _GRAPHIC.sub("", prompt)
    p = re.sub(r"\s*([,.])(\s*[,.])+", r"", p)
    return re.sub(r"\s{2,}", " ", p).strip(" ,.")


def generate(out, prompt, aspect="9:16", tries=4):
    global _CF_DEAD
    prompt = youtube_safe(prompt)
    provider = os.environ.get("IMAGE_PROVIDER", "").lower()
    creds = cf_creds()
    fallback = os.environ.get("LOCAL_FALLBACK") == "1"
    if provider == "local":
        return generate_local(out, prompt, aspect)
    if provider == "cloudflare" or (provider != "gemini" and creds):
        if not creds:
            sys.exit(f"No Cloudflare details. Run D:\\tamil-kadhai\\secrets\\save_cloudflare.ps1")
        if not _CF_DEAD:
            try:
                return generate_cf(out, prompt, aspect, creds, tries)
            except ContentRejected:
                print("  safety filter refused this scene; retrying a gentler version")
                prompt = soften(prompt)
                try:
                    return generate_cf(out, prompt, aspect, creds, 2)
                except RuntimeError as e:
                    if not fallback:
                        raise
                    _CF_DEAD = isinstance(e, QuotaUsedUp)
                    print(f"  still refused ({str(e)[:60]}); using the free GitHub picture model")
            except RuntimeError as e:
                if not fallback:
                    raise
                _CF_DEAD = isinstance(e, QuotaUsedUp)
                print(f"  Cloudflare failed ({str(e)[:80]}); using the free GitHub picture model")
        return generate_local(out, prompt, aspect)
    key = api_key()
    # AI Studio issues both AIza... and AQ.... keys; both work on the Gemini API.
    # Set GEMINI_VERTEX=1 only for a true Vertex AI express-mode key.
    if os.environ.get("GEMINI_VERTEX") == "1":
        url = f"https://aiplatform.googleapis.com/v1/publishers/google/models/{MODEL}:generateContent"
    else:
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{MODEL}:generateContent"
    body = {"contents": [{"parts": [{"text": f"{prompt}\n\n{STYLE}"}]}],
            "generationConfig": {"responseModalities": ["IMAGE"],
                                 "imageConfig": {"aspectRatio": aspect}}}
    for i in range(tries):
        try:
            req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                         headers={"Content-Type": "application/json",
                                                  "x-goog-api-key": key})
            r = json.loads(urllib.request.urlopen(req, timeout=180).read())
            for c in r.get("candidates", []):
                for p in c.get("content", {}).get("parts", []):
                    d = p.get("inlineData") or p.get("inline_data")
                    if d and d.get("data"):
                        Path(out).write_bytes(base64.b64decode(d["data"]))
                        return out
            cands = r.get("candidates") or [{}]
            print(f"  no image returned: {r.get('promptFeedback') or cands[0].get('finishReason')} "
                  f"{json.dumps(cands[0].get('content', {}))[:200]}")
        except urllib.error.HTTPError as e:
            msg = e.read().decode("utf-8", "replace")[:400]
            print(f"  HTTP {e.code}: {msg}")
            if e.code == 400 and ("NSFW" in msg or "8007" in msg):
                raise ContentRejected(msg)
            if e.code in (400, 401, 403):
                sys.exit("Stopping: the key or model was refused (see message above).")
        except Exception as e:
            print(f"  retry {i + 1}: {e}")
        time.sleep(8 * (i + 1))
    raise RuntimeError("image generation failed: " + prompt[:60])


def fill(script_path):
    sp = Path(script_path)
    s = json.loads(sp.read_text(encoding="utf-8-sig"))
    aspect = "9:16" if s.get("format", "short") == "short" else "16:9"
    img_dir = sp.parent / "images"
    img_dir.mkdir(exist_ok=True)
    made = 0
    use_cf = os.environ.get("IMAGE_PROVIDER", "").lower() != "gemini" and cf_creds()
    ext = "jpg" if use_cf else "png"   # Cloudflare returns JPEG, Gemini PNG
    beats = s["beats"]
    # Cloudflare's free plan makes ~89 pictures a day. Long videos share one picture across a few
    # consecutive beats (each beat still gets its own motion and effect), capped at MAX_IMAGES.
    cap = int(os.environ.get("MAX_IMAGES") or (60 if s.get("format") == "long" else 999))
    group = max(1, -(-len(beats) // cap))
    have = []       # pictures available so far, in order
    failed = None
    for n, beat in enumerate(beats, 1):
        lead = ((n - 1) // group) * group + 1          # first beat of this beat's group
        existing = [p for p in (img_dir / f"{lead:03d}.jpg", img_dir / f"{lead:03d}.png") if p.exists()]
        if existing:
            out = existing[0]
        elif failed is None:
            out = img_dir / f"{lead:03d}.{ext}"
            prompt = beats[lead - 1].get("screen") or beats[lead - 1]["text"]
            print(f"[{n}/{len(beats)}] {prompt[:70]}")
            try:
                generate(out, prompt, aspect)
                made += 1
            except ContentRejected as e:      # only this scene: reuse a neighbour picture
                print(f"  skipped one scene ({str(e)[:60]})")
                out = None
            except RuntimeError as e:
                failed = e
                out = None
        else:
            out = None
        if out is None:
            if not have:
                continue
            out = have[(n - 1) % len(have)]              # quota ran out: reuse earlier pictures
        if not have or have[-1] != out:
            have.append(out)
        beat["image"] = str(out)
    if not have:
        raise failed or RuntimeError("no pictures made")
    for beat in beats:                                   # beats before the first picture
        beat.setdefault("image", str(have[0]))
    sp.write_text(json.dumps(s, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"done: {made} new images ({len(set(have))} distinct, 1 per {group} beats), {len(beats)} beats have pictures"
          + (f"; quota ran out, earlier pictures reused ({failed})" if failed else ""))


if __name__ == "__main__":
    a = argparse.ArgumentParser()
    sub = a.add_subparsers(dest="cmd", required=True)
    o = sub.add_parser("one"); o.add_argument("out"); o.add_argument("prompt")
    o.add_argument("--aspect", default="9:16", choices=["9:16", "16:9", "1:1"])
    f = sub.add_parser("fill"); f.add_argument("script")
    x = a.parse_args()
    if x.cmd == "one":
        print(generate(x.out, x.prompt, x.aspect))
    else:
        fill(x.script)
