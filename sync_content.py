#!/usr/bin/env python3
"""
Viral Content Sync — Supabase edition
--------------------------------------
Scrapes one tracker's competitors via Apify (profiles for follower counts,
then recent posts), keeps the standout posts, and UPSERTS into the Supabase
`posts` table.

A post is kept when it clears a small noise floor AND passes ANY of three
tests (OR, not AND -- the old AND rule starved small and large accounts
alike):
  1. engagement rate  >= MIN_ER
  2. comments         >= MIN_COMMENTS
  3. engagements      >= OUTLIER_X x that account's OWN median engagements
     (median taken over the posts scraped this run -- a real baseline, so a
     5k-follower account is judged against itself, not against a 300k one)
On top of that, every account always contributes its TOP_N_PER_COMP best
posts, so a quiet week still fills the dashboard instead of showing zero.

Widening the filter costs NOTHING extra on Apify: the scrape already pulls
every post, the filter only decides what gets stored.

Upsert notes: existing posts get their metrics/video URL refreshed (fresh
CDN links let previously skipped videos transcribe); status / transcript /
ai_breakdown are never in the payload, so worked rows are never clobbered.
engagement_rate and viral_score are generated columns — never written.

Platforms are picked by TRACKER:
  IG / AI  Instagram       (Apify)
  YT       YouTube         (official YouTube Data API v3, free quota)
  XHS      Xiaohongshu     (Apify)
YT / XHS rows also fill the extra columns added by schema.sql (views,
platform, author_name, author_url); IG rows never touch them.

Env (required): TRACKER ("IG", "AI", "YT" or "XHS"), SUPABASE_URL,
                SUPABASE_SERVICE_ROLE_KEY, plus APIFY_TOKEN (IG/AI/XHS)
                or YOUTUBE_API_KEY (YT)
Env (tuning, all optional -- set as GitHub Actions *Variables*):
     MIN_ER (0.02)  MIN_COMMENTS (15)  MIN_ENGAGE (20)  OUTLIER_X (1.5)
     TOP_N_PER_COMP (3)  MAX_PER_COMP (15)  DAYS_BACK (60)
     RESULTS_LIMIT (50)  MAX_ROWS (2500)
     XHS_RESULTS_LIMIT (20)  -- Xiaohongshu is billed per note, so it gets
                                its own, smaller default
"""

import json
import os
import re
import statistics
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

from handles import normalize_handle

TRACKER = (os.environ.get("TRACKER") or "AI").strip().upper()
SUPABASE_URL = (os.environ.get("SUPABASE_URL") or "").rstrip("/")

POLL_INTERVAL = 30
POLL_TIMEOUT = 900
PROTECTED = ("拍摄中", "已处理")


def _envf(name, default):
    try:
        return float(os.environ.get(name) or default)
    except ValueError:
        return float(default)


def _envi(name, default):
    try:
        return int(float(os.environ.get(name) or default))
    except ValueError:
        return int(default)


# --- tuning knobs (GitHub Actions Variables; defaults are the loose set) ---
MIN_ER         = _envf("MIN_ER", 0.02)        # 2% engagement rate
MIN_COMMENTS   = _envi("MIN_COMMENTS", 15)    # absolute comment count
MIN_ENGAGE     = _envi("MIN_ENGAGE", 20)      # noise floor: likes+comments
OUTLIER_X      = _envf("OUTLIER_X", 1.5)      # x the account's own median
TOP_N_PER_COMP = _envi("TOP_N_PER_COMP", 3)   # always keep each account's best N
MAX_PER_COMP   = _envi("MAX_PER_COMP", 15)    # cap per account, so one big
                                              # account cannot flood the board
DAYS_BACK      = _envi("DAYS_BACK", 60)       # lookback window (free volume)
RESULTS_LIMIT  = _envi("RESULTS_LIMIT", 50)   # posts scraped per account (costs $)
MAX_ROWS       = _envi("MAX_ROWS", 2500)      # dashboard payload cap
XHS_RESULTS_LIMIT = _envi("XHS_RESULTS_LIMIT", 20)  # notes per creator (costs $)


