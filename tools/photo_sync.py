"""Photo sync: new pictures posted in one Discord channel -> pNN.jpg in this repo. The AlienLoft world's poster
slideshow reads p01.jpg, p02.jpg ... p99.jpg from this repo's GitHub Pages site, so new pictures show up in the world
without a world upload. Run every 10 minutes by .github/workflows/photo-sync.yml.

Settings (GitHub repo -> Settings -> Secrets and variables -> Actions):
  secret   DISCORD_TOKEN       the Discord application's token (Bot tab), never stored in the repo
  variable DISCORD_CHANNEL_ID  the one channel to watch
  variable SYNC_HISTORY        optional: "1" on the first run also takes pictures posted before the sync started
Also keeps count.txt (how many pictures p01.. there are, no gaps) for the world's shuffled slideshow.
State (committed with the pictures): photo_sync_state.json
  last_id  newest Discord message already looked at
  next     number the next picture gets; after p99 it starts again at p01, replacing the oldest
Rules: pictures uploaded to a message, pictures in FORWARDED messages, and pictures shown from links (image links,
GIF links, picture cards of sites like X / Instagram - not video thumbnails such as YouTube); spoiler-marked pictures
(SPOILER_...) and posts by other automated accounts are skipped; very small images (< 200 px) are skipped; iPhone
HEIC / AVIF photos are read too (pillow-heif); every picture is turned upright, flattened to JPG and shrunk to at most
1600 px (VRChat refuses pictures over 2048 px). Every message without a usable picture is logged with the reason.
MOVING PICTURES (GIFs, animated PNGs, Discord's GIF-button "GIFs" from Tenor / Giphy, which are really short videos):
pNN.jpg stays a still (the first frame / the preview picture), and aNN.jpg gets the frames in a grid on one JPEG
(at most 2048 x 2048: up to 64 frames, at most 15 per second; long ones lose frames) made with ffmpeg; anim.txt lists
them: "pNN cols rows frames ms-per-frame sheet-width sheet-height". The world flips through the grid; a world version
without that just keeps showing the still.
Manual run option "reread": read again everything after the newest picture already taken (pictures already copied
are never copied twice) - for posts an older version of this script did not understand.
Manual run option "regif": read the whole channel again for moving pictures that were taken as stills before (by an
older version) and add their aNN.jpg next to the still they have (found by how the still looks).
"""
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlparse

import requests

