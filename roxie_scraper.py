import base64
import html
import json
import os
import random
import re
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from urllib.parse import urljoin, urlparse
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup

# ==================== CONFIGURATION ====================
UA             = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/158.0.0.0 Safari/537.36"
ROXIE_BASE     = "https://roxiestreams.info"
ROXIE_TZ       = "America/Los_Angeles"  # Verified: 5:00 PM HTML = 6:00 AM PKT (+13h)
DISPLAY_TZ     = os.getenv("DISPLAY_TZ", "Asia/Karachi")
TIME_FORMAT    = "%Y-%m-%d %I:%M %p"
OUTPUT_M3U     = os.getenv("OUTPUT_M3U", "playlist.m3u")
OUTPUT_JSON    = os.getenv("OUTPUT_JSON", "events.json")
LIVE_GRACE_MIN = 15
LIVE_MAX_HOURS = 18
MAX_WORKERS    = 10

CATEGORIES = {
    "soccer": "Soccer",
    "mlb": "MLB",
    "nba": "NBA",
    "nfl": "NFL",
    "nhl": "NHL",
    "fighting": "Fighting",
    "motorsports": "Motorsports",
}

CATEGORY_LOGOS = {
    "soccer": "https://a.espncdn.com/i/leaguelogos/soccer/500/2.png",
    "mlb": "https://a.espncdn.com/i/teamlogos/leagues/500/mlb.png",
    "nba": "https://a.espncdn.com/i/teamlogos/leagues/500/nba.png",
    "nfl": "https://a.espncdn.com/i/teamlogos/leagues/500/nfl.png",
    "nhl": "https://a.espncdn.com/i/teamlogos/leagues/500/nhl.png",
    "fighting": "https://a.espncdn.com/i/teamlogos/leagues/500/ufc.png",
    "motorsports": "https://a.espncdn.com/i/teamlogos/leagues/500/f1.png",
    "default": f"{ROXIE_BASE}/imgs/iconn.png",
}

STREAM_HEADERS = {
    "User-Agent": UA,
    "Referer": f"{ROXIE_BASE}/",
    "Origin": ROXIE_BASE,
}


# ==================== HELPERS ====================

def m3u_attr(val) -> str:
    text = html.unescape(str(val or "")).strip()
    text = text.replace('"', "'").replace("\r", " ").replace("\n", " ")
    return re.sub(r"\s+", " ", text)


def atomic_write(filepath: str, content: str):
    tmp_file = f"{filepath}.tmp.{os.getpid()}"
    with open(tmp_file, "w", encoding="utf-8", newline="\n") as f:
        f.write(content)
    os.replace(tmp_file, filepath)


def parse_roxie_time(when_str: str):
    cleaned = re.sub(r"\s+", " ", str(when_str or "")).strip()
    if not cleaned:
        return None
    for fmt in (
        "%B %d, %Y %I:%M %p",
        "%b %d, %Y %I:%M %p",
        "%B %d, %Y %H:%M",
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H:%M",
    ):
        try:
            dt = datetime.strptime(cleaned, fmt).replace(tzinfo=ZoneInfo(ROXIE_TZ))
            return int(dt.timestamp())
        except ValueError:
            continue
    return None


def event_state(ts: int, now: int) -> str:
    if now < (ts - LIVE_GRACE_MIN * 60):
        return "upcoming"
    if now <= (ts + LIVE_MAX_HOURS * 3600):
        return "live"
    return "ended"


def is_hidden_tag(tag) -> bool:
    for parent in [tag, *tag.parents]:
        if not getattr(parent, "attrs", None):
            continue
        if parent.has_attr("hidden"):
            return True
        style = str(parent.get("style") or "").lower()
        if re.search(r"(?:display\s*:\s*none|visibility\s*:\s*hidden)", style):
            return True
        classes = parent.get("class") or []
        if isinstance(classes, str):
            classes = classes.split()
        if any(c.lower() in {"d-none", "hidden"} for c in classes):
            return True
    return False