# ---------------------------------------------------------------------------
# HTTP helpers
# ---------------------------------------------------------------------------


def _request(url, method="GET", data=None, headers=None, timeout=60):
    hdrs = headers or {}
    body = None
    if data is not None:
        body = json.dumps(data).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=body, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            try:
                return json.loads(raw)
            except (json.JSONDecodeError, ValueError):
                return raw
    except urllib.error.HTTPError as exc:
        print(f"  HTTP {exc.code} for {method} {url[:100]}")
        print(f"  Response: {exc.read().decode('utf-8', errors='replace')[:400]}")
        raise


def sb(path, method="GET", data=None, prefer=None):
    key = os.environ["SUPABASE_SERVICE_ROLE_KEY"]
    headers = {"apikey": key}  # new-style keys are not JWTs: apikey header only
    if prefer:
        headers["Prefer"] = prefer
    return _request(f"{SUPABASE_URL}/rest/v1/{path}", method, data, headers, 60)


# ---------------------------------------------------------------------------
# Competitors (self-service list in Supabase)
# ---------------------------------------------------------------------------


def fetch_competitors():
    rows = sb(f"competitors?select=username&tracker=eq.{TRACKER}&active=is.true")
    names = []
    for r in rows:
        raw = (r.get("username") or "").strip()
        n = normalize_handle(raw)
        if raw and not n:
            print(f"  WARNING: skipping non-profile link: {raw[:60]}")
            continue
        if n:
            names.append(n)
    return names


def suggest_competitors(profile_items):
    """Rolling shortlist: replace last week's un-adopted suggestions with
    this week's most frequent unseen related profiles."""
    existing = {(r.get("username") or "").lower().lstrip("@")
                for r in sb("competitors?select=username")}
    counts = {}
    for prof in profile_items:
        for rp in (prof.get("relatedProfiles") or []):
            u = (rp.get("username") or "").strip().lower()
            if u and u not in existing:
                counts[u] = counts.get(u, 0) + 1
    top = sorted(counts.items(), key=lambda x: -x[1])[:8]
    if not top:
        print("[Suggest] no new related profiles this run")
        return
    # clear old un-adopted suggestions for this tracker
    pat = urllib.parse.quote("系统推荐*")
    sb(f"competitors?tracker=eq.{TRACKER}&active=is.false&notes=like.{pat}",
       method="DELETE", prefer="return=minimal")
    today = datetime.now(timezone.utc).date().isoformat()
    sb("competitors", method="POST", prefer="return=minimal", data=[
        {"username": u, "tracker": TRACKER, "active": False,
         "notes": f"系统推荐 {today}(相关度 {n})— 觉得好就把 active 打勾"}
        for u, n in top
    ])
    print(f"[Suggest] refreshed shortlist: {', '.join(u for u, _ in top)}")


# ---------------------------------------------------------------------------
# Apify
# ---------------------------------------------------------------------------


def run_actor(token, actor_id, actor_input, label):
    print(f"[{label}] {actor_id}...")
    result = _request(f"https://api.apify.com/v2/acts/{actor_id}/runs?token={token}",
                      "POST", actor_input, timeout=120)
    run_id = result["data"]["id"]
    print(f"  run {run_id}")
    deadline = time.time() + POLL_TIMEOUT
    while time.time() < deadline:
        time.sleep(POLL_INTERVAL)
        st = _request(f"https://api.apify.com/v2/actor-runs/{run_id}?token={token}",
                      timeout=30)["data"]
        print(f"  {st['status']}")
        if st["status"] == "SUCCEEDED":
            items = _request(
                f"https://api.apify.com/v2/datasets/{st['defaultDatasetId']}/items"
                f"?token={token}&clean=true", timeout=120)
            return items if isinstance(items, list) else []
        if st["status"] in ("FAILED", "ABORTED", "TIMED-OUT"):
            raise RuntimeError(f"Apify run ended: {st['status']}")
    # abort so a run nobody will fetch stops billing
    try:
        _request(f"https://api.apify.com/v2/actor-runs/{run_id}/abort?token={token}",
                 "POST", timeout=30)
        print(f"  aborted {run_id} to stop billing")
    except Exception as exc:
        print(f"  WARNING: could not abort {run_id}: {exc}")
    raise TimeoutError(f"run {run_id} exceeded {POLL_TIMEOUT}s — fewer competitors "
                       f"or a higher POLL_TIMEOUT needed")


