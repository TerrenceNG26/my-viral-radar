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

Env (required): TRACKER ("IG", "TT" = TikTok or "FB" = Facebook Page), APIFY_TOKEN, SUPABASE_URL,
                SUPABASE_SERVICE_ROLE_KEY
Env (tuning, all optional -- set as GitHub Actions *Variables*):
     MIN_ER (0.02)  MIN_COMMENTS (15)  MIN_ENGAGE (20)  OUTLIER_X (1.5)
     TOP_N_PER_COMP (3)  MAX_PER_COMP (15)  DAYS_BACK (60)
     RESULTS_LIMIT (50)  MAX_ROWS (2500)
     TT_DOWNLOAD_VIDEOS (1) -- 0 skips TikTok video files (cheaper, no transcript)
"""

import json
import os
import statistics
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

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


NON_PROFILE = ("p", "reel", "reels", "stories", "tv", "video", "videos",
               "posts", "watch", "photo", "photos", "share", "groups")


def handle_of(raw):
    """'@Nike', 'instagram.com/nike/', 'tiktok.com/@nike', 'facebook.com/nike'
    -> 'nike'. facebook.com/profile.php?id=123 -> '123'. '' if not a profile.
    Keep in sync with _handle() in generate_dashboard.py."""
    n = (raw or "").strip()
    if "/" in n or n.startswith("http"):
        u = urllib.parse.urlparse(n if "://" in n else "https://" + n)
        if u.path.rstrip("/").endswith("profile.php"):
            return (urllib.parse.parse_qs(u.query).get("id") or [""])[0]
        parts = [p for p in u.path.split("/") if p]
        if not parts or parts[0].lower() in NON_PROFILE:
            return ""
        n = parts[0]
    return n.lstrip("@").strip()


def fetch_competitors():
    rows = sb(f"competitors?select=username&tracker=eq.{TRACKER}&active=is.true")
    names = []
    for r in rows:
        n = handle_of(r.get("username"))
        if not n:
            print(f"  WARNING: skipping non-profile link: {(r.get('username') or '')[:60]}")
            continue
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


def _int(v):
    try:
        return int(v or 0)
    except (TypeError, ValueError):
        return 0


def norm_ig(p):
    if p.get("error") or not p.get("shortCode"):
        return None
    pt = post_type(p)
    tags = p.get("hashtags") or []
    return {
        "post_id": p["shortCode"],
        "competitor": (p.get("ownerUsername")
                       or (p.get("owner") or {}).get("username") or ""),
        "caption": p.get("caption") or "",
        "post_type": pt,
        "likes": _int(p.get("likesCount") or p.get("likes")),
        "comments": _int(p.get("commentsCount") or p.get("comments")),
        "post_date": parse_date(p.get("timestamp")),
        "post_url": f"https://www.instagram.com/p/{p['shortCode']}/",
        "thumbnail_url": p.get("displayUrl") or p.get("imageUrl") or None,
        "video_url": p.get("videoUrl") or None,
        "hashtags": ", ".join(tags) if isinstance(tags, list) else str(tags),
        "is_video": bool(p.get("isVideo") or pt in ("Video", "Reel")),
    }


def norm_tt(p):
    """clockworks~tiktok-scraper item. post_id gets a 'tt_' prefix so it can
    never collide with an IG shortcode or a FB id in the unique column."""
    if p.get("errorCode") or p.get("error") or not p.get("id"):
        return None
    author = p.get("authorMeta") or {}
    name = author.get("name") or p.get("authorMeta.name") or ""
    vid = str(p["id"])
    slide = bool(p.get("isSlideshow"))
    media = [m for m in (p.get("mediaUrls") or []) if isinstance(m, str)]
    tags = [t.get("name") for t in (p.get("hashtags") or [])
            if isinstance(t, dict) and t.get("name")]
    return {
        "post_id": "tt_" + vid,
        "competitor": name,
        "caption": p.get("text") or "",
        "post_type": "Carousel" if slide else "Video",
        "likes": _int(p.get("diggCount")),
        "comments": _int(p.get("commentCount")),
        "post_date": parse_date(p.get("createTimeISO") or p.get("createTime")),
        "post_url": p.get("webVideoUrl") or f"https://www.tiktok.com/@{name}/video/{vid}",
        "thumbnail_url": (p.get("videoMeta") or {}).get("coverUrl") or None,
        # only present when shouldDownloadVideos is on (Apify key-value store link)
        "video_url": (media[0] if media and not slide else None),
        "hashtags": ", ".join(tags),
        "is_video": not slide,
        "_followers": _int(author.get("fans") or p.get("authorMeta.fans")),
    }


def norm_fb(p, url_to_handle):
    """apify~facebook-posts-scraper item. The competitor is mapped back to the
    handle we asked for (via inputUrl), so it matches the competitors table."""
    if p.get("error") or not p.get("postId"):
        return None
    comp = (url_to_handle.get(_url_key(p.get("inputUrl")))
            or url_to_handle.get(_url_key(p.get("facebookUrl")))
            or p.get("pageName") or "")
    url = p.get("url") or p.get("topLevelUrl") or ""
    media = p.get("media") or []
    first = media[0] if media and isinstance(media[0], dict) else {}
    is_video = ("/reel/" in url or "/videos/" in url or "/watch" in url
                or "video" in (first.get("__typename") or "").lower()
                or bool(p.get("viewsCount")))
    return {
        "post_id": "fb_" + str(p["postId"]),
        "competitor": comp,
        "caption": p.get("text") or "",
        "post_type": "Video" if is_video else ("Carousel" if len(media) > 1 else "Image"),
        "likes": _int(p.get("likes") or p.get("topReactionsCount")),
        "comments": _int(p.get("comments")),
        "post_date": parse_date(p.get("time") or p.get("timestamp")),
        "post_url": url,
        "thumbnail_url": (first.get("thumbnail")
                          or (first.get("photo_image") or {}).get("uri") or None),
        "video_url": None,   # the posts scraper gives no downloadable video link
        "hashtags": "",
        "is_video": is_video,
    }


def _url_key(u):
    return handle_of(u).lower() if u else ""


def to_rows(posts, followers_map, today):
    """Group the scrape by account, judge each account against ITSELF, and
    guarantee every account contributes its best few posts.
    `posts` are already normalised by norm_ig / norm_tt / norm_fb (None = broken)."""
    by_comp, nofol, broken = {}, 0, 0
    for p in posts:
        if not p:
            broken += 1
            continue
        u = (p.get("competitor") or "").lower().strip()
        fol = followers_map.get(u, 0)
        if not fol:
            nofol += 1
            continue
        likes, comments = p["likes"], p["comments"]
        row = {k: v for k, v in p.items() if not k.startswith("_")}
        row.update({"tracker": TRACKER, "competitor": u, "followers": fol,
                    "caption": row["caption"][:5000], "last_synced": today})
        by_comp.setdefault(u, []).append({
            "row": row,
            "eng": likes + comments,
            "er": (likes + comments) / fol,
            "comments": comments,
            # same weighting the dashboard sorts by, so "top N" means the same thing
            "score": (likes + comments * 3) / fol * 100,
        })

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
# Per-platform scrapes: each returns (normalised posts, {handle_lower: followers})
# ---------------------------------------------------------------------------


def scrape_ig(token, names):
    profiles = run_actor(token, "apify~instagram-profile-scraper",
                         {"usernames": names}, "Step 1 profiles")
    followers = {}
    for pr in profiles:
        u = (pr.get("username") or "").lower().strip()
        c = pr.get("followersCount") or pr.get("followers") or 0
        if u and c:
            followers[u] = int(c)
    try:
        suggest_competitors(profiles)
    except Exception as exc:
        print(f"[Suggest] skipped ({exc})")
    posts = run_actor(token, "apify~instagram-post-scraper",
                      {"username": names, "resultsLimit": RESULTS_LIMIT,
                       "onlyPostsNewerThan": f"{DAYS_BACK} days"}, "Step 2 posts")
    return [norm_ig(p) for p in posts], followers


def scrape_tt(token, names):
    """One actor run gives posts AND follower counts (authorMeta.fans).
    shouldDownloadVideos is a paid Apify add-on; it is what gives Whisper a
    video file to transcribe. Set TT_DOWNLOAD_VIDEOS=0 to turn it off (then
    the AI works from the caption only)."""
    download = (os.environ.get("TT_DOWNLOAD_VIDEOS") or "1").strip() != "0"
    items = run_actor(token, "clockworks~tiktok-scraper",
                      {"profiles": names, "resultsPerPage": RESULTS_LIMIT,
                       "profileSorting": "latest", "excludePinnedPosts": True,
                       "shouldDownloadVideos": download,
                       "shouldDownloadCovers": False},
                      "TikTok posts")
    cutoff = (datetime.now(timezone.utc).date().toordinal() - DAYS_BACK)
    posts, followers = [], {}
    for it in items:
        p = norm_tt(it)
        if p is None:
            posts.append(None)
            continue
        u = p["competitor"].lower()
        if p["_followers"]:
            followers[u] = max(followers.get(u, 0), p["_followers"])
        d = p["post_date"]
        if d and datetime.fromisoformat(d).toordinal() < cutoff:
            continue  # older than the window (filtered here: the actor's date filter costs extra)
        posts.append(p)
    return posts, followers


def scrape_fb(token, names):
    """Public Facebook *Pages* only (not personal profiles)."""
    urls = [f"https://www.facebook.com/profile.php?id={n}" if n.isdigit()
            else f"https://www.facebook.com/{n}/" for n in names]
    url_to_handle = {_url_key(u): n for u, n in zip(urls, names)}
    pages = run_actor(token, "apify~facebook-pages-scraper",
                      {"startUrls": [{"url": u} for u in urls]}, "FB pages")
    followers = {}
    for pg in pages:
        h = (url_to_handle.get(_url_key(pg.get("facebookUrl")))
             or url_to_handle.get(_url_key(pg.get("pageUrl")))
             or url_to_handle.get((pg.get("pageName") or "").lower())
             or pg.get("pageName") or "")
        c = _int(pg.get("followers") or pg.get("likes"))
        if h and c:
            followers[h.lower()] = c
    items = run_actor(token, "apify~facebook-posts-scraper",
                      {"startUrls": [{"url": u} for u in urls],
                       "resultsLimit": RESULTS_LIMIT,
                       "onlyPostsNewerThan": f"{DAYS_BACK} days"}, "FB posts")
    return [norm_fb(p, url_to_handle) for p in items], followers


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def main():
    token = (os.environ.get("APIFY_TOKEN") or "").strip()
    if not token or not SUPABASE_URL or not os.environ.get("SUPABASE_SERVICE_ROLE_KEY"):
        print("ERROR: APIFY_TOKEN / SUPABASE_URL / SUPABASE_SERVICE_ROLE_KEY required")
        sys.exit(1)

    names = fetch_competitors()
    if not names:
        print(f"No active {TRACKER} competitors in Supabase — nothing to do.")
        return
    print(f"[{TRACKER}] {len(names)} competitors: {', '.join(names[:8])}"
          + (" ..." if len(names) > 8 else ""))
    print(f"  filter: ER>={MIN_ER:.1%} OR comments>={MIN_COMMENTS} OR "
          f"engagements>={OUTLIER_X}x own median | floor {MIN_ENGAGE} | "
          f"keep {TOP_N_PER_COMP}-{MAX_PER_COMP} per account")

    scrape = {"IG": scrape_ig, "TT": scrape_tt, "FB": scrape_fb}.get(TRACKER)
    if not scrape:
        print(f"ERROR: unknown TRACKER '{TRACKER}' (use IG, TT or FB)")
        sys.exit(1)
    posts, followers = scrape(token, names)
    print(f"  scraped {len(posts)} posts (last {DAYS_BACK} days, "
          f"<= {RESULTS_LIMIT}/account) · followers for {len(followers)}/{len(names)}")

    today = datetime.now(timezone.utc).date().isoformat()
    rows = to_rows(posts, followers, today)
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
