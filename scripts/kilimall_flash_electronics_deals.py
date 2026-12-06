#!/usr/bin/env python3
"""Kilimall flash-sale scanner focused on finding verified real deals.

Public endpoints used (user explicitly allowed Kilimall public API):
  - https://mall-api.kilimall.com/fs-sessions/today
  - https://mall-api.kilimall.com/fs-session/{session_id}/skus?skip=&limit=

Normal-price verification uses public kilimall.co.ke search/listing pages only
(no /api/* on kilimall.co.ke). Stdlib only.
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import re
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Lock

API = "https://mall-api.kilimall.com/fs-session/{sid}/skus?skip={skip}&limit={limit}"
SESSIONS_API = "https://mall-api.kilimall.com/fs-sessions/today"
SEARCH_URL = "https://www.kilimall.co.ke/search?q={q}"
UA = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124 Safari/537.36",
    "Accept": "application/json,text/html,*/*",
}
EAT = timezone(timedelta(hours=3))

ELECTRONICS_KW = re.compile(
    r"\b(tv|television|smart\s*tv|speaker|woofer|subwoofer|soundbar|home\s*theater|"
    r"earphone|earbud|earpods|headphone|headset|bluetooth|phone|smartphone|iphone|"
    r"tablet|ipad|laptop|computer|pc\b|monitor|keyboard|mouse|charger|charging|"
    r"power\s*bank|powerbank|usb|type-c|type\s*c|cable|adapter|router|wifi|camera|cctv|"
    r"smart\s*watch|watch|led|bulb|iron\s*box|iron\b|fridge|refrigerator|microwave|"
    r"kettle|blender|mixer|fan|heater|inverter|battery|solar|radio|amplifier|decoder|"
    r"remote|microphone|\bmic\b|projector|printer|ssd|hard\s*drive|flash\s*drive|"
    r"memory\s*card|sd\s*card|extension|socket|electric|appliance|earpiece|tws|earpad|"
    r"power\s*strip|vacuum|air\s*fryer|cooktop|stove|shaver|trimmer|clipper|thermometer)\b",
    re.I,
)
NON_ELECTRONICS_HINTS = re.compile(
    r"\b(dress|skirt|bra|panty|lingerie|lipstick|mascara|necklace|earring|ring|bracelet|"
    r"perfume|wig|hair\s*extension|shoe|sneaker|sandal|bag|wallet|toy|doll|pillow|blanket|"
    r"curtain|mattress|sofa|towel|bedsheet|cookware|pot\b|pan\b)\b",
    re.I,
)
BRAND_MODEL_RE = re.compile(r"\b([A-Z][A-Za-z0-9]{2,}|[A-Z0-9]{3,}(?:-[A-Z0-9]+)?)\b")
STOPWORDS = {"with","for","and","the","new","hot","sale","black","white","blue","red","green","men","women","kids","portable","original"}


@dataclass
class RateLimiter:
    min_interval: float
    _lock: Lock
    _next: float

    def __init__(self, min_interval: float):
        self.min_interval = max(0.0, min_interval)
        self._lock = Lock()
        self._next = 0.0

    def wait(self):
        if self.min_interval <= 0:
            return
        with self._lock:
            now = time.monotonic()
            if now < self._next:
                time.sleep(self._next - now)
                now = time.monotonic()
            self._next = now + self.min_interval


def fetch_text(url: str, retries: int = 5, timeout: int = 30, limiter: RateLimiter | None = None) -> str:
    last = None
    for i in range(retries):
        try:
            if limiter:
                limiter.wait()
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            last = e
            if e.code in (429, 503, 502, 500):
                time.sleep(min(20, 2.5 * (i + 1)))
            elif e.code in (404, 410):
                raise
            else:
                time.sleep(1.2 * (i + 1))
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(1.2 * (i + 1))
    raise RuntimeError(f"fetch failed {url}: {last}")


def fetch_json(url: str, **kw):
    return json.loads(fetch_text(url, **kw))


def get_sessions(limiter: RateLimiter | None = None):
    data = fetch_json(SESSIONS_API, limiter=limiter)
    return (data.get("data") or {}).get("sessions") or []


def session_time_fields(s: dict) -> dict:
    return {
        "session_start_utc": s.get("startTime"),
        "session_end_utc": s.get("endTime"),
        "session_start_eat": fmt_ts(s.get("startTime")),
        "session_end_eat": fmt_ts(s.get("endTime")),
        "session_label_eat": f"{fmt_ts(s.get('startTime'))}-{fmt_ts(s.get('endTime'))}",
    }


def fetch_skus(session_id: int, max_items: int = 1000, limit: int = 100, limiter: RateLimiter | None = None):
    out = []
    skip = 0
    while skip < max_items:
        url = API.format(sid=session_id, skip=skip, limit=limit)
        data = fetch_json(url, limiter=limiter)
        skus = (data.get("data") or {}).get("skus") or []
        if not skus:
            break
        out.extend(skus)
        if len(skus) < limit:
            break
        skip += limit
    return out


def fmt_ts(ts: str | None) -> str:
    if not ts:
        return "?"
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
        return dt.astimezone(EAT).strftime("%H:%M EAT")
    except Exception:
        return ts


def effective_price(item: dict) -> float:
    prices = []
    for k in ("activityPrice", "salePrice"):
        v = item.get(k)
        try:
            fv = float(v)
        except Exception:
            continue
        if fv > 0:
            prices.append(fv)
    return min(prices) if prices else 0.0


def classify(sp: float, lp: float, title: str):
    electronics = bool(ELECTRONICS_KW.search(title or ""))
    if electronics and NON_ELECTRONICS_HINTS.search(title or "") and not re.search(r"\b(watch|smart|usb|led|bluetooth|charger|earphone|headphone|speaker|camera|tv)\b", title or "", re.I):
        electronics = False
    disc = ((lp - sp) / lp * 100) if lp > sp else None
    reasons = []
    if sp <= 0:
        reasons.append("CRAZY-ZERO")
    if disc is not None and disc >= 90:
        reasons.append(f"CRAZY-{disc:.0f}%off")
    if lp >= 5000 and sp <= 500:
        reasons.append("CRAZY-low-vs-list")
    if sp <= 199:
        reasons.append("very-cheap")
    if int(sp) % 100 in (99, 0) or int(sp) % 1000 == 999:
        reasons.append("marketing-price")
    if disc is not None and disc >= 50:
        reasons.append(f"{disc:.0f}%off")
    elif disc is not None and disc >= 35 and sp <= 2000:
        reasons.append(f"{disc:.0f}%off")
    if sp <= 999:
        reasons.append("<=KES999")
    crazy = any(r.startswith("CRAZY") for r in reasons)
    seen = set()
    reasons = [r for r in reasons if not (r in seen or seen.add(r))]
    return electronics, crazy, disc, reasons


def extract_tokens(title: str) -> set[str]:
    toks = {t for t in normalize_title(title).split() if len(t) > 2 and t not in STOPWORDS}
    for m in BRAND_MODEL_RE.findall(title or ""):
        t = normalize_title(m)
        if len(t) > 2:
            toks.add(t)
    return toks


def token_overlap(a: str, b: str) -> float:
    ta, tb = extract_tokens(a), extract_tokens(b)
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / max(1, min(len(ta), len(tb)))


def normalize_title(s: str) -> str:
    s = re.sub(r"[^a-z0-9]+", " ", (s or "").lower()).strip()
    return re.sub(r"\s+", " ", s)


def title_similarity(a: str, b: str) -> float:
    ta = {t for t in normalize_title(a).split() if len(t) > 2}
    tb = {t for t in normalize_title(b).split() if len(t) > 2}
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / max(len(ta), len(tb))


def extract_listing_links(search_html: str) -> list[str]:
    links = re.findall(r"/listing/\d+[^\"'\s<>]*", search_html)
    seen = set()
    out = []
    for l in links:
        l = l.split("?")[0]
        if l not in seen:
            seen.add(l)
            out.append(l)
    return out


def parse_normal_listing(html: str) -> dict:
    ld_products = []
    for m in re.finditer(r'<script[^>]*type="application/ld\+json"[^>]*>(.*?)</script>', html, re.S):
        try:
            obj = json.loads(m.group(1))
        except Exception:
            continue
        ent = obj.get("mainEntity", obj) if isinstance(obj, dict) else None
        if isinstance(ent, dict) and ent.get("@type") == "Product":
            offers = ent.get("offers") or {}
            if isinstance(offers, list):
                offers = offers[0] if offers else {}
            price = offers.get("price")
            try:
                price = float(price) if price is not None else None
            except Exception:
                price = None
            ld_products.append({
                "name": ent.get("name"),
                "sku": str(ent.get("sku") or ""),
                "price": price,
                "availability": offers.get("availability"),
            })
    sale_candidates = [float(x) for x in re.findall(r'"salePrice"\s*:\s*([0-9.]+)', html)]
    list_candidates = [float(x) for x in re.findall(r'"listPrice"\s*:\s*([0-9.]+)', html)]
    sale_candidates = [x for x in sale_candidates if 1 <= x <= 500000]
    list_candidates = [x for x in list_candidates if 1 <= x <= 500000]
    return {"ld_products": ld_products, "sale_candidates": sale_candidates, "list_candidates": list_candidates}


def pick_normal_price(parsed: dict) -> tuple[float | None, str]:
    for p in parsed.get("ld_products") or []:
        price = p.get("price")
        if isinstance(price, (int, float)) and 0 <= price <= 500000:
            return float(price), "jsonld"
    cands = [x for x in parsed.get("sale_candidates") or [] if 10 <= x <= 500000]
    if cands:
        return float(Counter(cands).most_common(1)[0][0]), "nuxt-sale-mode"
    return None, "none"


def archive_normal_price(db_path: Path, sku_id: str | None, title: str) -> dict | None:
    if not db_path or not db_path.exists():
        return None
    try:
        con = sqlite3.connect(str(db_path))
        cur = con.cursor()
        candidates = []
        if sku_id:
            cur.execute("select listing_id,title,latest_price,list_price,last_seen,url from listings where listing_id=? limit 5", (sku_id,))
            candidates.extend(cur.fetchall())
        q_words = [w for w in normalize_title(title).split() if len(w) > 2][:4]
        if q_words:
            like = f"%{q_words[0]}%"
            cur.execute("select listing_id,title,latest_price,list_price,last_seen,url from listings where lower(title) like ? limit 20", (like.lower(),))
            candidates.extend(cur.fetchall())
        con.close()
        best = None; best_score = 0.0
        for listing_id, ltitle, latest, lprice, last_seen, url in candidates:
            price = latest if latest is not None else lprice
            if price is None:
                continue
            sim = title_similarity(title, ltitle or "")
            overlap = token_overlap(title, ltitle or "")
            score = (sim * 0.7) + (overlap * 0.3)
            if str(listing_id) == str(sku_id):
                score += 0.25
            if score > best_score:
                best_score = score
                best = {"archive_listing_id": listing_id, "archive_title": ltitle, "archive_price": float(price), "archive_last_seen": last_seen, "archive_url": url, "archive_match_score": round(score, 3)}
        if best and best.get("archive_match_score", 0) >= 0.45:
            return best
        return None
    except Exception:
        return None


def confidence_band(conf: float) -> str:
    if conf >= 0.8:
        return "high"
    if conf >= 0.6:
        return "medium"
    return "low"


def verify_normal_price(item: dict, cache: dict, lock: Lock, limiter: RateLimiter, sleep_s: float = 0.2, archive_db: Path | None = None) -> dict:
    title = item.get("title") or ""
    sku = str(item.get("skuId") or "")
    queries = []
    if sku:
        queries.append(sku)
    words = [w for w in normalize_title(title).split() if len(w) > 2][:12]
    if words:
        queries.append(" ".join(words[:8]))
        queries.append(" ".join(words[:5]))
    # model/brand heavy query
    toks = [t for t in extract_tokens(title) if not t.isdigit()][:6]
    if toks:
        queries.append(" ".join(toks[:4]))

    tried = set()
    for q in queries:
        qn = normalize_title(q)
        if not qn or qn in tried:
            continue
        tried.add(qn)
        search_url = SEARCH_URL.format(q=urllib.parse.quote(q))
        with lock:
            search_html = cache.get(search_url)
        if search_html is None:
            try:
                search_html = fetch_text(search_url, limiter=limiter)
            except Exception:
                continue
            with lock:
                cache[search_url] = search_html
        for link in extract_listing_links(search_html)[:6]:
            full = "https://www.kilimall.co.ke" + link
            with lock:
                page = cache.get(full)
            if page is None:
                try:
                    page = fetch_text(full, limiter=limiter)
                except Exception:
                    continue
                with lock:
                    cache[full] = page
            parsed = parse_normal_listing(page)
            ld_name = next((p.get("name") for p in parsed.get("ld_products") or [] if p.get("name")), None)
            ld_sku = next((str(p.get("sku") or "") for p in parsed.get("ld_products") or []), "")
            sim = title_similarity(title, ld_name or link)
            overlap = token_overlap(title, ld_name or link)
            sku_match = bool(sku and ld_sku and sku == ld_sku)
            if not sku_match and sim < 0.35 and overlap < 0.30 and q != sku:
                continue
            normal_price, source = pick_normal_price(parsed)
            if normal_price is None:
                continue

            reasons = []
            verdicts = []
            # normal price sanity
            sane = 10 <= normal_price <= 300000
            if not sane:
                verdicts.append("normal-price-suspect")
                reasons.append("normal price outside sane range")
            if normal_price > 0 and item["sale"] / normal_price < 0.05 and normal_price >= 1000:
                verdicts.append("normal-price-suspect")
                reasons.append("flash <5% of normal; possible mismatch")

            confidence = 0.25 + (sim * 0.45) + (overlap * 0.2)
            if sku_match:
                confidence += 0.25
            if source == "jsonld":
                confidence += 0.05
            if normal_price > 0 and item["sale"] / normal_price < 0.05 and normal_price >= 1000:
                confidence -= 0.25
            if not (10 <= normal_price <= 300000):
                confidence -= 0.25
            confidence = max(0.0, min(0.99, confidence))

            if sane and item["sale"] >= normal_price:
                verdicts.append("flash>=normal")
            if item["list"] and normal_price > 0 and item["list"] >= normal_price * 2 and item["list"] - normal_price >= 200:
                verdicts.append("inflated-was")
            if sane and item["sale"] + 1 < normal_price:
                verdicts.append("cheaper-than-normal")
                save = normal_price - item["sale"]
                min_pct = item.get("_min_save_pct", 15.0)
                min_kes = item.get("_min_save_kes", 100.0)
                min_conf = item.get("_min_conf", 0.72)
                if (save / normal_price) * 100 >= min_pct and save >= min_kes:
                    verdicts.append("real-deal-candidate")
            if not verdicts:
                verdicts.append("similar-to-normal")

            archive = archive_normal_price(archive_db, sku if sku else None, title) if archive_db else None
            if archive and archive.get("archive_price"):
                ap = archive["archive_price"]
                item["archive_price"] = ap
                item["archive_last_seen"] = archive.get("archive_last_seen")
                item["archive_url"] = archive.get("archive_url")
                item["archive_match_score"] = archive.get("archive_match_score")
                if sane and item["sale"] + 1 < ap:
                    verdicts.append("cheaper-than-archive")
                # if archive disagrees strongly, reduce confidence
                if ap > 0 and normal_price > 0 and abs(ap - normal_price) / max(ap, normal_price) > 0.6:
                    confidence -= 0.1
                    verdicts.append("archive-normal-mismatch")
                    reasons.append("archive and live normal prices diverge")

            needs_review = []
            min_conf = item.get("_min_conf", 0.72)
            if sim < 0.45:
                needs_review.append("low-title-sim")
            if overlap < 0.35:
                needs_review.append("low-token-overlap")
            if "normal-price-suspect" in verdicts:
                needs_review.append("suspect-normal-price")
            if "archive-normal-mismatch" in verdicts:
                needs_review.append("archive-mismatch")
            if confidence < min_conf:
                needs_review.append("low-confidence")
            # sku mismatch is common between flash SKU and listing sku; only hard-block weak matches
            if not sku_match and (sim < 0.75 or overlap < 0.70 or confidence < 0.82):
                needs_review.append("no-sku-match")

            if "real-deal-candidate" in verdicts and (needs_review or confidence < min_conf):
                verdicts = [v for v in verdicts if v != "real-deal"]
                if "needs-review" not in verdicts:
                    verdicts.append("needs-review")
            elif "real-deal-candidate" in verdicts and "real-deal" not in verdicts:
                verdicts.append("real-deal")

            time.sleep(sleep_s)
            return {
                "normal_url": full,
                "normal_price": normal_price,
                "normal_price_source": source,
                "normal_name": ld_name,
                "normal_sku": ld_sku,
                "title_similarity": round(sim, 3),
                "token_overlap": round(overlap, 3),
                "sku_match": sku_match,
                "confidence": round(max(0.0, min(0.99, confidence)), 3),
                "confidence_band": confidence_band(confidence),
                "verification": verdicts,
                "review_reasons": reasons + needs_review,
            }
        time.sleep(sleep_s)
    return {"normal_url": None, "normal_price": None, "normal_price_source": None, "normal_name": None, "title_similarity": None, "token_overlap": None, "sku_match": False, "confidence": 0.0, "confidence_band": "low", "verification": ["normal-not-found"], "review_reasons": ["normal listing not found"]}


def dedupe_rows(rows: list[dict]) -> list[dict]:
    seen = {}
    for r in rows:
        key = str(r.get("skuId") or "") or str(r.get("normal_sku") or "") or normalize_title(r.get("title", ""))[:80]
        prev = seen.get(key)
        if not prev:
            rr = dict(r)
            rr.setdefault("sessions", [rr.get("session")])
            seen[key] = rr
            continue
        def score(x):
            ver = x.get("verification") or []
            real = 1 if "real-deal" in ver else 0
            review = -1 if "needs-review" in ver else 0
            conf = x.get("confidence") or 0
            normal = x.get("normal_price") or 0
            save = (normal - x["sale"]) if normal else 0
            return (real, review, conf, save, -x["sale"])
        prev.setdefault("sessions", [prev.get("session")])
        r.setdefault("sessions", [r.get("session")])
        prev["sessions"] = sorted(set(prev["sessions"] + r["sessions"]))
        if score(r) > score(prev):
            r["sessions"] = prev["sessions"]
            seen[key] = r
    return list(seen.values())


def write_exports(rows: list[dict], out_base: Path):
    out_base.parent.mkdir(parents=True, exist_ok=True)
    json_path = out_base.with_suffix(".json")
    csv_path = out_base.with_suffix(".csv")
    md_path = out_base.with_suffix(".md")
    json_path.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
    fields = ["session","sessions","slot","status","session_start_utc","session_end_utc","session_start_eat","session_end_eat","next_session_eat","next_session_start_utc","next_session_end_utc","sale","list","discount_pct","normal_price","save_kes","save_pct","confidence","confidence_band","verification","review_reasons","electronics","crazy","skuId","normal_sku","sku_match","title_similarity","token_overlap","title","normal_name","normal_url","archive_price","archive_last_seen","archive_url"]
    with csv_path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=fields)
        w.writeheader()
        for r in rows:
            normal = r.get("normal_price")
            save = (normal - r["sale"]) if isinstance(normal, (int, float)) else None
            pct = (save / normal * 100) if isinstance(save, (int, float)) and normal else None
            w.writerow({
                "session": r.get("session"), "sessions": "|".join(map(str, r.get("sessions") or [r.get("session")])),
                "slot": r.get("slot"), "status": r.get("status"),
                "session_start_utc": r.get("session_start_utc"), "session_end_utc": r.get("session_end_utc"),
                "session_start_eat": r.get("session_start_eat"), "session_end_eat": r.get("session_end_eat"),
                "next_session_eat": r.get("next_session_eat"), "next_session_start_utc": r.get("next_session_start_utc"), "next_session_end_utc": r.get("next_session_end_utc"),
                "sale": r.get("sale"), "list": r.get("list"),
                "discount_pct": r.get("discount_pct"), "normal_price": normal,
                "save_kes": round(save, 2) if isinstance(save, (int, float)) else None,
                "save_pct": round(pct, 2) if isinstance(pct, (int, float)) else None,
                "confidence": r.get("confidence"), "confidence_band": r.get("confidence_band"),
                "verification": "|".join(r.get("verification") or []),
                "review_reasons": "|".join(r.get("review_reasons") or []),
                "electronics": r.get("electronics"), "crazy": r.get("crazy"), "skuId": r.get("skuId"),
                "normal_sku": r.get("normal_sku"), "sku_match": r.get("sku_match"),
                "title_similarity": r.get("title_similarity"), "token_overlap": r.get("token_overlap"),
                "title": r.get("title"), "normal_name": r.get("normal_name"), "normal_url": r.get("normal_url"),
                "archive_price": r.get("archive_price"), "archive_last_seen": r.get("archive_last_seen"), "archive_url": r.get("archive_url"),
            })
    with md_path.open("w", encoding="utf-8") as f:
        f.write("# Kilimall flash deals report\n\n")
        for r in rows:
            normal = r.get("normal_price")
            save = (normal - r["sale"]) if isinstance(normal, (int, float)) else None
            pct = (save / normal * 100) if isinstance(save, (int, float)) and normal else None
            f.write(f"- KES {int(r['sale'])}")
            if isinstance(normal, (int, float)):
                f.write(f" (normal KES {int(normal)}, save KES {int(save)}, {pct:.0f}%, conf {r.get('confidence')} {r.get('confidence_band')})")
            f.write(f" — {r.get('title','')}\n")
            if r.get("next_session_eat"):
                f.write(f"  - flash: {r.get('next_session_eat')} ({r.get('status')}) sessions={r.get('sessions')}\n")
            if r.get("normal_url"):
                f.write(f"  - normal: {r['normal_url']}\n")
            f.write(f"  - verification: {', '.join(r.get('verification') or [])}\n")
            if r.get("review_reasons"):
                f.write(f"  - review: {', '.join(r.get('review_reasons') or [])}\n")
    return {"json": str(json_path), "csv": str(csv_path), "md": str(md_path)}


def record_history(path: Path, rows: list[dict]) -> None:
    """Append this run's matches to a rolling SQLite history (one row per SKU per session per day)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    day = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    con = sqlite3.connect(path)
    try:
        con.execute("""create table if not exists flash_history (
            scan_date text not null, session integer not null, sku_id text not null,
            title text, sale real, list real, normal_price real, confidence real,
            verification text, electronics integer, normal_url text,
            primary key (scan_date, session, sku_id))""")
        con.executemany(
            "insert or replace into flash_history values (?,?,?,?,?,?,?,?,?,?,?)",
            [(day, int(r["session"]), str(r.get("skuId") or r.get("listingId") or r["title"]), r["title"],
              r["sale"], r["list"], r.get("normal_price"), r.get("confidence"),
              ",".join(r.get("verification") or []), int(bool(r.get("electronics"))), r.get("normal_url"))
             for r in rows])
        con.commit()
    finally:
        con.close()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--sessions", default="", help="Comma-separated session IDs; default=today active+upcoming")
    ap.add_argument("--max-items", type=int, default=1000)
    ap.add_argument("--all-deals", action="store_true")
    ap.add_argument("--electronics-only", action="store_true", help="Only electronics matches")
    ap.add_argument("--no-verify", action="store_true")
    ap.add_argument("--verify-limit", type=int, default=60)
    ap.add_argument("--min-save-pct", type=float, default=15.0)
    ap.add_argument("--min-save-kes", type=float, default=100.0)
    ap.add_argument("--min-confidence", type=float, default=0.72, help="Min confidence to mark real-deal")
    ap.add_argument("--real-only", action="store_true")
    ap.add_argument("--include-needs-review", action="store_true", help="Include needs-review items in real-only mode")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--export", default="", help="Export base path (writes .json/.csv/.md)")
    ap.add_argument("--archive-db", default="~/kilimall-marketplace-archive/data/kilimall.db")
    ap.add_argument("--history-db", default="", help="SQLite file that keeps every scanned match across runs")
    ap.add_argument("--concurrency", type=int, default=4)
    ap.add_argument("--rate", type=float, default=0.25, help="Min seconds between HTTP requests globally")
    args = ap.parse_args()

    limiter = RateLimiter(args.rate)
    sessions = get_sessions(limiter=limiter)
    if args.sessions:
        wanted = {int(x.strip()) for x in args.sessions.split(",") if x.strip()}
        sessions = [s for s in sessions if int(s.get("id")) in wanted]
    else:
        sessions = [s for s in sessions if s.get("status") in (1, 3)]

    cache = {}
    lock = Lock()
    archive_db = Path(os.path.expanduser(args.archive_db)) if args.archive_db else None
    result = []
    all_rows = []

    session_index = {int(s["id"]): s for s in sessions}
    for s in sessions:
        sid = int(s["id"])
        status = {1: "active", 3: "upcoming", 4: "ended"}.get(s.get("status"), str(s.get("status")))
        st = session_time_fields(s)
        label = st["session_label_eat"]
        skus = fetch_skus(sid, max_items=args.max_items, limiter=limiter)
        rows = []
        for item in skus:
            try:
                sp = effective_price(item)
                lp = float(item.get("listPrice", 0) or 0)
            except Exception:
                continue
            title = (item.get("title") or item.get("name") or "").replace("\n", " ").strip()
            electronics, crazy, disc, reasons = classify(sp, lp, title)
            if not reasons:
                continue
            if not args.all_deals and not electronics and not crazy:
                continue
            rows.append({
                "session": sid, "status": status, "slot": label,
                **st,
                "sale": sp, "list": lp, "discount_pct": round(disc, 1) if disc else None,
                "salePrice": item.get("salePrice"), "activityPrice": item.get("activityPrice"),
                "electronics": electronics, "crazy": crazy, "reasons": reasons,
                "title": title, "skuId": item.get("skuId"), "listingId": item.get("listingId"),
                "_min_save_pct": args.min_save_pct, "_min_save_kes": args.min_save_kes, "_min_conf": args.min_confidence,
            })

        rows.sort(key=lambda r: (0 if r["crazy"] else 1, 0 if r["electronics"] else 1, r["sale"], -(r["discount_pct"] or 0)))
        if not args.no_verify and rows:
            to_verify = rows[: max(0, args.verify_limit)]
            with ThreadPoolExecutor(max_workers=max(1, args.concurrency)) as ex:
                futs = {ex.submit(verify_normal_price, r, cache, lock, limiter, 0.0, archive_db): r for r in to_verify}
                for fut in as_completed(futs):
                    r = futs[fut]
                    try:
                        v = fut.result()
                    except Exception as e:
                        v = {"normal_url": None, "normal_price": None, "normal_price_source": None, "normal_name": None, "title_similarity": None, "confidence": 0.0, "verification": [f"verify-error:{e}"]}
                    r.update(v)

        for r in rows:
            r.pop("_min_save_pct", None)
            r.pop("_min_save_kes", None)
            r.pop("_min_conf", None)

        def sort_key(r):
            ver = r.get("verification") or []
            real = 0 if "real-deal" in ver else 1
            review = 1 if "needs-review" in ver else 0
            bad = 1 if ("flash>=normal" in ver or "normal-not-found" in ver or "normal-price-suspect" in ver) else 0
            normal = r.get("normal_price")
            save = (normal - r["sale"]) if isinstance(normal, (int, float)) else -999999
            conf = r.get("confidence") or 0
            return (real, review, bad, -save, -conf, 0 if r["electronics"] else 1, r["sale"])

        rows.sort(key=sort_key)
        if args.electronics_only:
            rows = [r for r in rows if r.get("electronics")]
        if args.real_only:
            rows = [r for r in rows if "real-deal" in (r.get("verification") or []) or (args.include_needs_review and "needs-review" in (r.get("verification") or []))]
        block = {"session": sid, "status": status, "slot": label, **st, "scanned": len(skus), "matches": rows}
        result.append(block)
        all_rows.extend(rows)

    deduped = dedupe_rows([dict(r) for r in all_rows if "real-deal" in (r.get("verification") or []) and "needs-review" not in (r.get("verification") or [])])
    review_rows = dedupe_rows([dict(r) for r in all_rows if "needs-review" in (r.get("verification") or []) or ("real-deal-candidate" in (r.get("verification") or []) and "real-deal" not in (r.get("verification") or []))])

    def attach_session_times(row):
        ss = []
        for sid2 in row.get("sessions") or [row.get("session")]:
            s2 = session_index.get(int(sid2))
            if not s2: continue
            tf = session_time_fields(s2)
            ss.append({"session": int(sid2), "status": {1:"active",3:"upcoming",4:"ended"}.get(s2.get("status"), str(s2.get("status"))), **tf})
        row["session_times"] = ss
        if ss:
            row["next_session_eat"] = ss[0]["session_label_eat"]
            row["next_session_start_utc"] = ss[0]["session_start_utc"]
            row["next_session_end_utc"] = ss[0]["session_end_utc"]
        return row

    deduped = [attach_session_times(r) for r in deduped]
    review_rows = [attach_session_times(r) for r in review_rows]
    deduped.sort(key=lambda r: -(((r.get("normal_price") or 0) - r["sale"]) if isinstance(r.get("normal_price"), (int, float)) else -1))
    review_rows.sort(key=lambda r: (- (r.get("confidence") or 0), -(((r.get("normal_price") or 0) - r["sale"]) if isinstance(r.get("normal_price"), (int, float)) else -1)))

    if args.history_db:
        record_history(Path(os.path.expanduser(args.history_db)), all_rows)

    export_paths = None
    if args.export:
        base = Path(os.path.expanduser(args.export))
        export_paths = write_exports(deduped or all_rows, base)
        review_base = base.with_name(base.name + "_needs_review")
        export_paths.update({f"review_{k}": v for k, v in write_exports(review_rows, review_base).items()})

    if args.json:
        payload = {"sessions": result, "real_deals_deduped": deduped, "needs_review_deduped": review_rows, "exports": export_paths}
        json.dump(payload, sys.stdout, ensure_ascii=False, indent=2)
        print()
        return

    for block in result:
        rows = block["matches"]
        verified = [r for r in rows if r.get("verification")]
        real = [r for r in verified if "real-deal" in (r.get("verification") or [])]
        bad = [r for r in verified if "flash>=normal" in (r.get("verification") or [])]
        nf = [r for r in verified if "normal-not-found" in (r.get("verification") or [])]
        print(f"\n## Session {block['session']} [{block['status']}] {block['slot']} — scanned {block['scanned']}, matches {len(block['matches'])}, verified {len(verified)}, real-deals {len(real)}, flash>=normal {len(bad)}, not-found {len(nf)}")
        if real:
            print("### Verified real deals")
            for r in real[:40]:
                normal = r.get("normal_price")
                save = (normal - r["sale"]) if isinstance(normal, (int, float)) else 0
                pct = (save / normal * 100) if normal else 0
                normal_s = f" normal KES {int(normal)} save KES {int(save)} ({pct:.0f}%) conf={r.get('confidence')}" if isinstance(normal, (int, float)) else ""
                print(f"- KES {int(r['sale'])}{normal_s} [{','.join(r.get('verification') or [])}] — {r['title'][:110]}")
                if r.get("normal_url"):
                    print(f"  {r['normal_url']}")
        elif args.real_only:
            print("- No verified real deals in scanned/verified range.")

    if deduped:
        print(f"\n## Deduped verified real deals across sessions: {len(deduped)}")
        for r in deduped[:40]:
            normal = r.get("normal_price")
            save = (normal - r["sale"]) if isinstance(normal, (int, float)) else 0
            pct = (save / normal * 100) if normal else 0
            print(f"- KES {int(r['sale'])} normal KES {int(normal)} save KES {int(save)} ({pct:.0f}%) conf={r.get('confidence')} band={r.get('confidence_band')} — {r['title'][:100]}")
            print(f"  sessions={r.get('sessions')} sku_match={r.get('sku_match')} {r.get('normal_url')}")
    if review_rows:
        print(f"\n## Needs review / candidates: {len(review_rows)} (see export review_* files)")
    if export_paths:
        print("\n## Exports")
        for k, v in export_paths.items():
            print(f"- {k}: {v}")


if __name__ == "__main__":
    main()