# ---------------------------------------------------------------------------
# Transform
# ---------------------------------------------------------------------------


def parse_date(v):
    if isinstance(v, (int, float)):
        return datetime.fromtimestamp(v, tz=timezone.utc).date().isoformat()
    if isinstance(v, str):
        try:
            return datetime.fromisoformat(v.replace("Z", "+00:00")).date().isoformat()
        except ValueError:
            pass
    return None


def post_type(p):
    m = {"Image": "Image", "Video": "Video", "Sidecar": "Carousel", "Reel": "Reel"}
    return m.get((p.get("type") or "").strip(),
                 "Video" if p.get("isVideo") else "Image")


def make_rec(row):
    """Wrap a finished row with the numbers the keep/drop filter judges."""
    likes, comments, fol = row["likes"], row["comments"], row["followers"]
    return {
        "row": row,
        "eng": likes + comments,
        "er": (likes + comments) / fol,
        "comments": comments,
        # same weighting the dashboard sorts by, so "top N" means the same thing
        "score": (likes + comments * 3) / fol * 100,
    }


def ig_records(posts, followers_map, today):
    """Instagram scrape -> {account: [record, ...]} (plus skip counters)."""
    by_comp, nofol, broken = {}, 0, 0
    for p in posts:
        if p.get("error") or not p.get("shortCode"):
            broken += 1
            continue
        u = (p.get("ownerUsername") or (p.get("owner") or {}).get("username") or "")
        u = u.lower().strip()
        fol = followers_map.get(u, 0)
        if not fol:
            nofol += 1
            continue
        likes = int(p.get("likesCount") or p.get("likes") or 0)
        comments = int(p.get("commentsCount") or p.get("comments") or 0)
        pt = post_type(p)
        tags = p.get("hashtags") or []
        by_comp.setdefault(u, []).append(make_rec({
            "post_id": p["shortCode"],
            "tracker": TRACKER,
            "competitor": u,
            "caption": (p.get("caption") or "")[:5000],
            "post_type": pt,
            "likes": likes,
            "comments": comments,
            "followers": fol,
            "post_date": parse_date(p.get("timestamp")),
            "post_url": f"https://www.instagram.com/p/{p['shortCode']}/",
            "thumbnail_url": p.get("displayUrl") or p.get("imageUrl") or None,
            "video_url": p.get("videoUrl") or None,
            "hashtags": ", ".join(tags) if isinstance(tags, list) else str(tags),
            "is_video": bool(p.get("isVideo") or pt in ("Video", "Reel")),
            "last_synced": today,
        }))
    return by_comp, nofol, broken