def decode_embedded_strings(page_html: str) -> str:
    decoded_chunks = [page_html]
    for b64 in re.findall(r'atob\(\s*[\'"]([A-Za-z0-9+/=]{16,})[\'"]\s*\)', page_html):
        try:
            raw = base64.b64decode(b64).decode("utf-8", errors="ignore")
            if raw:
                decoded_chunks.append(raw)
        except Exception:
            continue
    for b64 in re.findall(r'["\'](eyJ[A-Za-z0-9+/=]{20,})["\']', page_html):
        try:
            raw = base64.b64decode(b64).decode("utf-8", errors="ignore")
            if raw:
                decoded_chunks.append(raw)
        except Exception:
            continue
    return "\n".join(decoded_chunks)


def normalize_hex_key(raw: str) -> str:
    cleaned = re.sub(r"[^0-9a-fA-F]", "", str(raw or ""))
    return cleaned.lower() if len(cleaned) == 32 else ""


def extract_subplayer_urls(page_html: str, base_url: str) -> list[str]:
    found = {}
    searchable = decode_embedded_strings(page_html)

    # 1) <iframe src="..."> / <embed src="...">
    for m in re.finditer(
        r'<(?:iframe|embed)[^>]+(?:src|data)\s*=\s*["\']([^"\']+)["\']',
        searchable,
        re.IGNORECASE,
    ):
        u = m.group(1).strip()
        if "youtube.com" in u.lower() or "chatango" in u.lower():
            continue
        abs_u = urljoin(base_url, u)
        if abs_u.startswith(("http://", "https://")):
            found[abs_u] = True

    # 2) playIframePlayer('...') onclick handlers (used for /raw/... DASH streams)
    for m in re.finditer(
        r'playIframePlayer\s*\(\s*[\'"]([^\'"]+)[\'"]\s*\)',
        searchable,
        re.IGNORECASE,
    ):
        abs_u = urljoin(base_url, m.group(1).strip())
        if abs_u.startswith(("http://", "https://")):
            found[abs_u] = True

    return list(found.keys())


def extract_clearkeys(page_html: str) -> dict[str, str]:
    """Matches scraper.php extract_clearkeys() + UUID/unquoted variants."""
    keys = {}
    searchable = decode_embedded_strings(page_html)

    # 1) Shaka / Dash.js: clearKeys: { "kid": "key", ... }
    for block in re.findall(r"clearkeys?\s*:\s*\{([^}]*)\}", searchable, re.IGNORECASE | re.DOTALL):
        for raw_kid, raw_key in re.findall(
            r'["\']?([0-9a-fA-F-]{32,36})["\']?\s*:\s*["\']([0-9a-fA-F-]{32,36})["\']',
            block,
        ):
            kid = normalize_hex_key(raw_kid)
            key = normalize_hex_key(raw_key)
            if kid and key:
                keys[kid] = key

    # 2) JW Player: clearkey: { keyId: "...", key: "..." }
    for block in re.findall(r"clearkey\s*:\s*\{([^}]*)\}", searchable, re.IGNORECASE | re.DOTALL):
        m_kid = re.search(r'keyId\s*:\s*["\']([0-9a-fA-F-]{32,36})["\']', block, re.IGNORECASE)
        m_key = re.search(r'\bkey\s*:\s*["\']([0-9a-fA-F-]{32,36})["\']', block, re.IGNORECASE)
        if m_kid and m_key:
            kid = normalize_hex_key(m_kid.group(1))
            key = normalize_hex_key(m_key.group(1))
            if kid and key:
                keys[kid] = key

    return keys


def fetch_url(session: requests.Session, url: str, referer: str = f"{ROXIE_BASE}/"):
    try:
        resp = session.get(
            url,
            headers={
                "User-Agent": UA,
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.9",
                "Cache-Control": "no-cache, no-store, must-revalidate",
                "Pragma": "no-cache",
                "Referer": referer,
            },
            timeout=25,
            allow_redirects=True,
        )
        if resp.status_code != 200:
            return None, url
        return resp.text, resp.url
    except Exception as exc:
        print(f"[WARN] Failed to fetch {url}: {exc}")
        return None, url


