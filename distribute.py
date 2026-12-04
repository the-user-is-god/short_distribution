#!/usr/bin/env python3
"""
distribute.py - post the videos made by story_pipeline.py to Facebook Reels, Instagram Reels, TikTok
(and optionally Pinterest video Pins). No AI / LLM calls: captions are built from history.json fields.

    python distribute.py                    # = --latest: newest video that still has a platform to post to
    python distribute.py --all              # every video with a pending platform (oldest first)
    python distribute.py --file story_20261126_100000.mp4
    python distribute.py --platforms facebook,tiktok
    python distribute.py --dry-run          # print the exact captions and requests, upload nothing

One-time / maintenance commands:
    --check                    test every configured platform's credentials (no upload)
    --ig-test                  Instagram upload experiment (30 s copy + full video); publishes nothing
    --baseline                 mark all existing videos as "skipped" so only FUTURE videos are posted
    --meta-setup SHORT_TOKEN   turn a short Facebook user token into PAGE_ID / FB_PAGE_TOKEN / IG_USER_ID lines
    --tiktok-auth-url          print the TikTok login URL
    --tiktok-exchange CODE     exchange the TikTok login code for tokens (saved in distribute_tokens.json)
    --refresh-tokens           force-refresh the TikTok / Pinterest tokens now
    --retry-ambiguous          also retry posts whose result is unknown (may double-post: check the platform first)

State lives in distribution_history.json (per file, per platform). A platform marked uploaded/skipped is never
posted again. A post that failed AFTER the final "publish" call is marked ambiguous and is not retried automatically,
because it may actually have gone live.
"""
import argparse
import base64
import datetime
import json
import os
import pathlib
import re
import subprocess
import sys
import time
import urllib.parse

import requests
from dotenv import load_dotenv

try:                       # not available on Windows: the run lock is then skipped
    import fcntl
except ImportError:
    fcntl = None

BASE = pathlib.Path(os.getenv("STORY_STUDIO_DIR") or pathlib.Path(__file__).parent).resolve()
load_dotenv(BASE / ".env")

OUT = BASE / "output"
HISTORY = BASE / "history.json"
STATE = BASE / "distribution_history.json"
TOKENS = BASE / "distribute_tokens.json"
LOCK = BASE / ".distribute.lock"
PIPELINE_LOCK = BASE / ".story.lock"
PLATFORMS = ("facebook", "instagram", "tiktok", "pinterest")


def env(key, default=""):
    v = os.getenv(key)
    return v.strip() if v and v.strip() else default


def now_iso():
    return datetime.datetime.now().astimezone().isoformat(timespec="seconds")


def log(msg):
    print(f"[{datetime.datetime.now():%H:%M:%S}] {msg}", flush=True)


def notify(msg):
    url = env("DISCORD_WEBHOOK_URL")
    if url:
        try:
            requests.post(url, json={"content": msg[:1900]}, timeout=15)
        except Exception as e:
            log(f"discord notify failed: {e}")


def graph():
    return f"https://graph.facebook.com/{env('META_GRAPH_VERSION', 'v26.0')}"


# =================================================================== errors + http
class UploadError(Exception):
    """retryable=False means the final publish call may have happened: never retry automatically."""

    def __init__(self, msg, retryable=True, post_id=None):
        super().__init__(msg)
        self.retryable, self.post_id = retryable, post_id


S = requests.Session()


def err_text(r):
    try:
        j = r.json()
    except ValueError:
        return (r.text or "")[:300]
    e = j.get("error", j) if isinstance(j, dict) else j
    if isinstance(e, dict):
        return " | ".join(str(e[k]) for k in ("message", "error_user_msg", "code", "error_subcode", "log_id", "error_description") if e.get(k))[:400] or str(j)[:300]
    return str(e)[:300]


def call(method, url, what, ok=(200, 201, 202, 204, 206), retries=0, **kw):
    """HTTP call with clear errors. Only pass retries>0 for idempotent steps (init, upload of the same bytes, polling)."""
    kw.setdefault("timeout", (30, 180))
    for i in range(retries + 1):
        if hasattr(kw.get("data"), "seek"):
            kw["data"].seek(0)                              # a retried upload must resend from the first byte
        try:
            r = S.request(method, url, **kw)
        except requests.RequestException as e:
            if i < retries:
                time.sleep(3 * (i + 1))
                continue
            raise UploadError(f"{what}: network error: {str(e)[:200]}")
        if r.status_code >= 500 and i < retries:
            time.sleep(3 * (i + 1))
            continue
        if r.status_code not in ok:
            msg = f"{what}: HTTP {r.status_code}: {err_text(r)}"
            if "impersonating a user's page" in msg or "impersonating a user" in msg:
                msg += (" || MEANING: the token being used is a USER token (or lacks pages_* permissions), not a Page token. "
                        "Leave IG_ACCESS_TOKEN blank and make sure FB_PAGE_TOKEN is the Page token printed by: python distribute.py --meta-setup <token>")
            raise UploadError(msg)
        return r
    raise UploadError(f"{what}: failed")


def js(r):
    try:
        j = r.json()
        return j if isinstance(j, dict) else {}
    except ValueError:
        return {}


def final_step(fn):
    """Runs the step that actually publishes; any failure inside it is 'ambiguous' (it may have gone live)."""
    try:
        return fn()
    except UploadError as e:
        e.retryable = False
        raise


# =================================================================== captions (deterministic, no AI)
STOP = set("why how what when where which who does do did is are was were the a an of to in on at for and or can could would "
           "should will with from by as it its this that these those some any our your their into than then so up out "
           "tiny little mystery mysteries story tale secret secrets really about there just very".split())
DEFAULT_BASE_TAGS = "ScienceForKids,LearnSomethingNew,KidsLearning,FamilyFun,DidYouKnow,CuriousKids,Animation"
TAG_COUNT = {"facebook": 4, "instagram": 7, "tiktok": 5, "pinterest": 2}
LIMITS = {"facebook": 2000, "instagram": 2200, "tiktok": 2200, "pinterest": 500}


def clean(s):
    return re.sub(r"[\x00-\x08\x0b-\x1f]", "", str(s or "")).strip()