API = "https://discord.com/api/v10"
MAX_SLOTS = 99
MAX_SIDE = 1600
MIN_SIDE = 200
STATE = "photo_sync_state.json"
EXTS = (".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".heic", ".heif", ".avif")
EMBED_TYPES = ("image", "gifv", "rich", "article")   # link previews that carry a picture; "video" (YouTube...) is left out
UA = "DiscordBot (https://github.com/cookieekartt-cell/FriendPhotos, 1.0)"   # format Discord requires
# moving pictures -> frame sheets
SHEET = 2048                 # VRChat loads pictures up to 2048 x 2048
MAX_FRAMES = 64
MAX_FPS = 15
SMOOTH_FPS = 10              # a sheet with at least this many frames per second is good enough (no smaller cells)
CELL_TIERS = (300, 240, 180)   # smallest cell side tried, best first (never more than the picture's own size)
MAX_ANIM_SECONDS = 30
ANIM = "anim.txt"
MOVING_EXTS = (".gif", ".webp", ".apng")
MATCH_LIMIT = 12.0           # regif: mean grey difference (0..255, 16 x 16) under which a still is the same picture


def log(*a):
    print(*a, flush=True)


def discord_get(token, path, params=None):
    for attempt in range(5):
        r = requests.get(API + path, params=params, headers={"Authorization": "Bot " + token, "User-Agent": UA}, timeout=30)
        if r.status_code == 429:                       # rate limited: wait as told
            time.sleep(float(r.json().get("retry_after", 2)) + 0.5)
            continue
        r.raise_for_status()
        return r.json()
    raise RuntimeError("Discord kept rate limiting " + path)


def messages_after(token, channel, after):
    """All messages newer than `after`, oldest first."""
    out, cursor = [], after
    while True:
        batch = discord_get(token, f"/channels/{channel}/messages", {"after": cursor, "limit": 100})
        if not batch:
            break
        batch.sort(key=lambda m: int(m["id"]))
        out.extend(batch)
        cursor = batch[-1]["id"]
        if len(batch) < 100:
            break
    return out


def newest_id(token, channel):
    batch = discord_get(token, f"/channels/{channel}/messages", {"limit": 1})
    return batch[0]["id"] if batch else "0"


def is_picture(att):
    name = (att.get("filename") or "").lower()
    if name.startswith("spoiler_"):
        return False
    ctype = (att.get("content_type") or "").lower()
    return ctype.startswith("image/") or name.endswith(EXTS)


def moving_url(url, ctype=""):
    """The link itself if it may be a moving picture (GIF, animated PNG / WebP), else None."""
    path = urlparse(url or "").path.lower()
    return url if (ctype or "").lower() in ("image/gif", "image/apng") or path.endswith(MOVING_EXTS) else None


PNG_SIG = b"\x89PNG\r\n\x1a\n"


def is_apng(data):
    """An animated PNG (Discord calls those image/png and keeps the .png name): a PNG whose animation-control chunk
    (acTL, at least two frames) comes before its picture data."""
    if not data or data[:8] != PNG_SIG:
        return False
    i = 8
    while i + 8 <= len(data):
        size = int.from_bytes(data[i:i + 4], "big")
        kind = data[i + 4:i + 8]
        if kind == b"acTL":
            return size >= 8 and int.from_bytes(data[i + 8:i + 12], "big") >= 2
        if kind in (b"IDAT", b"IEND"):
            return False
        i += 12 + size
    return False


def maybe_png(url):
    """A .png link: it may be an animated PNG - only its contents tell."""
    return urlparse(url or "").path.lower().endswith(".png")


def pictures_in(m):
    """Every picture a message carries: (key, url, name, moving). key = the attachment id, or message id + position
    for a picture from a link (those have no id of their own). url = a still picture; moving = where the moving
    version is (a GIF, or the video behind a Discord "GIF" from Tenor / Giphy), else None. Covers the message itself
    and messages forwarded in it."""
    out = []
    parts = [m] + [s.get("message") or {} for s in m.get("message_snapshots", []) or []]
    for k, part in enumerate(parts):
        for att in part.get("attachments", []) or []:
            if is_picture(att):
                url = att.get("url") or att.get("proxy_url")
                out.append((str(att.get("id")), url, att.get("filename"), moving_url(url, att.get("content_type"))))
        for i, e in enumerate(part.get("embeds", []) or []):
            if (e.get("type") or "rich") not in EMBED_TYPES:
                continue
            media = e.get("image") or e.get("thumbnail") or {}
            url = media.get("proxy_url") or media.get("url")
            if url:
                video = e.get("video") or {}
                moving = (video.get("proxy_url") or video.get("url")) if e.get("type") == "gifv" else None
                out.append((f"{m['id']}:{k}:e{i}", url, f"link picture {i + 1}" + (f" ({e.get('provider', {}).get('name')})" if e.get("provider") else ""),
                            moving or moving_url(url)))
    return out


def why_nothing(m):
    """A short reason for the log when a message has no usable picture."""
    bits = []
    for part in [m] + [s.get("message") or {} for s in m.get("message_snapshots", []) or []]:
        for att in part.get("attachments", []) or []:
            bits.append(f"file {att.get('filename')} ({att.get('content_type') or '?'})")
        for e in part.get("embeds", []) or []:
            bits.append(f"link preview type {e.get('type')}" + ("" if (e.get("image") or e.get("thumbnail")) else " without picture"))
    return ", ".join(bits) if bits else "text only"


def to_jpg(data):
    """Upright, flattened, at most MAX_SIDE px, JPEG bytes; None if not a usable picture."""
    from PIL import Image, ImageOps   # imported here so the logic can be tested without Pillow
    try:
        from pillow_heif import register_heif_opener   # iPhone HEIC / AVIF; optional
        register_heif_opener()
    except Exception:
        pass
    try:
        im = Image.open(io.BytesIO(data))
        im.seek(0)                                    # first frame of a GIF
        im = ImageOps.exif_transpose(im)
    except Exception as e:
        log("   not readable:", e)
        return None
    if min(im.size) < MIN_SIDE:
        log("   too small:", im.size)
        return None
    if im.mode in ("RGBA", "LA", "P"):
        im = im.convert("RGBA")
        bg = Image.new("RGB", im.size, (0, 0, 0))
        bg.paste(im, mask=im.split()[-1])
        im = bg
    else:
        im = im.convert("RGB")
    im.thumbnail((MAX_SIDE, MAX_SIDE), Image.LANCZOS)
    buf = io.BytesIO()
    im.save(buf, "JPEG", quality=85, optimize=True)
    return buf.getvalue()


# ---------------------------------------------------------------- moving pictures (ffmpeg)
_FFMPEG = []


def ffmpeg_exe():
    """ffmpeg: the FFMPEG environment value, else the one pip's imageio-ffmpeg brings, else one on PATH; None if none."""
    if not _FFMPEG:
        exe = os.environ.get("FFMPEG", "").strip()
        if not (exe and os.path.exists(exe)):
            try:
                import imageio_ffmpeg
                exe = imageio_ffmpeg.get_ffmpeg_exe()
            except Exception:
                exe = shutil.which("ffmpeg")
        _FFMPEG.append(exe)
    return _FFMPEG[0]


def ffmpeg(args, data=None):
    exe = ffmpeg_exe()
    if not exe:
        raise RuntimeError("ffmpeg not found (pip install imageio-ffmpeg)")
    if data is None:
        return subprocess.run([exe, "-hide_banner", "-nostdin"] + args, stdin=subprocess.DEVNULL, capture_output=True, timeout=300)
    return subprocess.run([exe, "-hide_banner"] + args, input=data, capture_output=True, timeout=300)


def probe(path):
    """(width, height, seconds, frames) of a picture, animation or video - frames counted by decoding it (at most
    MAX_ANIM_SECONDS); None if ffmpeg cannot read it."""
    r = ffmpeg(["-i", path, "-t", str(MAX_ANIM_SECONDS), "-vf", "scale=8:8", "-f", "null", "-"])
    err = r.stderr.decode("utf-8", "replace")
    head = err.split("Output #0")[0]
    size = re.search(r"Video: [^\n]*?[ ,](\d{2,5})x(\d{2,5})\b", head)
    frames = re.findall(r"frame=\s*(\d+)", err)
    times = re.findall(r"time=(\d+):(\d\d):(\d\d(?:\.\d+)?)", err)
    if r.returncode != 0 or not size or not frames:
        return None
    w, h = int(size.group(1)), int(size.group(2))
    if re.search(r"rotation of -?(90|270)", head):      # phone videos stored sideways: ffmpeg turns the frames
        w, h = h, w
    secs = int(times[-1][0]) * 3600 + int(times[-1][1]) * 60 + float(times[-1][2]) if times else 0.0
    return w, h, secs, int(frames[-1])


def best_grid(w, h, n):
    """(scale, cols, rows): the grid for n frames of w x h that keeps them biggest inside SHEET x SHEET (never enlarged)."""
    best = None
    for cols in range(1, n + 1):
        rows = -(-n // cols)
        s = min(SHEET / (cols * w), SHEET / (rows * h), 1.0)
        if best is None or s > best[0] + 1e-9:
            best = (s, cols, rows)
    return best


def plan_sheet(w, h, secs, nsrc):
    """How many frames and how big: as many frames as the picture has (at most MAX_FPS per second, MAX_FRAMES), with
    cells at least CELL_TIERS[0] px on the short side; if that loses frames below SMOOTH_FPS, smaller cells."""
    want = max(2, min(MAX_FRAMES, nsrc, round(secs * MAX_FPS)))
    short = min(w, h)
    picks = []
    for floor_px in CELL_TIERS:
        target = min(floor_px, short)
        n = want
        while n > 2 and best_grid(w, h, n)[0] * short < target - 0.5:
            n -= 1
        picks.append(n)
        if n == want or n / secs >= SMOOTH_FPS:
            break
    n = picks[-1]
    s, cols, rows = best_grid(w, h, n)
    return {"n": n, "cols": cols, "rows": rows, "cw": max(2, int(w * s) // 2 * 2), "ch": max(2, int(h * s) // 2 * 2)}


def make_sheet(data):
    """A moving picture (GIF, animated PNG, or a short video such as a Discord "GIF" from Tenor) -> its frames in a grid
    on one JPEG, frame 0 at the top left, left to right, then down. Returns {"jpg", "entry": (cols, rows, frames,
    ms per frame, sheet width, sheet height), "size": (w, h), "sigs": [16 x 16 grey per frame]}; None if it does not
    move, is under MIN_SIDE px or cannot be read. Transparent parts become black (like the stills)."""
    with tempfile.TemporaryDirectory() as tmp:
        src = os.path.join(tmp, "src")
        with open(src, "wb") as fh:
            fh.write(data)
        info = probe(src)
        if not info:
            log("   moving picture: ffmpeg cannot read it")
            return None
        w, h, secs, nsrc = info
        if nsrc < 2 or secs <= 0:
            return None                                    # one frame: the still is all there is
        if min(w, h) < MIN_SIDE:
            log(f"   moving picture too small: {w}x{h}")
            return None
        p = plan_sheet(w, h, secs, nsrc)
        fps = p["n"] / secs
        cw, ch, cols = p["cw"], p["ch"], p["cols"]
        vf = f"fps={fps:.6f},scale={cw}:{ch}:flags=lanczos,format=rgba,premultiply=inplace=1,format=rgb24"
        r = ffmpeg(["-v", "error", "-i", src, "-t", f"{secs:.3f}", "-vf", vf, "-f", "rawvideo", "-pix_fmt", "rgb24", "-"])
        size, line = cw * ch * 3, cw * 3
        n = min(len(r.stdout) // size, p["n"])
        if n < 2:
            log("   moving picture: frames not readable", r.stderr.decode("utf-8", "replace")[-300:])
            return None
        rows = -(-n // cols)
        W, H = cols * cw, rows * ch
        sheet = bytearray(W * H * 3)                       # black where the last row has no frames
        for k in range(n):
            f0, x0, y0 = k * size, (k % cols) * line, (k // cols) * ch
            for y in range(ch):
                o = (y0 + y) * W * 3 + x0
                sheet[o:o + line] = r.stdout[f0 + y * line:f0 + (y + 1) * line]
        jpg = ffmpeg(["-v", "error", "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{W}x{H}", "-i", "-", "-frames:v", "1",
                      "-q:v", "3", "-pix_fmt", "yuvj420p", "-f", "mjpeg", "-"], data=bytes(sheet)).stdout
        if not jpg.startswith(b"\xff\xd8"):
            log("   moving picture: the JPEG was not written")
            return None
        g = ffmpeg(["-v", "error", "-i", src, "-t", f"{secs:.3f}", "-vf", f"fps={fps:.6f},scale=16:16,format=gray",
                    "-f", "rawvideo", "-pix_fmt", "gray", "-"]).stdout
        sigs = [g[i:i + 256] for i in range(0, len(g) - 255, 256)]
        ms = max(20, round(1000 * secs / p["n"]))
        return {"jpg": jpg, "entry": (cols, rows, n, ms, W, H), "size": (w, h), "sigs": sigs}


def still_signature(path):
    """(width, height, 16 x 16 grey) of a still picture file - to find which still a moving picture belongs to."""
    info = probe(path)
    g = ffmpeg(["-v", "error", "-i", path, "-vf", "scale=16:16,format=gray", "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "gray", "-"]).stdout
    return (info[0], info[1], g[:256]) if info and len(g) >= 256 else None


def sig_distance(a, b):
    return sum(abs(x - y) for x, y in zip(a, b)) / max(1, min(len(a), len(b)))


def read_anim(folder="."):
    """anim.txt -> {picture number: (cols, rows, frames, ms, width, height)}"""
    out, path = {}, os.path.join(folder, ANIM)
    if os.path.exists(path):
        for raw in open(path, encoding="utf-8"):
            p = raw.split()
            if len(p) == 7 and re.fullmatch(r"p\d\d", p[0]) and all(x.isdigit() for x in p[1:]):
                out[int(p[0][1:])] = tuple(int(x) for x in p[1:])
    return out


def write_anim(folder, anim):
    """anim.txt next to the pictures (the world reads it): only entries whose pNN.jpg and aNN.jpg both exist."""
    keep = {n: e for n, e in anim.items()
            if os.path.exists(os.path.join(folder, f"p{n:02d}.jpg")) and os.path.exists(os.path.join(folder, f"a{n:02d}.jpg"))}
    text = ("# moving pictures: pNN cols rows frames ms-per-frame sheet-width sheet-height (the frames are in aNN.jpg)\n"
            + "".join(f"p{n:02d} {' '.join(str(x) for x in e)}\n" for n, e in sorted(keep.items())))
    path = os.path.join(folder, ANIM)
    old = open(path, encoding="utf-8").read() if os.path.exists(path) else None
    if old != text:
        with open(path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        log(f"anim.txt: {len(keep)} moving pictures")
    return keep


def drop_moving(folder, anim, n):
    """pNN gets a new picture: its old frame sheet goes."""
    anim.pop(n, None)
    a = os.path.join(folder, f"a{n:02d}.jpg")
    if os.path.exists(a):
        os.remove(a)


def add_moving(folder, anim, n, sheet, name):
    with open(os.path.join(folder, f"a{n:02d}.jpg"), "wb") as fh:
        fh.write(sheet["jpg"])
    anim[n] = tuple(sheet["entry"])
    c, r, f, ms, W, H = anim[n]
    log(f"a{n:02d}.jpg <- {name}: {f} frames ({1000 / ms:.1f} per second), {c}x{r} grid, {W}x{H}, {len(sheet['jpg']) // 1024} KB")


def highest_existing(folder="."):
    nums = [int(m.group(1)) for f in os.listdir(folder) for m in [re.fullmatch(r"p(\d\d)\.jpg", f)] if m]
    return max(nums) if nums else 0


def gapless_count(folder="."):
    """How many pictures the world can use: p01, p02, ... up to the first missing number."""
    n = 0
    while n < MAX_SLOTS and os.path.exists(os.path.join(folder, f"p{n + 1:02d}.jpg")):
        n += 1
    return n


def write_count(folder="."):
    """count.txt next to the pictures: the world reads it to know how many there are (and to shuffle them)."""
    path = os.path.join(folder, "count.txt")
    n = str(gapless_count(folder))
    old = open(path).read().strip() if os.path.exists(path) else None
    if old != n:
        with open(path, "w") as fh:
            fh.write(n + "\n")
        log(f"count.txt: {old} -> {n}")
    return int(n)


def download(url):
    r = requests.get(url, headers={"User-Agent": UA}, timeout=60)
    r.raise_for_status()
    return r.content


SKIP_EMOJI = ("❌", "\U0001F6AB", "⛔")   # a cross mark, no-entry sign or no-entry reaction leaves a picture out
SEEN_KEEP = 3000                                   # attachment ids remembered (so nothing is copied twice)


def skipped_by_reaction(m):
    return any((r.get("emoji") or {}).get("name") in SKIP_EMOJI for r in m.get("reactions", []))


def in_done_ranges(mid, ranges):
    """Stretches of the channel (from, to] that were copied before attachment ids were remembered."""
    i = int(mid)
    return any(int(a) < i <= int(b) for a, b in ranges)


def snowflake_at(unix_seconds):
    """The Discord message id for a moment in time (messages after it are newer than that moment)."""
    return str(max(0, int(unix_seconds * 1000) - 1420070400000) << 22)


def remember_number(state, key, n):
    """Which picture number a Discord picture got (the newest SEEN_KEEP)."""
    nums = state.setdefault("numbers", {})
    nums.pop(key, None)
    nums[key] = n
    while len(nums) > SEEN_KEEP:
        nums.pop(next(iter(nums)))


def run(token, channel, folder=".", history=False, history_now=False, replace=False, reread=False, reread_days=0.0, convert=to_jpg, fetch=download, animate=make_sheet):
    """history: on the very first run also take older pictures. history_now: read the whole channel again now
    (pictures already copied are not copied twice). replace (only with history_now): remove the current pictures
    first, so the channel becomes the whole slideshow from p01."""
    state_path = os.path.join(folder, STATE)
    state = json.load(open(state_path)) if os.path.exists(state_path) else {}
    seen = list(state.get("seen", []))
    ranges = list(state.get("done_ranges", []))
    anim = read_anim(folder)
    if replace and not history_now:
        log("'replace' only works together with 'history' (it would leave the slideshow empty) - ignored")
        replace = False
    if replace:
        for f in os.listdir(folder):
            if re.fullmatch(r"[pa]\d\d\.jpg", f):
                os.remove(os.path.join(folder, f))
        state["next"] = 1
        state["numbers"] = {}
        seen = []
        ranges = []
        anim = {}
        log("replace: removed the current pictures, the channel's pictures start at p01")
    if "next" not in state:
        state["next"] = highest_existing(folder) % MAX_SLOTS + 1
    if history_now:
        state["last_id"] = "0"
    elif reread_days > 0:
        state["last_id"] = snowflake_at(time.time() - reread_days * 86400)
        log(f"reread: reading again the last {reread_days:g} days (after message {state['last_id']}); pictures already taken are not copied again")
    elif reread:
        ids = [int(s) for s in seen if str(s).isdigit()]
        if ids:
            state["last_id"] = str(max(ids))
            log(f"reread: reading again everything after the newest picture already taken (attachment {state['last_id']})")
        else:
            log("reread: no picture remembered yet - nothing to read again")
    if "last_id" not in state:
        if history:
            state["last_id"] = "0"
        else:
            state["last_id"] = newest_id(token, channel)
            state["seen"] = seen
            json.dump(state, open(state_path, "w"), indent=2)
            write_count(folder)
            log(f"first run: starting after message {state['last_id']} (older pictures are not taken); next picture = p{state['next']:02d}")
            return 0
    msgs = messages_after(token, channel, state["last_id"])
    # every usable picture, oldest first
    todo = []
    queued = set()        # the same picture twice in one batch (e.g. a post and its forward) is taken once
    for m in msgs:
        if m.get("author", {}).get("bot"):
            continue
        if skipped_by_reaction(m):
            log(f"   skipped (reaction) message {m['id']}")
            continue
        if in_done_ranges(m["id"], ranges):
            continue
        pics = pictures_in(m)
        if not pics:
            log(f"   message {m['id']}: no picture ({why_nothing(m)})")
        for key, url, name, moving in pics:
            if key in seen or key in queued:
                continue
            queued.add(key)
            todo.append((m, key, url, name, moving))
    if len(todo) > MAX_SLOTS:
        log(f"   {len(todo)} pictures - only the newest {MAX_SLOTS} fit, the {len(todo) - MAX_SLOTS} oldest are left out")
        todo = todo[-MAX_SLOTS:]
    added = 0
    for m, key, url, name, moving in todo:
        try:
            data = fetch(url)
            jpg = convert(data)
        except Exception as e:
            log("   download failed:", name, e)
            continue
        seen.append(key)
        if not jpg:
            log(f"   message {m['id']}: {name} not usable (unreadable or under {MIN_SIDE} px)")
            continue
        n = state["next"]
        with open(os.path.join(folder, f"p{n:02d}.jpg"), "wb") as fh:
            fh.write(jpg)
        log(f"p{n:02d}.jpg <- {name} ({len(jpg) // 1024} KB) from message {m['id']}")
        drop_moving(folder, anim, n)
        if not moving and is_apng(data):
            moving = url                  # an animated PNG: the moving version is the same file
        if moving:
            try:
                sheet = animate(data if moving == url else fetch(moving))
                if sheet:
                    add_moving(folder, anim, n, sheet, name)
            except Exception as e:
                log(f"   {name}: the moving version failed ({e}) - the still is used")
        remember_number(state, key, n)
        state["next"] = n % MAX_SLOTS + 1
        added += 1
    if msgs:
        state["last_id"] = msgs[-1]["id"]
    state["seen"] = seen[-SEEN_KEEP:]
    state["done_ranges"] = ranges
    json.dump(state, open(state_path, "w"), indent=2)
    write_count(folder)          # also catches pictures added by hand on GitHub
    write_anim(folder, anim)
    log(f"{len(msgs)} new messages, {added} pictures added; next picture = p{state['next']:02d}")
    return added


def regif(token, channel, folder=".", fetch=download, animate=make_sheet, signature=still_signature):
    """Moving pictures taken as stills by an older version: read the whole channel, make the frame sheet of every
    moving picture in it, and give it to each still pNN (without a sheet yet) that looks like one of its frames
    (same shape, 16 x 16 grey difference under MATCH_LIMIT; the closest wins)."""
    state_path = os.path.join(folder, STATE)
    state = json.load(open(state_path)) if os.path.exists(state_path) else {}
    anim = read_anim(folder)
    stills = {}
    for f in sorted(os.listdir(folder)):
        mm = re.fullmatch(r"p(\d\d)\.jpg", f)
        if mm and int(mm.group(1)) not in anim:
            s = signature(os.path.join(folder, f))
            if s:
                stills[int(mm.group(1))] = s
    msgs = messages_after(token, channel, "0")
    log(f"regif: {len(msgs)} messages, {len(stills)} stills without a moving version")
    cands, done_urls, pngs, apngs = [], set(), 0, 0
    for m in msgs:
        if m.get("author", {}).get("bot") or skipped_by_reaction(m):
            continue
        for key, url, name, moving in pictures_in(m):
            data = None
            if not moving and maybe_png(url) and url not in done_urls:
                # a .png may be animated: fetch it and look
                done_urls.add(url)
                try:
                    data = fetch(url)
                except Exception as e:
                    log(f"   {name} (message {m['id']}): failed - {e}")
                    continue
                pngs += 1
                if not is_apng(data):
                    continue
                apngs += 1
                moving = url
            if not moving or (data is None and moving in done_urls):
                continue
            done_urls.add(moving)
            try:
                sheet = animate(data if data is not None else fetch(moving))
            except Exception as e:
                log(f"   {name} (message {m['id']}): failed - {e}")
                continue
            if sheet:
                cands.append((key, name, m["id"], sheet))
    log(f"regif: {len(cands)} moving pictures in the channel ({pngs} PNG files looked at, {apngs} of them animated)")
    found = 0
    for n, (sw, sh, sg) in sorted(stills.items()):
        best = None
        for key, name, mid, sheet in cands:
            w, h = sheet["size"]
            if abs(sw / sh - w / h) > 0.04 * (w / h):
                continue
            d = min(sig_distance(sg, f) for f in sheet["sigs"]) if sheet["sigs"] else 999
            if best is None or d < best[0]:
                best = (d, key, name, mid, sheet)
        if best and best[0] < MATCH_LIMIT:
            d, key, name, mid, sheet = best
            add_moving(folder, anim, n, sheet, f"{name} from message {mid} (looks {d:.1f} apart)")
            remember_number(state, key, n)
            found += 1
        elif best and best[0] < 3 * MATCH_LIMIT:
            log(f"   p{n:02d}: nearest moving picture {best[2]} is {best[0]:.1f} apart - not the same, left as it is")
    json.dump(state, open(state_path, "w"), indent=2)
    write_anim(folder, anim)
    log(f"regif: {found} stills got their moving version")
    return found


if __name__ == "__main__":
    token = os.environ.get("DISCORD_TOKEN", "").strip()
    channel = os.environ.get("DISCORD_CHANNEL_ID", "").strip()
    if not token or not channel:
        log("DISCORD_TOKEN secret or DISCORD_CHANNEL_ID variable not set - nothing to do")
        sys.exit(0)
    log(f"ffmpeg for moving pictures: {ffmpeg_exe() or 'NOT FOUND - moving pictures stay stills'}")
    run(token, channel,
        history=os.environ.get("SYNC_HISTORY", "").strip() == "1",
        history_now=os.environ.get("SYNC_HISTORY_NOW", "").strip().lower() == "true",
        replace=os.environ.get("SYNC_REPLACE", "").strip().lower() == "true",
        reread=os.environ.get("SYNC_REREAD", "").strip().lower() == "true",
        reread_days=float(os.environ.get("SYNC_REREAD_DAYS", "").strip() or 0))
    if os.environ.get("SYNC_REGIF", "").strip().lower() == "true":
        regif(token, channel)