def check_live_stream_status(url: str, stream_type: str) -> str:
    """
    Used ONLY for LIVE events:
      - 'alive'    : HTTP 200/206 with valid manifest
      - 'not_found': HTTP 404/410 or HTML 404 page -> EXCLUDE
      - 'blocked'  : HTTP 403/401/429 or runner timeout -> KEEP (works on residential IP)
    """
    try:
        resp = requests.get(
            url,
            headers=STREAM_HEADERS,
            timeout=10,
            allow_redirects=True,
            stream=True,
        )
        status = resp.status_code
        if status in (404, 410):
            resp.close()
            return "not_found"
        if status not in (200, 206):
            resp.close()
            return "blocked"

        chunk = next(resp.iter_content(chunk_size=4096), b"")
        resp.close()
        text = chunk.decode("utf-8", errors="ignore").lstrip()
        if not text:
            return "not_found"

        if stream_type == "hls":
            return "alive" if text.startswith("#EXTM3U") else "not_found"
        if stream_type == "dash":
            return "alive" if ("<MPD" in text or "urn:mpeg:dash:schema:mpd" in text or "<?xml" in text) else "not_found"
        return "alive"
    except Exception:
        return "blocked"


def fetch_roxie_domains(session: requests.Session) -> list[str]:
    body, _ = fetch_url(session, f"{ROXIE_BASE}/domainsz77.txt")
    if not body:
        return []
    domains = []
    for line in body.splitlines():
        d = line.strip()
        if d and "." in d and " " not in d and "<" not in d:
            domains.append(d)
    return domains


# ==================== SCRAPING ====================

def scrape_category(session: requests.Session, slug: str, label: str) -> list[dict]:
    target_url = f"{ROXIE_BASE}/{slug.lstrip('/')}"
    html_body, final_url = fetch_url(session, target_url)
    if not html_body:
        return []

    final_path = urlparse(final_url).path.strip("/")
    if final_path != slug.strip("/"):
        return []

    soup = BeautifulSoup(html_body, "html.parser")
    tables = soup.select("table#eventsTable, table.schedule-table")
    if not tables:
        return []

    default_logo = CATEGORY_LOGOS.get(slug.lower(), CATEGORY_LOGOS["default"])
    events = []
    seen = set()

    for tbl in tables:
        if is_hidden_tag(tbl):
            continue
        for tr in tbl.select("tbody tr"):
            if is_hidden_tag(tr):
                continue

            first_td = tr.find("td")
            a = first_td.find("a", href=True) if first_td else None
            td_time = tr.select_one("td.event-start-time")
            if not a or not td_time:
                continue
            if is_hidden_tag(a) or is_hidden_tag(td_time):
                continue

            title = re.sub(r"\s+", " ", a.get_text(" ", strip=True)).strip()
            raw_href = str(a.get("href") or "").strip()
            if not title or not raw_href or raw_href == "#" or raw_href.lower().startswith("javascript:"):
                continue
            if re.match(r"^(?:no\s+events|tbd|coming\s+soon|test)", title, re.IGNORECASE):
                continue

            ts = parse_roxie_time(td_time.get_text(" ", strip=True))
            if ts is None:
                continue

            dedup_key = f"{title.lower()}|{ts}"
            if dedup_key in seen:
                continue
            seen.add(dedup_key)

            href = urljoin(target_url, raw_href)
            img = tr.find("img", src=True)
            logo = urljoin(target_url, str(img["src"]).strip()) if img else default_logo

            events.append(
                {
                    "title": title,
                    "url": href,
                    "start": ts,
                    "cat": label,
                    "slug": slug,
                    "logo": logo,
                }
            )

    return events