def fit(text, n):
    text = text.strip()
    if len(text) <= n:
        return text
    cut = text[:max(1, n - 1)]
    cut = cut[:cut.rfind(" ")] if " " in cut[n // 2:] else cut
    return cut.rstrip(" ,;:-") + "\u2026"


def slug_tag(s):
    words = re.findall(r"[A-Za-z0-9]+", s)
    tag = "".join(w[:1].upper() + w[1:] for w in words)
    return "#" + tag if 3 <= len(tag) <= 28 else ""


def hashtags(e, n):
    cands = []
    src = e.get("topic") or e.get("title") or ""                       # keywords from the question, e.g. "cats", "purr"
    kws = [w for w in re.findall(r"[A-Za-z]{4,}", src) if w.lower() not in STOP]
    cands += [slug_tag(w) for w in kws[:2]]
    for t in e.get("tags") or []:
        cands.append(slug_tag(str(t)))
    cands += [slug_tag(t) for t in env("DISTRIBUTE_BASE_TAGS", DEFAULT_BASE_TAGS).split(",")]
    out, seen = [], set()
    for c in cands:
        if c and c.lower() not in seen and c.lower() not in ("#shorts", "#short"):
            seen.add(c.lower())
            out.append(c)
    return out[:n]


def explanation(e):
    for k in ("fact_summary", "description"):
        if clean(e.get(k)):
            return clean(e[k])
    t = clean(e.get("topic")) or clean(e.get("title"))
    return f"Join Mira, Grandpa Oto and Pip as they find out: {t}"


def build_caption(platform, e):
    """Returns {"title": ..., "caption": ...} for one platform, using only history.json fields."""
    hook = clean(e.get("title")) or clean(e.get("topic")) or "A little mystery"
    expl = explanation(e)
    disc = env("DISTRIBUTE_DISCLOSURE", env("DISCLOSURE_LINE", "Animated story. The characters and voices in this series are computer-generated."))
    cta = env("DISTRIBUTE_CTA", "Follow for more little mysteries!")
    tags = " ".join(hashtags(e, TAG_COUNT[platform]))
    if platform == "facebook":
        cap = "\n\n".join(x for x in (hook, expl, disc, tags) if x)
    elif platform == "instagram":
        cap = "\n\n".join(x for x in (hook, expl, cta, disc, tags) if x)
    elif platform == "tiktok":
        limit = min(int(env("TIKTOK_CAPTION_MAX", "300")), LIMITS["tiktok"])
        lead = hook if hook[-1:] in ".?!" else hook + "."
        room = limit - len(lead) - len(tags) - 2
        cap = " ".join(x for x in (lead, fit(expl, room) if room > 40 else "", tags) if x)
    else:  # pinterest
        cap = " ".join(x for x in (expl, disc, tags) if x)
    return {"title": fit(hook, 100), "caption": fit(cap, LIMITS[platform])}


# =================================================================== state
def read_json(path, default):
    try:
        return json.loads(pathlib.Path(path).read_text(encoding="utf-8"))
    except Exception:
        return default


def write_json(path, data, private=False):
    tmp = pathlib.Path(str(path) + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    if private:
        os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def set_rec(state, file, plat, **kw):
    r = state.setdefault(file, {}).setdefault(plat, {})
    r.update(kw)
    r["timestamp"] = now_iso()
    write_json(STATE, state)
    return r


def max_attempts():
    return int(env("DISTRIBUTE_MAX_ATTEMPTS", "3"))


def pending(rec, retry_ambiguous=False):
    if rec is None:
        return True
    s = rec.get("status")
    if s in ("uploaded", "skipped"):
        return False
    if s == "uploading":                               # a previous run died mid-way: result unknown
        return retry_ambiguous
    if s == "failed":
        if rec.get("ambiguous"):
            return retry_ambiguous
        return rec.get("attempts", 1) < max_attempts()
    return False


# =================================================================== tokens (TikTok / Pinterest rotate or expire)
def tok_get(name):
    return read_json(TOKENS, {}).get(name, {})


def tok_put(name, data):
    allt = read_json(TOKENS, {})
    allt[name] = data
    write_json(TOKENS, allt, private=True)


def tiktok_refresh(st):
    key, secret = env("TIKTOK_CLIENT_KEY"), env("TIKTOK_CLIENT_SECRET")
    if not (key and secret and st.get("refresh_token")):
        raise UploadError("TikTok token expired and TIKTOK_CLIENT_KEY / TIKTOK_CLIENT_SECRET / refresh token are not all set")
    r = call("POST", "https://open.tiktokapis.com/v2/oauth/token/", "TikTok token refresh", retries=1,
             headers={"Content-Type": "application/x-www-form-urlencoded", "Cache-Control": "no-cache"},
             data={"client_key": key, "client_secret": secret, "grant_type": "refresh_token", "refresh_token": st["refresh_token"]})
    j = js(r)
    if not j.get("access_token"):
        raise UploadError(f"TikTok token refresh failed: {str(j)[:200]} (re-run --tiktok-auth-url / --tiktok-exchange)")
    st = dict(st, access_token=j["access_token"], refresh_token=j.get("refresh_token") or st["refresh_token"],   # refresh tokens ROTATE
              access_expires_at=time.time() + int(j.get("expires_in", 86400)),
              refresh_expires_at=time.time() + int(j.get("refresh_expires_in", 15552000)), open_id=j.get("open_id", st.get("open_id")))
    tok_put("tiktok", st)                                   # persist immediately: the old refresh token is now invalid
    return st


def tiktok_token(force=False):
    st = tok_get("tiktok")
    seed = env("TIKTOK_REFRESH_TOKEN")
    if seed and st.get("seed") != seed:                     # new credentials were pasted into .env
        st = {"seed": seed, "refresh_token": seed, "access_token": env("TIKTOK_ACCESS_TOKEN"), "access_expires_at": 0}
    if not st and env("TIKTOK_ACCESS_TOKEN"):
        return env("TIKTOK_ACCESS_TOKEN")                   # access token only: used as is (expires after 24 h)
    if st.get("refresh_token") and (force or time.time() >= st.get("access_expires_at", 0) - 1800):
        log("refreshing TikTok access token")
        st = tiktok_refresh(st)
    elif st:
        tok_put("tiktok", st)
    if not st.get("access_token"):
        raise UploadError("no TikTok access token: run --tiktok-auth-url then --tiktok-exchange CODE")
    return st["access_token"]


def pinterest_token(force=False):
    st = tok_get("pinterest")
    seed = env("PINTEREST_REFRESH_TOKEN")
    if not seed:
        return env("PINTEREST_ACCESS_TOKEN")
    if st.get("seed") != seed:
        st = {"seed": seed, "refresh_token": seed, "access_token": env("PINTEREST_ACCESS_TOKEN"), "access_expires_at": 0}
    if force or time.time() >= st.get("access_expires_at", 0) - 3600:
        log("refreshing Pinterest access token")
        basic = base64.b64encode(f"{env('PINTEREST_APP_ID')}:{env('PINTEREST_APP_SECRET')}".encode()).decode()
        r = call("POST", "https://api.pinterest.com/v5/oauth/token", "Pinterest token refresh", retries=1,
                 headers={"Authorization": f"Basic {basic}", "Content-Type": "application/x-www-form-urlencoded"},
                 data={"grant_type": "refresh_token", "refresh_token": st["refresh_token"]})
        j = js(r)
        if not j.get("access_token"):
            raise UploadError(f"Pinterest token refresh failed: {str(j)[:200]}")
        st = dict(st, access_token=j["access_token"], refresh_token=j.get("refresh_token") or st["refresh_token"],
                  access_expires_at=time.time() + int(j.get("expires_in", 2592000)))
    tok_put("pinterest", st)
    return st["access_token"]


# =================================================================== platform readiness
def configured(p):
    if p == "facebook":
        return bool(env("FB_PAGE_ID") and env("FB_PAGE_TOKEN"))
    if p == "instagram":
        return bool(env("IG_USER_ID") and (env("IG_ACCESS_TOKEN") or env("FB_PAGE_TOKEN")))
    if p == "tiktok":
        return bool(env("TIKTOK_REFRESH_TOKEN") or env("TIKTOK_ACCESS_TOKEN") or tok_get("tiktok").get("refresh_token"))
    if p == "pinterest":
        return bool(env("PINTEREST_BOARD_ID") and (env("PINTEREST_ACCESS_TOKEN") or env("PINTEREST_REFRESH_TOKEN")))
    return False


def probe_duration(path):
    try:
        out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
                             capture_output=True, text=True, timeout=30).stdout.strip()
        return float(out)
    except Exception:
        return None


DURATION_LIMITS = {"facebook": (3, 90), "pinterest": (4, 900)}      # seconds; TikTok's limit comes from creator_info


# =================================================================== Facebook Page Reels
def fb_state():
    v = env("FB_VIDEO_STATE", "PUBLISHED").upper()          # DRAFT = saved on the Page for you to publish by hand
    return v if v in ("PUBLISHED", "DRAFT") else "PUBLISHED"


def facebook_upload(path, cap, dry=False):
    page, tok, g = env("FB_PAGE_ID") or "<FB_PAGE_ID>", env("FB_PAGE_TOKEN"), graph()
    size = path.stat().st_size
    if dry:
        return {"1_start": f"POST {g}/{page}/video_reels  upload_phase=start",
                "2_upload": f"POST rupload.facebook.com/video-upload/<video_id>  headers: offset=0, file_size={size}  body: {path.name}",
                "3_finish": f"POST {g}/{page}/video_reels  upload_phase=finish video_state={fb_state()}",
                "title": cap["title"], "description": cap["caption"]}
    r = call("POST", f"{g}/{page}/video_reels", "Facebook start", retries=2, json={"upload_phase": "start", "access_token": tok})
    j = js(r)
    vid, up = j.get("video_id"), j.get("upload_url")
    if not (vid and up):
        raise UploadError(f"Facebook start: unexpected reply {str(j)[:200]}")
    log(f"  facebook: uploading {size / 1e6:.1f} MB")
    with open(path, "rb") as f:
        r = call("POST", up, "Facebook upload", retries=2,
                 headers={"Authorization": f"OAuth {tok}", "offset": "0", "file_size": str(size), "Content-Type": "application/octet-stream"},
                 data=f, timeout=(30, 900))
    if js(r).get("success") is not True:
        raise UploadError(f"Facebook upload: unexpected reply {r.text[:200]}")
    for _ in range(24):                                     # wait until the bytes are fully received (tolerant: status is optional)
        try:
            st = js(call("GET", f"{g}/{vid}", "Facebook status", params={"fields": "status", "access_token": tok})).get("status", {})
        except UploadError:
            break
        ph = (st.get("uploading_phase") or {})
        if ph.get("status") == "complete":
            break
        if ph.get("status") == "error" or (ph.get("error")):
            raise UploadError(f"Facebook upload error: {json.dumps(ph)[:300]}")
        time.sleep(5)
    r = final_step(lambda: call("POST", f"{g}/{page}/video_reels", "Facebook publish",
                                data={"access_token": tok, "video_id": vid, "upload_phase": "finish", "video_state": fb_state(),
                                      "description": cap["caption"], "title": cap["title"]}))
    j = js(r)
    if j.get("success") is False:
        raise UploadError(f"Facebook publish refused: {str(j)[:200]}", retryable=False, post_id=vid)
    for _ in range(18):                                     # non-fatal: watch processing for up to ~3 min
        try:
            st = js(call("GET", f"{g}/{vid}", "Facebook status", params={"fields": "status", "access_token": tok})).get("status", {})
        except UploadError:
            break
        proc, pub = st.get("processing_phase") or {}, st.get("publishing_phase") or {}
        if proc.get("error"):
            raise UploadError(f"Facebook processing error: {json.dumps(proc['error'])[:300]}", retryable=False, post_id=vid)
        if st.get("video_status") == "ready" or pub.get("publish_status") == "published":
            break
        time.sleep(10)
    return j.get("post_id") or vid


# =================================================================== Instagram Reels
def ig_status(cid, tok):
    """Container status incl. Meta's own failure detail (video_status). Never raises."""
    try:
        j = js(call("GET", f"{graph()}/{cid}", "Instagram status", params={"fields": "id,status,status_code,video_status", "access_token": tok}))
        return j
    except UploadError as e:
        return {"status_error": str(e)[:200]}


def ig_wait_finished(cid, tok):
    deadline, code, info = time.time() + int(env("IG_POLL_SECONDS", "600")), "", {}
    while time.time() < deadline:
        info = ig_status(cid, tok)
        code = info.get("status_code", "")
        if code == "FINISHED":
            return
        if code in ("ERROR", "EXPIRED"):
            log(f"  WARNING instagram status_code={code}: {json.dumps(info)[:400]}")
            raise UploadError(f"Instagram processing {code}: {json.dumps(info)[:400]}")
        time.sleep(5)
    raise UploadError(f"Instagram processing timed out (last status_code={code!r})")


def ig_public_url(path):
    base = env("IG_VIDEO_BASE_URL")
    return base.rstrip("/") + "/" + urllib.parse.quote(path.name) if base else ""


def ig_prepare(path, cap, once=False):
    """Creates the Reel container, gets the bytes to Meta and waits until it is FINISHED. Does NOT publish.
    Order: resumable byte upload (retried on the same container) -> Meta fetches a public URL (only if IG_VIDEO_BASE_URL is set)."""
    ig, tok, g = env("IG_USER_ID"), env("IG_ACCESS_TOKEN") or env("FB_PAGE_TOKEN"), graph()
    size = path.stat().st_size
    share = str(env("IG_SHARE_TO_FEED", "true").lower() != "false").lower()
    pub, mode = ig_public_url(path), env("IG_UPLOAD_MODE", "auto").lower()   # auto | url
    if mode == "url" and not pub:
        raise UploadError("IG_UPLOAD_MODE=url needs IG_VIDEO_BASE_URL (a public https address that serves your output/ folder)", retryable=False)
    problems = []

    if mode != "url":
        j = js(call("POST", f"{g}/{ig}/media", "Instagram container", retries=2,
                    data={"media_type": "REELS", "upload_type": "resumable", "caption": cap["caption"], "share_to_feed": share, "access_token": tok}))
        cid, uri = j.get("id"), j.get("uri") or ""
        if not cid:
            raise UploadError(f"Instagram container: unexpected reply {str(j)[:200]}")
        if not uri.startswith("https://rupload.facebook.com/"):
            uri = f"https://rupload.facebook.com/ig-api-upload/{env('META_GRAPH_VERSION', 'v26.0')}/{cid}"
        tries = 1 if once else max(1, int(env("IG_UPLOAD_RETRIES", "3")))
        for i in range(tries):                               # rupload sometimes refuses a valid file once and accepts it later
            log(f"  instagram: uploading {size / 1e6:.1f} MB to container {cid}" + (f" (try {i + 1}/{tries})" if tries > 1 else ""))
            try:
                with open(path, "rb") as f:
                    r = call("POST", uri, "Instagram upload",
                             headers={"Authorization": f"OAuth {tok}", "offset": "0", "file_size": str(size)}, data=f, timeout=(30, 900))
                if js(r).get("success") is not True:
                    raise UploadError(f"Instagram upload: unexpected reply {r.text[:200]}")
                ig_wait_finished(cid, tok)
                return cid
            except UploadError as e:
                if "Instagram processing" in str(e):         # bytes were accepted, Meta's processing rejected the video itself
                    raise
                problems.append(str(e)[:250])
                log(f"  instagram upload failed: {str(e)[:200]}")
                if i < tries - 1:
                    time.sleep(8)
        detail = ig_status(cid, tok)
        problems.append("container status afterwards: " + json.dumps(detail)[:500])
        log("  instagram container status after the failure: " + json.dumps(detail)[:500])
        if pub:                                              # Meta downloads the file itself (documented file_url header)
            try:
                log(f"  instagram: asking Meta to fetch {pub}")
                call("POST", uri, "Instagram upload via file_url", headers={"Authorization": f"OAuth {tok}", "file_url": pub})
                ig_wait_finished(cid, tok)
                return cid
            except UploadError as e:
                problems.append(f"file_url fallback: {str(e)[:250]}")
                log(f"  instagram file_url fallback failed: {str(e)[:200]}")

    if pub:                                                  # standard 'video_url' container (documented, no rupload involved)
        log(f"  instagram: creating a video_url container for {pub}")
        j = js(call("POST", f"{g}/{ig}/media", "Instagram video_url container", retries=2,
                    data={"media_type": "REELS", "video_url": pub, "caption": cap["caption"], "share_to_feed": share, "access_token": tok}))
        cid = j.get("id")
        if cid:
            try:
                ig_wait_finished(cid, tok)
                return cid
            except UploadError as e:
                problems.append(f"video_url: {str(e)[:300]}")
    hint = "" if pub else " | Tip: set IG_VIDEO_BASE_URL so Meta can fetch the file itself (see DISTRIBUTE_SETUP.md), and run: python distribute.py --ig-test"
    raise UploadError(" || ".join(problems)[:1200] + hint)


def instagram_upload(path, cap, dry=False):
    ig, tok, g = env("IG_USER_ID") or "<IG_USER_ID>", env("IG_ACCESS_TOKEN") or env("FB_PAGE_TOKEN"), graph()
    size = path.stat().st_size
    share = env("IG_SHARE_TO_FEED", "true").lower() != "false"
    if dry:
        return {"1_container": f"POST {g}/{ig}/media  media_type=REELS upload_type=resumable share_to_feed={str(share).lower()}",
                "2_upload": f"POST <uri from step 1> (rupload.facebook.com/ig-api-upload/...)  headers: offset=0, file_size={size}  body: {path.name}  "
                            f"(retried up to {env('IG_UPLOAD_RETRIES', '3')}x; fallback: Meta fetches {ig_public_url(path) or 'a public URL if IG_VIDEO_BASE_URL is set'})",
                "3_poll": f"GET {g}/<container-id>?fields=status_code  until FINISHED",
                "4_publish": f"POST {g}/{ig}/media_publish  creation_id=<container-id>", "caption": cap["caption"]}
    cid = ig_prepare(path, cap)
    r = final_step(lambda: call("POST", f"{g}/{ig}/media_publish", "Instagram publish", data={"creation_id": cid, "access_token": tok}))
    mid = js(r).get("id")
    if not mid:
        raise UploadError(f"Instagram publish: unexpected reply {r.text[:200]}", retryable=False, post_id=cid)
    return mid


def cmd_ig_test(file=None):
    """Creates Instagram containers and uploads WITHOUT publishing, to find out what Meta accepts."""
    vids = collect_videos()
    name = pathlib.Path(file).name if file else (vids[-1][0] if vids else None)
    if not name or not (OUT / name).exists():
        sys.exit("no video found in output/")
    src = OUT / name
    work = BASE / "work"
    work.mkdir(exist_ok=True)
    cap = {"title": "test", "caption": "upload test (never published)"}
    dur = probe_duration(src)
    print(f"Testing with {name} ({dur and round(dur)}s, {src.stat().st_size / 1e6:.1f} MB). Nothing will be published.\n")
    cases = []
    short = work / f"igtest_30s_{name}"
    try:
        subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(src), "-t", "30", "-c", "copy", "-movflags", "+faststart", str(short)], check=True)
        cases.append(("first 30 seconds only", short))
    except Exception as e:
        print(f"  (could not make a 30 s copy: {e})")
    cases.append(("full video", src))
    ok_any = False
    for label, p in cases:
        print(f"-- {label}")
        try:
            cid = ig_prepare(p, cap, once=True)
            print(f"   OK: Instagram accepted and processed it (container {cid}, not published)\n")
            ok_any = True
        except UploadError as e:
            print(f"   FAIL: {str(e)[:700]}\n")
    short.unlink(missing_ok=True)
    print("Reading the result:\n"
          "  30 s OK, full FAIL  -> Instagram refuses this length through the API right now (see DISTRIBUTE_SETUP.md, 'Instagram troubleshooting').\n"
          "  both FAIL           -> rupload refuses even a small file: use IG_VIDEO_BASE_URL (Meta fetches the file), or wait / retry later.\n"
          "  both OK             -> the earlier failure was intermittent; the retries in distribute.py should now cope.")
    return 0 if ok_any else 1