def select_rows(by_comp, nofol=0, broken=0):
    """Judge each account against ITSELF, and guarantee every account
    contributes its best few posts. Same rule for every platform."""
    rows, below_total, rescued_total = [], 0, 0
    print(f"  {'账号':<24}{'抓到':>5}{'入选':>5}{'补位':>5}  基准/中位互动")
    for u in sorted(by_comp):
        recs = by_comp[u]
        engs = [r["eng"] for r in recs]
        med = statistics.median(engs) if len(engs) >= 3 else 0
        keep_ids, kept = set(), []
        for r in recs:
            if r["eng"] < MIN_ENGAGE:
                continue
            if (r["er"] >= MIN_ER
                    or r["comments"] >= MIN_COMMENTS
                    or (med > 0 and r["eng"] >= OUTLIER_X * med)):
                keep_ids.add(r["row"]["post_id"])
                kept.append(r)
        passed = len(kept)
        # safety net: a quiet account still contributes its best posts
        rescued = 0
        if passed < TOP_N_PER_COMP:
            for r in sorted(recs, key=lambda r: -r["score"]):
                if r["row"]["post_id"] in keep_ids:
                    continue
                keep_ids.add(r["row"]["post_id"])
                kept.append(r)
                rescued += 1
                if len(kept) >= TOP_N_PER_COMP:
                    break
        # cap: keep the best MAX_PER_COMP so one large account cannot flood
        capped = 0
        if len(kept) > MAX_PER_COMP:
            kept.sort(key=lambda r: -r["score"])
            capped = len(kept) - MAX_PER_COMP
            kept = kept[:MAX_PER_COMP]
        below_total += len(recs) - passed
        rescued_total += rescued
        rows.extend(r["row"] for r in kept)
        note = f" · 超额截掉 {capped}" if capped else ""
        print(f"  @{u:<23}{len(recs):>5}{len(kept):>5}{rescued:>5}  "
              f"中位 {int(med)} 互动 · {recs[0]['row']['followers']:,} 粉{note}")

    print(f"  ── 合计 {len(rows)} 条入库 "
          f"({len(rows) - rescued_total} 达标 + {rescued_total} 补位) | "
          f"{below_total} 条未达标 | {nofol} 条缺粉丝数 | {broken} 条抓取失败")
    if len(rows) < 20:
        print("  提示: 内容偏少。到仓库 Settings → Variables 调松阈值，例如")
        print("        MIN_ER=0.01  MIN_COMMENTS=8  OUTLIER_X=1.2  TOP_N_PER_COMP=5")
        print("        想要每个账号更多条 → 调大 MAX_PER_COMP")
        print("        或在 Supabase 的 competitors 表多加几个竞对账号。")
    return rows


# ---------------------------------------------------------------------------
# YouTube (official Data API v3 — free daily quota, no Apify)
# ---------------------------------------------------------------------------

YT_API = "https://www.googleapis.com/youtube/v3"
YT_CHANNEL_ID = re.compile(r"UC[\w-]{22}")
YT_DUR = re.compile(r"PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?")
YT_SHORT_MAX_S = 60   # <= 60s counts as a Short (the label is a heuristic)


def yt_get(path, **params):
    # key goes in a header, not the URL, so it can never end up in a log line
    headers = {"x-goog-api-key": os.environ["YOUTUBE_API_KEY"]}
    return _request(f"{YT_API}/{path}?{urllib.parse.urlencode(params)}",
                    headers=headers, timeout=30)


def yt_seconds(iso):
    m = YT_DUR.fullmatch(iso or "")
    if not m:
        return 0
    h, mi, s = (int(x or 0) for x in m.groups())
    return h * 3600 + mi * 60 + s


def yt_channel(name):
    """Channel by handle (@name) or channel id (UC...)."""
    if YT_CHANNEL_ID.fullmatch(name):
        params = {"id": name}
    else:
        params = {"forHandle": "@" + name.lstrip("@")}
    res = yt_get("channels", part="snippet,statistics,contentDetails", **params)
    items = res.get("items") or []
    return items[0] if items else None


def yt_recent_ids(playlist_id, cutoff, limit):
    """Newest-first upload ids published after `cutoff`."""
    ids, token = [], None
    while len(ids) < limit:
        params = {"part": "contentDetails", "playlistId": playlist_id,
                  "maxResults": min(50, limit - len(ids))}
        if token:
            params["pageToken"] = token
        res = yt_get("playlistItems", **params)
        stop = False
        for it in res.get("items") or []:
            cd = it.get("contentDetails") or {}
            when = cd.get("videoPublishedAt") or ""
            if when and when < cutoff:
                stop = True  # uploads are newest-first: everything after is older
                break
            if cd.get("videoId"):
                ids.append(cd["videoId"])
        token = res.get("nextPageToken")
        if stop or not token:
            break
    return ids


