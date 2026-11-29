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
Rules: image attachments only; spoiler-marked pictures (SPOILER_...) and posts by other automated accounts are
skipped; very small images (< 200 px) are skipped; every picture is turned upright, flattened to JPG and shrunk to
at most 1600 px (VRChat refuses pictures over 2048 px).
"""
import io
import json
import os
import re
import sys
import time

import requests

API = "https://discord.com/api/v10"
MAX_SLOTS = 99
MAX_SIDE = 1600
MIN_SIDE = 200
STATE = "photo_sync_state.json"
EXTS = (".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp")
UA = "DiscordBot (https://github.com/cookieekartt-cell/FriendPhotos, 1.0)"   # format Discord requires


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


def to_jpg(data):
    """Upright, flattened, at most MAX_SIDE px, JPEG bytes; None if not a usable picture."""
    from PIL import Image, ImageOps   # imported here so the logic can be tested without Pillow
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


def run(token, channel, folder=".", history=False, history_now=False, replace=False, convert=to_jpg, fetch=download):
    """history: on the very first run also take older pictures. history_now: read the whole channel again now
    (pictures already copied are not copied twice). replace (only with history_now): remove the current pictures
    first, so the channel becomes the whole slideshow from p01."""
    state_path = os.path.join(folder, STATE)
    state = json.load(open(state_path)) if os.path.exists(state_path) else {}
    seen = list(state.get("seen", []))
    ranges = list(state.get("done_ranges", []))
    if replace and not history_now:
        log("'replace' only works together with 'history' (it would leave the slideshow empty) - ignored")
        replace = False
    if replace:
        for f in os.listdir(folder):
            if re.fullmatch(r"p\d\d\.jpg", f):
                os.remove(os.path.join(folder, f))
        state["next"] = 1
        seen = []
        ranges = []
        log("replace: removed the current pictures, the channel's pictures start at p01")
    if "next" not in state:
        state["next"] = highest_existing(folder) % MAX_SLOTS + 1
    if history_now:
        state["last_id"] = "0"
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
    for m in msgs:
        if m.get("author", {}).get("bot"):
            continue
        if skipped_by_reaction(m):
            log(f"   skipped (reaction) message {m['id']}")
            continue
        if in_done_ranges(m["id"], ranges):
            continue
        for att in m.get("attachments", []):
            if is_picture(att) and str(att.get("id")) not in seen:
                todo.append((m, att))
    if len(todo) > MAX_SLOTS:
        log(f"   {len(todo)} pictures - only the newest {MAX_SLOTS} fit, the {len(todo) - MAX_SLOTS} oldest are left out")
        todo = todo[-MAX_SLOTS:]
    added = 0
    for m, att in todo:
        try:
            jpg = convert(fetch(att["url"]))
        except Exception as e:
            log("   download failed:", att.get("filename"), e)
            continue
        seen.append(str(att.get("id")))
        if not jpg:
            continue
        n = state["next"]
        with open(os.path.join(folder, f"p{n:02d}.jpg"), "wb") as fh:
            fh.write(jpg)
        log(f"p{n:02d}.jpg <- {att.get('filename')} ({len(jpg) // 1024} KB) from message {m['id']}")
        state["next"] = n % MAX_SLOTS + 1
        added += 1
    if msgs:
        state["last_id"] = msgs[-1]["id"]
    state["seen"] = seen[-SEEN_KEEP:]
    state["done_ranges"] = ranges
    json.dump(state, open(state_path, "w"), indent=2)
    write_count(folder)          # also catches pictures added by hand on GitHub
    log(f"{len(msgs)} new messages, {added} pictures added; next picture = p{state['next']:02d}")
    return added


if __name__ == "__main__":
    token = os.environ.get("DISCORD_TOKEN", "").strip()
    channel = os.environ.get("DISCORD_CHANNEL_ID", "").strip()
    if not token or not channel:
        log("DISCORD_TOKEN secret or DISCORD_CHANNEL_ID variable not set - nothing to do")
        sys.exit(0)
    run(token, channel,
        history=os.environ.get("SYNC_HISTORY", "").strip() == "1",
        history_now=os.environ.get("SYNC_HISTORY_NOW", "").strip().lower() == "true",
        replace=os.environ.get("SYNC_REPLACE", "").strip().lower() == "true")