def resolve_event(session: requests.Session, event_url: str, domains_cache: dict, ev_state: str) -> list[dict]:
    candidates = []
    seen_pages = set()
    seen_streams = set()
    queue = [event_url]
    pages_html = []

    while queue:
        u = queue.pop(0)
        if u in seen_pages:
            continue
        seen_pages.add(u)

        body, final_url = fetch_url(session, u, referer=event_url)
        if not body:
            continue

        pages_html.append((final_url, body))
        for sub_url in extract_subplayer_urls(body, final_url):
            if sub_url not in seen_pages:
                queue.append(sub_url)

    for final_url, body in pages_html:
        searchable = decode_embedded_strings(body)
        page_keys = extract_clearkeys(searchable)

        # 1) DASH (.mpd) + ClearKey — skip Widevine/keyless CENC .mpd streams (e.g. aiv-cdn.net) that have no ClearKey
        mpds = set(re.findall(r'https?://[^\s"\'<>]+\.mpd(?:\?[^\s"\'<>]*)?', searchable, re.IGNORECASE))
        for m in re.findall(
            r'(?:manifest|file|src)\s*:\s*["\']([^"\']+\.mpd(?:\?[^"\']*)?)["\']',
            searchable,
            re.IGNORECASE,
        ):
            mpds.add(urljoin(final_url, m))

        for mpd in sorted(mpds):
            if mpd in seen_streams:
                continue
            seen_streams.add(mpd)

            # Exclude DASH streams without ClearKey license keys (unplayable Widevine-only streams)
            if not page_keys:
                print(f"[SKIP NO-KEY DASH] {mpd}")
                continue

            candidates.append(
                {
                    "type": "dash",
                    "url": mpd,
                    "keys": dict(page_keys),
                    "headers": STREAM_HEADERS,
                }
            )

        # 2) Direct HLS (.m3u8)
        hls_urls = set(re.findall(r'https?://[^\s"\'<>]+\.m3u8(?:\?[^\s"\'<>]*)?', searchable, re.IGNORECASE))
        for m in re.findall(
            r'(?:file|src|stream_url)\s*[=:]\s*["\']([^"\']+\.m3u8[^"\']*)["\']',
            searchable,
            re.IGNORECASE,
        ):
            hls_urls.add(urljoin(final_url, m))

        for hls in sorted(hls_urls):
            if hls in seen_streams:
                continue
            seen_streams.add(hls)
            candidates.append(
                {
                    "type": "hls",
                    "url": hls,
                    "keys": {},
                    "headers": STREAM_HEADERS,
                }
            )

        # 3) getRandomStream('path', 'sub')
        for stream_path, sub in re.findall(
            r'getRandomStream\(\s*["\']([^"\']+)["\']\s*(?:,\s*["\']([^"\']+)["\'])?\s*\)',
            searchable,
            re.IGNORECASE,
        ):
            sub = sub.strip() if sub else "admin"
            if "domains" not in domains_cache:
                domains_cache["domains"] = fetch_roxie_domains(session)

            domains = domains_cache["domains"]
            if not domains:
                continue

            sample = list(domains)
            random.shuffle(sample)

            if ev_state == "live":
                chosen = None
                blocked_fallback = None
                for domain in sample[:8]:
                    candidate = f"https://{sub}.{domain}/{stream_path.lstrip('/')}"
                    if candidate in seen_streams:
                        chosen = candidate
                        break
                    st = check_live_stream_status(candidate, "hls")
                    if st == "alive":
                        chosen = candidate
                        break
                    if st == "blocked" and blocked_fallback is None:
                        blocked_fallback = candidate

                final_candidate = chosen or blocked_fallback
                if final_candidate and final_candidate not in seen_streams:
                    seen_streams.add(final_candidate)
                    candidates.append(
                        {
                            "type": "hls",
                            "url": final_candidate,
                            "keys": {},
                            "headers": STREAM_HEADERS,
                            "prevalidated": True,
                        }
                    )
            else:
                candidate = f"https://{sub}.{sample[0]}/{stream_path.lstrip('/')}"
                if candidate not in seen_streams:
                    seen_streams.add(candidate)
                    candidates.append(
                        {
                            "type": "hls",
                            "url": candidate,
                            "keys": {},
                            "headers": STREAM_HEADERS,
                        }
                    )

    # Apply 404 exclusion ONLY for LIVE events; keep all UPCOMING streams untouched
    if ev_state != "live":
        for src in candidates:
            src.pop("prevalidated", None)
        return candidates

    valid_sources = []
    for src in candidates:
        if src.pop("prevalidated", False):
            valid_sources.append(src)
            continue
        st = check_live_stream_status(src["url"], src["type"])
        if st != "not_found":
            valid_sources.append(src)
        else:
            print(f"[SKIP 404 LIVE] {src['type'].upper()} -> {src['url']}")

    return valid_sources