def sync_youtube(names, today):
    cutoff = (datetime.now(timezone.utc) - timedelta(days=DAYS_BACK)).strftime(
        "%Y-%m-%dT%H:%M:%SZ")
    by_comp, nofol, broken = {}, 0, 0
    for name in names:
        key = name.lower()
        try:
            ch = yt_channel(name)
        except Exception as exc:
            print(f"  {name}: channel lookup failed ({exc})")
            broken += 1
            continue
        if not ch:
            print(f"  {name}: channel not found — use the @handle or a UC... channel id")
            continue
        stats = ch.get("statistics") or {}
        subs = int(stats.get("subscriberCount") or 0)
        if stats.get("hiddenSubscriberCount") or not subs:
            print(f"  {name}: subscriber count hidden — skipped (rate needs it)")
            nofol += 1
            continue
        uploads = ((ch.get("contentDetails") or {}).get("relatedPlaylists") or {}).get("uploads")
        if not uploads:
            continue
        ids = yt_recent_ids(uploads, cutoff, RESULTS_LIMIT)
        title = (ch.get("snippet") or {}).get("title") or name
        author_url = f"https://www.youtube.com/channel/{ch['id']}"
        for i in range(0, len(ids), 50):
            vids = yt_get("videos", part="snippet,statistics,contentDetails",
                          id=",".join(ids[i:i + 50])).get("items") or []
            for v in vids:
                sn, st = v.get("snippet") or {}, v.get("statistics") or {}
                secs = yt_seconds((v.get("contentDetails") or {}).get("duration"))
                short = 0 < secs <= YT_SHORT_MAX_S
                desc = sn.get("description") or ""
                tags = sn.get("tags") or re.findall(r"#([^\s#]+)", desc)
                thumbs = sn.get("thumbnails") or {}
                thumb = next((thumbs[k]["url"] for k in ("maxres", "standard", "high", "medium", "default")
                              if k in thumbs), None)
                vid = v["id"]
                by_comp.setdefault(key, []).append(make_rec({
                    "post_id": vid,
                    "tracker": TRACKER,
                    "competitor": key,
                    "caption": f"{sn.get('title') or ''}\n\n{desc}".strip()[:5000],
                    "post_type": "Short" if short else "Video",
                    "likes": int(st.get("likeCount") or 0),
                    "comments": int(st.get("commentCount") or 0),
                    "followers": subs,
                    "post_date": (sn.get("publishedAt") or "")[:10] or None,
                    "post_url": (f"https://www.youtube.com/shorts/{vid}" if short
                                 else f"https://www.youtube.com/watch?v={vid}"),
                    "thumbnail_url": thumb,
                    "video_url": None,  # no downloadable file; transcripts come from captions
                    "hashtags": ", ".join(tags),
                    "is_video": True,
                    "last_synced": today,
                    "views": int(st.get("viewCount") or 0),
                    "platform": "youtube",
                    "author_name": title,
                    "author_url": author_url,
                }))
        print(f"  {name}: {subs:,} subs, {len(ids)} videos in last {DAYS_BACK} days")
    return by_comp, nofol, broken


# ---------------------------------------------------------------------------
# Xiaohongshu (Apify: zen-studio/rednote-user-profile-scraper — profile + notes
# in one run, billed per note, so XHS_RESULTS_LIMIT defaults to a small 20)
# ---------------------------------------------------------------------------

XHS_ACTOR = os.environ.get("XHS_ACTOR") or "zen-studio~rednote-user-profile-scraper"
XHS_TOPIC = re.compile(r"\[话题\]#")                       # '#tag[话题]#' -> '#tag'
XHS_TAG = re.compile(r"#([^#\[\s]+)\[话题\]#")


def cn_int(v):
    """XHS sometimes serves counts as text: '1.2万', '3.4w', '1234', '10万+'."""
    if isinstance(v, (int, float)):
        return int(v)
    s = str(v or "").strip().replace(",", "").rstrip("+")
    if not s:
        return 0
    mult = 1
    if s[-1] in "万wW":
        mult, s = 10000, s[:-1]
    elif s[-1] in "亿":
        mult, s = 100000000, s[:-1]
    try:
        return int(float(s) * mult)
    except ValueError:
        return 0