# =================================================================== TikTok Direct Post
def tiktok_upload(path, cap, dry=False):
    size = path.stat().st_size
    privacy_cfg = env("TIKTOK_PRIVACY", "SELF_ONLY")
    chunk = size if size <= 64 * 1024 * 1024 else 20 * 1024 * 1024
    count = max(1, size // chunk)                           # TikTok: total_chunk_count = floor(size / chunk_size); last chunk takes the rest
    post_info = {"title": cap["caption"], "privacy_level": privacy_cfg,
                 "disable_comment": env("TIKTOK_DISABLE_COMMENT", "false").lower() == "true",
                 "disable_duet": env("TIKTOK_DISABLE_DUET", "false").lower() == "true",
                 "disable_stitch": env("TIKTOK_DISABLE_STITCH", "false").lower() == "true",
                 "video_cover_timestamp_ms": int(env("TIKTOK_COVER_MS", "1000")), "is_aigc": True}
    source = {"source": "FILE_UPLOAD", "video_size": size, "chunk_size": chunk, "total_chunk_count": count}
    if dry:
        return {"1_creator_info": "POST /v2/post/publish/creator_info/query/", "2_init": {"post_info": post_info, "source_info": source},
                "3_upload": f"PUT <upload_url> in {count} chunk(s) with Content-Range", "4_poll": "POST /v2/post/publish/status/fetch/"}
    api = "https://open.tiktokapis.com"
    tok = tiktok_token()
    hdr = {"Authorization": f"Bearer {tok}", "Content-Type": "application/json; charset=UTF-8"}

    def tt(r, what):
        j = js(r)
        e = j.get("error") or {}
        if e.get("code") not in (None, "ok"):
            raise UploadError(f"{what}: {e.get('code')}: {e.get('message')}")
        return j.get("data") or {}

    ci = tt(call("POST", f"{api}/v2/post/publish/creator_info/query/", "TikTok creator info", retries=2, headers=hdr), "TikTok creator info")
    opts = ci.get("privacy_level_options") or []
    if opts and post_info["privacy_level"] not in opts:
        fallback = "SELF_ONLY" if "SELF_ONLY" in opts else opts[0]
        log(f"  tiktok: privacy {post_info['privacy_level']} not allowed for this account {opts}; using {fallback}")
        post_info["privacy_level"] = fallback
    for flag, key in (("disable_comment", "comment_disabled"), ("disable_duet", "duet_disabled"), ("disable_stitch", "stitch_disabled")):
        if ci.get(key):
            post_info[flag] = True                          # the account itself forbids it
    dur, maxd = probe_duration(path), ci.get("max_video_post_duration_sec")
    if dur and maxd and dur > maxd:
        raise UploadError(f"video is {dur:.0f}s but this TikTok account allows {maxd}s", retryable=False)
    d = tt(call("POST", f"{api}/v2/post/publish/video/init/", "TikTok init", headers=hdr,
                data=json.dumps({"post_info": post_info, "source_info": source})), "TikTok init")
    pid, up = d.get("publish_id"), d.get("upload_url")
    if not (pid and up):
        raise UploadError(f"TikTok init: unexpected reply {str(d)[:200]}")
    log(f"  tiktok: uploading {size / 1e6:.1f} MB in {count} chunk(s) as {post_info['privacy_level']}")
    with open(path, "rb") as f:
        for i in range(count):
            start = i * chunk
            end = size - 1 if i == count - 1 else start + chunk - 1
            f.seek(start)
            body = f.read(end - start + 1)
            call("PUT", up, f"TikTok upload chunk {i + 1}/{count}", ok=(200, 201, 206), retries=2,
                 headers={"Content-Type": "video/mp4", "Content-Length": str(len(body)), "Content-Range": f"bytes {start}-{end}/{size}"},
                 data=body, timeout=(30, 600))
    deadline, st = time.time() + int(env("TIKTOK_POLL_SECONDS", "600")), {}
    while time.time() < deadline:
        st = tt(call("POST", f"{api}/v2/post/publish/status/fetch/", "TikTok status", retries=2, headers=hdr,
                     data=json.dumps({"publish_id": pid})), "TikTok status")
        s = st.get("status")
        if s == "PUBLISH_COMPLETE":
            ids = st.get("publicaly_available_post_id") or st.get("publicly_available_post_id") or []
            return str(ids[0]) if ids else pid
        if s == "FAILED":
            raise UploadError(f"TikTok processing failed: {st.get('fail_reason')}", retryable=False, post_id=pid)
        time.sleep(5)
    raise UploadError(f"TikTok still '{st.get('status')}' after the wait; check the TikTok app (publish_id {pid})", retryable=False, post_id=pid)


# =================================================================== Pinterest video Pin (optional)
def pinterest_upload(path, cap, dry=False):
    api = "https://api.pinterest.com/v5"
    body = {"board_id": env("PINTEREST_BOARD_ID"), "title": cap["title"], "description": cap["caption"],
            "media_source": {"source_type": "video_id", "media_id": "<media_id>",
                             "cover_image_key_frame_time": int(env("PINTEREST_COVER_SECONDS", "2"))}}
    if env("PINTEREST_LINK"):
        body["link"] = env("PINTEREST_LINK")
    if dry:
        return {"1_register": "POST /v5/media {media_type: video}", "2_upload": f"POST <S3 upload_url> multipart: {path.name}",
                "3_poll": "GET /v5/media/<media_id> until succeeded", "4_pin": body}
    hdr = {"Authorization": f"Bearer {pinterest_token()}", "Content-Type": "application/json"}
    j = js(call("POST", f"{api}/media", "Pinterest register", retries=2, headers=hdr, data=json.dumps({"media_type": "video"})))
    mid, url, params = j.get("media_id"), j.get("upload_url"), j.get("upload_parameters") or {}
    if not (mid and url):
        raise UploadError(f"Pinterest register: unexpected reply {str(j)[:200]}")
    with open(path, "rb") as f:
        call("POST", url, "Pinterest upload", ok=(200, 201, 204), data=params, files={"file": (path.name, f, "video/mp4")}, timeout=(30, 900))
    deadline = time.time() + 600
    while time.time() < deadline:
        s = js(call("GET", f"{api}/media/{mid}", "Pinterest status", retries=2, headers=hdr)).get("status")
        if s == "succeeded":
            break
        if s == "failed":
            raise UploadError("Pinterest could not process the video")
        time.sleep(5)
    else:
        raise UploadError("Pinterest processing timed out")
    body["media_source"]["media_id"] = mid
    r = final_step(lambda: call("POST", f"{api}/pins", "Pinterest create pin", headers=hdr, data=json.dumps(body)))
    return str(js(r).get("id") or mid)


UPLOADERS = {"facebook": facebook_upload, "instagram": instagram_upload, "tiktok": tiktok_upload, "pinterest": pinterest_upload}


# =================================================================== selection
def collect_videos():
    """[(file, entry)] oldest -> newest: everything in history.json plus any output/*.mp4 not listed there."""
    hist = read_json(HISTORY, [])
    entries = {h["file"]: h for h in hist if isinstance(h, dict) and h.get("file")}
    if OUT.exists():
        for p in sorted(OUT.glob("*.mp4")):
            entries.setdefault(p.name, {"title": "", "topic": "", "file": p.name})
    return sorted(entries.items(), key=lambda kv: kv[0])


def select(args, platforms, state):
    vids = collect_videos()
    if args.file:
        name = pathlib.Path(args.file).name
        found = [(f, e) for f, e in vids if f == name]
        if not found:
            if (OUT / name).exists():
                found = [(name, {"title": "", "topic": "", "file": name})]
            else:
                sys.exit(f"{name} not found in output/")
        return found
    min_age = int(env("DISTRIBUTE_MIN_AGE_SECONDS", "120"))
    ready = []
    for f, e in vids:
        p = OUT / f
        if not p.exists():
            continue
        if time.time() - p.stat().st_mtime < min_age:
            log(f"skipping {f}: still being written")
            continue
        if any(pending(state.get(f, {}).get(pl), args.retry_ambiguous) for pl in platforms):
            ready.append((f, e))
    if args.all:
        return ready[:int(env("DISTRIBUTE_MAX_PER_RUN", "10"))]
    return ready[-1:]


# =================================================================== run
def show_dry(plat, path, cap, ready):
    print(f"\n--- {plat.upper()}  {path.name}" + ("" if ready else "   (credentials missing: would be skipped)"))
    print(f"title/hook : {cap['title']}")
    print("caption    :\n" + "\n".join("   | " + ln for ln in cap["caption"].splitlines()))
    print(f"length     : {len(cap['caption'])} chars")
    print("requests   : " + json.dumps(UPLOADERS[plat](path, cap, dry=True), indent=2, ensure_ascii=False))


def process(file, entry, platforms, args, state):
    path = OUT / file
    results = []
    for p in platforms:
        rec = state.get(file, {}).get(p)
        if not pending(rec, args.retry_ambiguous):
            if rec:
                log(f"{file} / {p}: already {rec.get('status')}")
            continue
        cap = build_caption(p, entry)
        if args.dry_run:
            show_dry(p, path, cap, configured(p))
            continue
        lim = DURATION_LIMITS.get(p)
        dur = probe_duration(path) if lim else None
        if lim and dur and not lim[0] <= dur <= lim[1]:
            set_rec(state, file, p, status="skipped", reason=f"duration {dur:.0f}s outside {lim[0]}-{lim[1]}s")
            log(f"{file} / {p}: skipped, duration {dur:.0f}s outside {lim}")
            continue
        attempts = (rec or {}).get("attempts", 0) + 1
        set_rec(state, file, p, status="uploading", attempts=attempts, ambiguous=False, error=None)
        log(f"{file} / {p}: uploading (attempt {attempts})")
        try:
            post_id = UPLOADERS[p](path, cap)
            set_rec(state, file, p, status="uploaded", post_id=str(post_id), error=None)
            log(f"{file} / {p}: OK, post id {post_id}")
            results.append((p, True, str(post_id)))
        except UploadError as e:
            set_rec(state, file, p, status="failed", error=str(e)[:500], ambiguous=not e.retryable, post_id=e.post_id)
            log(f"{file} / {p}: FAILED{' (ambiguous: check the platform before retrying)' if not e.retryable else ''}: {e}")
            results.append((p, False, str(e)[:200]))
        except BaseException as e:                         # Ctrl-C, crash: we cannot know what happened
            set_rec(state, file, p, status="failed", error=f"{type(e).__name__}: {str(e)[:300]}", ambiguous=True)
            raise
    return results


# =================================================================== helper commands
def token_info(tok):
    """What kind of token is this? {"type": "PAGE"|"USER", ...}. Uses debug_token when META_APP_ID/SECRET are set,
    otherwise asks /me: a Page token answers with the Page itself (id == FB_PAGE_ID), a user token with a person."""
    if not tok:
        return {}
    if env("META_APP_ID") and env("META_APP_SECRET"):
        try:
            d = js(call("GET", f"{graph()}/debug_token", "debug_token", params={
                "input_token": tok, "access_token": f"{env('META_APP_ID')}|{env('META_APP_SECRET')}"})).get("data", {})
            if d.get("type"):
                return d
        except UploadError:
            pass
    try:
        me = js(call("GET", f"{graph()}/me", "token owner", params={"fields": "id,name", "access_token": tok}))
    except UploadError:
        return {}
    if me.get("id"):
        return {"type": "PAGE" if me["id"] == env("FB_PAGE_ID") else "USER", "owner": me.get("name")}
    return {}


def cmd_check(platforms):
    ok_all = True

    def rep(ok, msg):
        nonlocal ok_all
        ok_all &= ok
        print(("  OK    " if ok else "  FAIL  ") + msg)

    for p in platforms:
        if not configured(p):
            print(f"  --    {p}: no credentials in .env (will be skipped)")
            continue
        try:
            if p == "facebook":
                j = js(call("GET", f"{graph()}/{env('FB_PAGE_ID')}", "Facebook page", params={"fields": "id,name", "access_token": env("FB_PAGE_TOKEN")}))
                extra = ""
                if env("META_APP_ID") and env("META_APP_SECRET"):
                    d = js(call("GET", f"{graph()}/debug_token", "debug_token", params={
                        "input_token": env("FB_PAGE_TOKEN"), "access_token": f"{env('META_APP_ID')}|{env('META_APP_SECRET')}"})).get("data", {})
                    exp = d.get("expires_at") or d.get("data_access_expires_at")
                    extra = f"; token valid={d.get('is_valid')}, expires={'never' if not d.get('expires_at') else datetime.datetime.fromtimestamp(exp)}; scopes={','.join(d.get('scopes', []))}"
                ti = token_info(env("FB_PAGE_TOKEN"))
                if ti.get("type") and ti.get("type") != "PAGE":
                    rep(False, f"facebook: FB_PAGE_TOKEN is a {ti.get('type')} token, it must be a PAGE token (run --meta-setup again)")
                else:
                    rep(True, f"facebook: page '{j.get('name')}', token type {ti.get('type', 'unknown')}{extra}")
            elif p == "instagram":
                used = env("IG_ACCESS_TOKEN") or env("FB_PAGE_TOKEN")
                ti = token_info(used)
                if env("IG_ACCESS_TOKEN"):
                    print("  note  instagram: IG_ACCESS_TOKEN is set, so it is used INSTEAD of FB_PAGE_TOKEN. Normally leave it blank.")
                if ti.get("type") == "USER":
                    var = "IG_ACCESS_TOKEN" if env("IG_ACCESS_TOKEN") else "FB_PAGE_TOKEN"
                    rep(False, f"instagram: {var} is a USER token, which causes 'impersonating a user's page' errors. "
                               "Replace it with the Page token printed by: python distribute.py --meta-setup <token> "
                               "(and keep IG_ACCESS_TOKEN blank).")
                    continue
                j = js(call("GET", f"{graph()}/{env('IG_USER_ID')}", "Instagram account",
                            params={"fields": "id,username", "access_token": env("IG_ACCESS_TOKEN") or env("FB_PAGE_TOKEN")}))
                rep(True, f"instagram: @{j.get('username')}")
            elif p == "tiktok":
                tok = tiktok_token()
                j = js(call("POST", "https://open.tiktokapis.com/v2/post/publish/creator_info/query/", "TikTok creator info",
                            headers={"Authorization": f"Bearer {tok}", "Content-Type": "application/json; charset=UTF-8"}))
                d = j.get("data") or {}
                rep((j.get("error") or {}).get("code") in (None, "ok"), f"tiktok: @{d.get('creator_username')}, privacy options {d.get('privacy_level_options')}, max {d.get('max_video_post_duration_sec')}s")
            elif p == "pinterest":
                j = js(call("GET", "https://api.pinterest.com/v5/user_account", "Pinterest account", headers={"Authorization": f"Bearer {pinterest_token()}"}))
                rep(True, f"pinterest: {j.get('username')}")
        except UploadError as e:
            rep(False, f"{p}: {e}")
    return ok_all


REQUIRED_META_SCOPES = ("pages_show_list", "pages_read_engagement", "pages_manage_posts", "instagram_basic", "instagram_content_publish")


def cmd_meta_setup(short_token):
    app, secret = env("META_APP_ID"), env("META_APP_SECRET")
    if not (app and secret):
        sys.exit("Set META_APP_ID and META_APP_SECRET in .env first (App settings > Basic).")
    g = graph()
    j = js(call("GET", f"{g}/oauth/access_token", "token exchange", params={
        "grant_type": "fb_exchange_token", "client_id": app, "client_secret": secret, "fb_exchange_token": short_token}))
    ll = j.get("access_token")
    if not ll:
        sys.exit(f"exchange failed: {j}")
    d = js(call("GET", f"{g}/debug_token", "debug_token", params={"input_token": ll, "access_token": f"{app}|{secret}"})).get("data", {})
    granted = set(d.get("scopes") or [])
    missing = [x for x in REQUIRED_META_SCOPES if x not in granted]
    print(f"\nPermissions on your login token: {', '.join(sorted(granted)) or '(none)'}")
    if missing:
        print(f"MISSING: {', '.join(missing)}\n"
              "  -> In Graph API Explorer add these permissions, click Generate Access Token again, and in the Facebook dialog\n"
              "     tick your Page and your Instagram account. If a permission is not in the list, add it to your app first\n"
              "     (App Dashboard > Use cases > Customize > Permissions and features).\n")
    pages = js(call("GET", f"{g}/me/accounts", "pages", params={
        "fields": "id,name,access_token,instagram_business_account{id,username}", "limit": 50, "access_token": ll})).get("data", [])
    if not pages:
        sys.exit("No Pages returned. The token needs pages_show_list, and you must tick your Page in the login dialog "
                 "(you must also be an admin of the Page).")
    print("Page tokens made from a long-lived user token do not expire. Copy the block for YOUR page into .env:\n")
    for pg in pages:
        ig = (pg.get("instagram_business_account") or {})
        try:
            who = js(call("GET", f"{g}/me", "page token test", params={"fields": "id,name", "access_token": pg["access_token"]}))
            verdict = "# VERIFIED: this token works as the Page" if who.get("id") == pg["id"] else f"# WARNING: token answers as {who}"
        except UploadError as e:
            verdict = f"# WARNING: this token does NOT work yet: {str(e)[:160]}"
        print(f"# {pg['name']}\n{verdict}")
        print(f"FB_PAGE_ID={pg['id']}\nFB_PAGE_TOKEN={pg['access_token']}")
        print(f"IG_USER_ID={ig.get('id', '')}" + (f"    # @{ig.get('username')}" if ig else "    # no Instagram account linked to this Page"))
        print()
    print("# Optional experiment only (Instagram uploads normally work with the Page token): the long-lived USER token.\n"
          f"# IG_ACCESS_TOKEN={ll}")


TIKTOK_SCOPES = "user.info.basic,video.publish"


def cmd_tiktok_auth_url():
    key, redirect = env("TIKTOK_CLIENT_KEY"), env("TIKTOK_REDIRECT_URI")
    if not (key and redirect):
        sys.exit("Set TIKTOK_CLIENT_KEY and TIKTOK_REDIRECT_URI in .env first.")
    q = urllib.parse.urlencode({"client_key": key, "scope": TIKTOK_SCOPES, "response_type": "code", "redirect_uri": redirect, "state": "storystudio"})
    print("Open this URL while logged in to the TikTok account that will post, approve, then copy the `code=` value\n"
          "from the address bar of the page you are redirected to (it can be an error page; that is fine):\n\n"
          f"https://www.tiktok.com/v2/auth/authorize/?{q}\n\nThen run:  python distribute.py --tiktok-exchange THE_CODE")


def cmd_tiktok_exchange(code):
    key, secret, redirect = env("TIKTOK_CLIENT_KEY"), env("TIKTOK_CLIENT_SECRET"), env("TIKTOK_REDIRECT_URI")
    data = {"client_key": key, "client_secret": secret, "code": urllib.parse.unquote(code), "grant_type": "authorization_code", "redirect_uri": redirect}
    r = call("POST", "https://open.tiktokapis.com/v2/oauth/token/", "TikTok code exchange",
             headers={"Content-Type": "application/x-www-form-urlencoded", "Cache-Control": "no-cache"}, data=data)
    j = js(r)
    if not j.get("access_token"):
        sys.exit(f"exchange failed: {j}")
    tok_put("tiktok", {"seed": "", "access_token": j["access_token"], "refresh_token": j.get("refresh_token", ""),
                       "access_expires_at": time.time() + int(j.get("expires_in", 86400)),
                       "refresh_expires_at": time.time() + int(j.get("refresh_expires_in", 15552000)), "open_id": j.get("open_id")})
    print(f"Saved to {TOKENS.name} (scopes: {j.get('scope')}). From now on tokens refresh automatically; leave TIKTOK_REFRESH_TOKEN blank in .env.")


# =================================================================== main
def main():
    ap = argparse.ArgumentParser(description="Post story_pipeline videos to Facebook, Instagram, TikTok, Pinterest.")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--latest", action="store_true", help="newest video with a pending platform (default)")
    g.add_argument("--all", action="store_true", help="all videos with a pending platform")
    g.add_argument("--file", help="a specific output file name")
    ap.add_argument("--platforms", help="comma list, overrides DISTRIBUTE_PLATFORMS")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--retry-ambiguous", action="store_true")
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--ig-test", action="store_true", help="Instagram upload experiment (30 s copy + full video), publishes nothing")
    ap.add_argument("--baseline", action="store_true")
    ap.add_argument("--meta-setup", metavar="SHORT_USER_TOKEN")
    ap.add_argument("--tiktok-auth-url", action="store_true")
    ap.add_argument("--tiktok-exchange", metavar="CODE")
    ap.add_argument("--refresh-tokens", action="store_true")
    args = ap.parse_args()

    lock = open(LOCK, "w")
    if fcntl:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            log("another distribute run is active, exiting")
            return 0

    wanted = [p.strip().lower() for p in (args.platforms or env("DISTRIBUTE_PLATFORMS", ",".join(PLATFORMS))).split(",") if p.strip()]
    bad = [p for p in wanted if p not in PLATFORMS]
    if bad:
        sys.exit(f"unknown platform(s): {bad}. Choose from {PLATFORMS}")

    if args.meta_setup:
        return cmd_meta_setup(args.meta_setup)
    if args.tiktok_auth_url:
        return cmd_tiktok_auth_url()
    if args.tiktok_exchange:
        return cmd_tiktok_exchange(args.tiktok_exchange)
    if args.check:
        return 0 if cmd_check(wanted) else 1
    if args.ig_test:
        return cmd_ig_test(args.file)
    if args.refresh_tokens:
        if configured("tiktok"):
            tiktok_token(force=True)
            log("TikTok token refreshed")
        if env("PINTEREST_REFRESH_TOKEN"):
            pinterest_token(force=True)
            log("Pinterest token refreshed")
        return 0

    state = read_json(STATE, {})
    if args.baseline:
        n = 0
        for f, _ in collect_videos():
            for p in PLATFORMS:
                if p not in state.get(f, {}):
                    state.setdefault(f, {})[p] = {"status": "skipped", "reason": "baseline", "timestamp": now_iso()}
                    n += 1
        write_json(STATE, state)
        log(f"baseline: marked {n} existing video/platform pairs as skipped; only new videos will be posted")
        return 0

    if fcntl and env("DISTRIBUTE_WAIT_FOR_PIPELINE", "true").lower() != "false" and PIPELINE_LOCK.exists():
        try:
            pl = open(PIPELINE_LOCK, "w")
            fcntl.flock(pl, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(pl, fcntl.LOCK_UN)
        except OSError:
            log("story_pipeline.py is still running; try again next run")
            return 0

    active = [p for p in wanted if configured(p)]
    for p in wanted:
        if p not in active and not args.dry_run:
            log(f"{p}: no credentials in .env, skipping this platform")
    scope = wanted if args.dry_run else active
    if not scope:
        log("no platform has credentials; nothing to do (see env.distribute.example)")
        return 0

    todo = select(args, scope, state)
    if not todo:
        log("nothing new to distribute")
        return 0

    failures, lines = 0, []
    for file, entry in todo:
        log(f"=== {file}: {entry.get('title') or '(no title)'}")
        for plat, ok, info in process(file, entry, scope, args, state):
            lines.append(f"{'OK' if ok else 'FAILED'} {plat}: {info}")
            failures += (not ok)
    if lines and not args.dry_run:
        notify(("Distribution finished with errors" if failures else "Distribution OK") + "\n" + "\n".join(lines))
    return 1 if failures else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except Exception as e:
        notify(f"distribute.py crashed: {type(e).__name__}: {str(e)[:300]}")
        raise