def emit_entry(lines: list[str], src: dict, state: str, time_str: str, display: str, group: str, logo: str):
    badge = "[LIVE]" if state == "live" else "[UPCOMING]"
    is_live_attr = "true" if state == "live" else "false"
    safe_title = m3u_attr(f"{badge} {time_str} - {display}")

    lines.append(
        f'#EXTINF:-1 tvg-id="" tvg-name="{safe_title}" '
        f'group-title="{m3u_attr(group)}" tvg-logo="{m3u_attr(logo)}" '
        f'live="{is_live_attr}",{safe_title}'
    )

    for hk, hv in src.get("headers", {}).items():
        if hk.lower() in {"user-agent", "referer", "origin"}:
            lines.append(f"#EXTVLCOPT:http-{hk.lower()}={hv}")

    if src.get("type") == "dash" and src.get("keys"):
        for kid, key in src["keys"].items():
            lines.append("#KODIPROP:inputstream.adaptive.license_type=clearkey")
            lines.append(f"#KODIPROP:inputstream.adaptive.license_key={kid}:{key}")

    lines.append(src["url"])
    lines.append("")


# ==================== MAIN BUILD ====================

def build_playlist():
    now = int(time.time())
    session = requests.Session()
    domains_cache = {"domains": fetch_roxie_domains(session)}

    raw_active = []
    for slug, label in CATEGORIES.items():
        events = scrape_category(session, slug, label)
        print(f"[INFO] {label}: {len(events)} raw events found")
        for ev in events:
            st = event_state(ev["start"], now)
            if st == "ended":
                continue
            ev["state"] = st
            raw_active.append(ev)

    unique_urls = {}
    for ev in raw_active:
        unique_urls.setdefault(ev["url"], ev["state"])

    resolve_cache = {}
    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
        futures = {
            pool.submit(resolve_event, requests.Session(), url, domains_cache, st): url
            for url, st in unique_urls.items()
        }
        for fut in as_completed(futures):
            url = futures[fut]
            try:
                resolve_cache[url] = fut.result()
            except Exception as exc:
                print(f"[WARN] Resolve error for {url}: {exc}")
                resolve_cache[url] = []

    all_events = []
    with_sources = 0
    dropped_live_404 = 0

    for ev in raw_active:
        srcs = resolve_cache.get(ev["url"], [])
        if not srcs:
            if ev["state"] == "live":
                dropped_live_404 += 1
            continue
        ev["sources"] = srcs
        all_events.append(ev)
        with_sources += 1

    all_events.sort(key=lambda e: (0 if e["state"] == "live" else 1, e["start"]))

    tz = ZoneInfo(DISPLAY_TZ)
    m3u_lines = ["#EXTM3U"]
    mpd_total = 0
    hls_total = 0

    for ev in all_events:
        state = ev["state"]
        time_str = datetime.fromtimestamp(ev["start"], tz=timezone.utc).astimezone(tz).strftime(TIME_FORMAT)
        base_name = f"{ev['cat']}: {ev['title']}"
        group = ev["cat"]
        logo = ev.get("logo", "")
        srcs = ev["sources"]

        multi = len(srcs) > 1
        for idx, src in enumerate(srcs):
            if src["type"] == "dash":
                mpd_total += 1
            else:
                hls_total += 1
            num = f" {idx + 1}" if multi else ""
            suffix = (f" [HLS{num}]" if src["type"] == "hls" else f" [DASH{num}]") if multi else ""
            emit_entry(m3u_lines, src, state, time_str, base_name + suffix, group, logo)

    atomic_write(OUTPUT_JSON, json.dumps(all_events, indent=2, ensure_ascii=False))
    atomic_write(OUTPUT_M3U, "\n".join(m3u_lines) + "\n")

    print(
        f"[OK] RoxieStreams built -> {OUTPUT_M3U} | "
        f"Events: {with_sources} (MPD with ClearKey: {mpd_total}, HLS: {hls_total}) | "
        f"Dropped live 404 events: {dropped_live_404}"
    )


if __name__ == "__main__":
    build_playlist()