def xhs_video_url(note):
    """Best playable stream URL out of video_info_v2 (nested, shape varies)."""
    info = note.get("video_info_v2") or note.get("video") or {}
    stream = (info.get("media") or {}).get("stream") or {}
    for codec in ("h264", "h265", "av1"):
        for s in stream.get(codec) or []:
            if s.get("master_url"):
                return s["master_url"]
    found = []

    def walk(o):
        if isinstance(o, dict):
            for k, v in o.items():
                if k in ("master_url", "masterUrl") and isinstance(v, str):
                    found.append(v)
                else:
                    walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)
    walk(info)
    return found[0] if found else None


def xhs_date(ts):
    try:
        ts = float(ts)
    except (TypeError, ValueError):
        return None
    if ts > 1e12:  # milliseconds
        ts /= 1000
    return datetime.fromtimestamp(ts, tz=timezone.utc).date().isoformat()


def sync_xhs(names, token, today):
    items = run_actor(token, XHS_ACTOR,
                      {"profileUrls": names, "includeNotes": True,
                       "maxNotesPerProfile": XHS_RESULTS_LIMIT}, "Xiaohongshu")
    cutoff = (datetime.now(timezone.utc) - timedelta(days=DAYS_BACK)).date().isoformat()
    key_by_input = {n: n.lower() for n in names}
    by_comp, nofol, broken, old = {}, 0, 0, 0
    for it in items:
        prof = it.get("profile") or {}
        key = key_by_input.get(it.get("_input")) or (it.get("_user_id") or "").lower()
        fans = cn_int(prof.get("fans"))
        if it.get("error") or not key:
            broken += 1
            continue
        if not fans:
            nofol += len(it.get("notes") or [])
            continue
        uid = prof.get("userid") or it.get("_user_id") or ""
        name = prof.get("nickname") or key
        for n in it.get("notes") or []:
            nid = n.get("id")
            if not nid:
                broken += 1
                continue
            date = xhs_date(n.get("create_time"))
            if date and date < cutoff:
                old += 1
                continue
            raw = n.get("desc") or ""
            body = XHS_TOPIC.sub("", raw).strip()
            title = (n.get("title") or "").strip()
            caption = f"{title}\n\n{body}".strip() if title and title not in body else (body or title or (n.get("display_title") or ""))
            imgs = n.get("images_list") or []
            is_video = n.get("type") == "video"
            by_comp.setdefault(key, []).append(make_rec({
                "post_id": nid,
                "tracker": TRACKER,
                "competitor": key,
                "caption": caption[:5000],
                "post_type": "Video" if is_video else ("Carousel" if len(imgs) > 1 else "Image"),
                "likes": cn_int(n.get("likes")),
                "comments": cn_int(n.get("comments_count")),
                "followers": fans,
                "post_date": date,
                "post_url": f"https://www.xiaohongshu.com/explore/{nid}",
                "thumbnail_url": (imgs[0].get("url") if imgs and isinstance(imgs[0], dict) else None),
                "video_url": xhs_video_url(n) if is_video else None,
                "hashtags": ", ".join(XHS_TAG.findall(raw)),
                "is_video": is_video,
                "last_synced": today,
                "views": cn_int(n.get("view_count")),
                "platform": "xiaohongshu",
                "author_name": name,
                "author_url": f"https://www.xiaohongshu.com/user/profile/{uid}" if uid else None,
            }))
    if old:
        print(f"  dropped {old} notes older than {DAYS_BACK} days")
    return by_comp, nofol, broken


# ---------------------------------------------------------------------------
# Cleanup (dashboard weight, not Supabase limits — free tier holds 500MB)
# ---------------------------------------------------------------------------


def cleanup():
    rows = sb("posts?select=post_id,status,last_synced&order=last_synced.asc.nullsfirst")
    if len(rows) <= MAX_ROWS:
        print(f"[Cleanup] {len(rows)} rows <= {MAX_ROWS}, nothing removed")
        return
    overflow = len(rows) - MAX_ROWS
    victims = [r["post_id"] for r in rows if r.get("status") not in PROTECTED][:overflow]
    if not victims:
        print(f"[Cleanup] WARNING: {overflow} over cap but all rows carry work")
        return
    for i in range(0, len(victims), 100):
        chunk = ",".join(victims[i:i+100])  # IG shortcodes are URL-safe
        sb(f"posts?post_id=in.({chunk})",
           method="DELETE", prefer="return=minimal")
    print(f"[Cleanup] removed {len(victims)} oldest unworked rows")


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def main():
    if not SUPABASE_URL or not os.environ.get("SUPABASE_SERVICE_ROLE_KEY"):
        print("ERROR: SUPABASE_URL / SUPABASE_SERVICE_ROLE_KEY required")
        sys.exit(1)

    names = fetch_competitors()
    if not names:
        print(f"No active {TRACKER} competitors in Supabase — nothing to do.")
        return

    # Each platform needs its own credential; check only the one in use.
    token = (os.environ.get("APIFY_TOKEN") or "").strip()
    if TRACKER == "YT":
        if not (os.environ.get("YOUTUBE_API_KEY") or "").strip():
            print("ERROR: YOUTUBE_API_KEY required for the YT tracker "
                  "(Google Cloud → enable YouTube Data API v3 → API key)")
            sys.exit(1)
    elif not token:
        print("ERROR: APIFY_TOKEN required")
        sys.exit(1)

    print(f"[{TRACKER}] {len(names)} competitors: {', '.join(names[:8])}"
          + (" ..." if len(names) > 8 else ""))
    print(f"  filter: ER>={MIN_ER:.1%} OR comments>={MIN_COMMENTS} OR "
          f"engagements>={OUTLIER_X}x own median | floor {MIN_ENGAGE} | "
          f"keep {TOP_N_PER_COMP}-{MAX_PER_COMP} per account")
    today = datetime.now(timezone.utc).date().isoformat()

    if TRACKER == "YT":
        by_comp, nofol, broken = sync_youtube(names, today)
    elif TRACKER == "XHS":
        by_comp, nofol, broken = sync_xhs(names, token, today)
    else:
        profiles = run_actor(token, "apify~instagram-profile-scraper",
                             {"usernames": names}, "Step 1 profiles")
        followers = {}
        for pr in profiles:
            u = (pr.get("username") or "").lower().strip()
            c = pr.get("followersCount") or pr.get("followers") or 0
            if u and c:
                followers[u] = int(c)
        print(f"  followers for {len(followers)}/{len(names)}")

        try:
            suggest_competitors(profiles)
        except Exception as exc:
            print(f"[Suggest] skipped ({exc})")

        posts = run_actor(token, "apify~instagram-post-scraper",
                          {"username": names, "resultsLimit": RESULTS_LIMIT,
                           "onlyPostsNewerThan": f"{DAYS_BACK} days"}, "Step 2 posts")
        print(f"  scraped {len(posts)} posts (last {DAYS_BACK} days, "
              f"<= {RESULTS_LIMIT}/account)")
        by_comp, nofol, broken = ig_records(posts, followers, today)

    rows = select_rows(by_comp, nofol, broken)
    if rows:
        for i in range(0, len(rows), 100):
            sb("posts?on_conflict=post_id", method="POST", data=rows[i:i+100],
               prefer="resolution=merge-duplicates,return=minimal")
        print(f"[Upsert] {len(rows)} rows written")

        # An IG 403 usually means the CDN signature expired, not that the video
        # is gone. This sync just refreshed those URLs — clear the fail marks so
        # transcription gets another shot with the fresh links.
        mark = urllib.parse.quote("(转录失败)")
        sb(f"posts?transcript=eq.{mark}&last_synced=eq.{today}",
           method="PATCH", data={"transcript": None}, prefer="return=minimal")
        print("[Upsert] reopened previously-failed transcripts with fresh URLs")
    else:
        print("[Upsert] nothing passed the filter — check the per-account table "
              "above, then loosen the Variables or add more competitors")

    try:
        cleanup()
    except Exception as exc:
        print(f"[Cleanup] skipped ({exc})")

    print("Done.")


if __name__ == "__main__":
    main()
