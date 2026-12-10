import concurrent.futures
from difflib import SequenceMatcher
import os
import re
import time
import urllib.request
from datetime import datetime, timezone

# ==========================================
# ১ থেকে ১০টি M3U সোর্স লিংক (সরাসরি লিংক বসান)
# ==========================================
M3U_SOURCES = [
    "https://raw.githubusercontent.com/tapas-iptv/All_In_One_Playlist/refs/heads/main/playlists/working_all.m3u",  # 1
    "",  # 2
    "",  # 3
    "",  # 4
    "",  # 5
    "",  # 6
    "",  # 7
    "",  # 8
    "",  # 9
    "",  # 10
]

# ==========================================
# আউটপুট ফাইল ও লোগো সেটিংস
# ==========================================
BASE_PLAYLIST_PATH = "playlists/playlist.m3u"

# True  = সব চ্যানেলে CUSTOM_LOGO_URL ফিক্সড করে বসাবে
# False = কাস্টম লোগো বসাবে না; সোর্সের নিজস্ব tvg-logo থাকলে নেবে, নাহলে চ্যানেলের আগের লোগো রাখবে
FORCE_CUSTOM_LOGO_ALWAYS = False
UPDATE_CYCLE_RUN = True
CUSTOM_LOGO_URL = "https://tinyurl.com/mr2dec8v"

SIMILARITY_THRESHOLD = 0.82
REQUEST_TIMEOUT = 7
MAX_WORKERS = 20

DEAD_PAGE_MARKERS = (
    "<html",
    "<!doctype html",
    "404 not found",
    "403 forbidden",
    "stream offline",
    "channel offline",
    "access denied",
    "token expired",
    "invalid token",
)


def clean_text(text: str) -> str:
    t = (text or "").lower()

    # শুরুর দেশের/ক্যাটাগরির প্রিফিক্স যেমন "IN | Bangla Jago TV" বা "ENT | Dangal TV"
    t = re.sub(
        r"^\s*(in|bd|en|uk|us|pk|ae|sa|ent|news|sports|movies|kids|music|bangla|hindi)\s*[\|\:\-\/]+\s*",
        " ",
        t,
    )
    # মাঝখানে বা শেষে থাকা "| ..." অংশ তুলনার জন্য সরানো
    t = re.sub(r"\s*\|.*$", " ", t)

    # বন্ধনীর ভেতরে থাকা কোয়ালিটি/রেজোলিউশন ট্যাগ
    t = re.sub(
        r"[\(\[\{]\s*(1080p?|1080i|720p?|480p?|576i?|2160p?|4k|fhd|hd|sd|uhd)\s*[\)\]\}]",
        " ",
        t,
    )

    # রেজোলিউশন, কোয়ালিটি ও বাড়তি শব্দ (যেমন music, live, tv, channel)
    t = re.sub(
        r"\b(1080p|1080i|1080|720p|720|480p|576i|2160p|hd|fhd|uhd|4k|sd|hevc|h265|live|bd|tv|channel|music)\b",
        " ",
        t,
    )

    # আলাদা শব্দ হিসেবে থাকা একক/সংক্ষিপ্ত প্রিফিক্স কোড (যেমন "r", "in", "en")
    t = re.sub(r"\b(in|en|bd|r)\b", " ", t)

    t = re.sub(r"[^a-z0-9]+", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def extract_numbers(text: str) -> set[str]:
    # রেজোলিউশন সংখ্যা বাদ দিয়ে আসল চ্যানেল নম্বর বের করা
    filtered = re.sub(r"\b(1080p?|1080i|720p?|480p?|576i?|2160p?|4k)\b", " ", (text or "").lower())
    return set(re.findall(r"\b\d+\b", filtered))


def similarity_score(a: str, b: str) -> float:
    ca, cb = clean_text(a), clean_text(b)
    if not ca or not cb:
        return 0.0
    if ca == cb:
        return 1.0

    # দুটো নামেই যদি আলাদা সংখ্যা থাকে (যেমন 1 বনাম 2), তবে ভুল ম্যাচ ঠেকানো
    na, nb = extract_numbers(a), extract_numbers(b)
    if na and nb and not (na & nb):
        return 0.0

    seq_ratio = SequenceMatcher(None, ca, cb).ratio()

    tokens_a = set(ca.split())
    tokens_b = set(cb.split())
    token_ratio = 0.0
    if tokens_a and tokens_b:
        overlap = len(tokens_a & tokens_b)
        min_len = min(len(tokens_a), len(tokens_b))
        token_ratio = overlap / min_len

    # এক নাম অন্য নামের ভেতরে থাকলে (যেমন "9xm" বনাম "9xm music") বোনাস স্কোর
    contains_bonus = 0.0
    if ca in cb or cb in ca:
        contains_bonus = 0.08

    score = max(seq_ratio, token_ratio * 0.92) + contains_bonus

    # এক পাশে "24" থাকলে সামান্য অ্যাডজাস্টমেন্ট, কিন্তু সম্পূর্ণ ব্লক নয়
    if bool("24" in na) != bool("24" in nb):
        score -= 0.05

    return min(score, 1.0)


def token_expired(url: str) -> bool:
    m = re.search(r"[?&]e=(\d+)", url or "")
    return bool(m) and int(m.group(1)) < time.time()


def has_session_param(url: str) -> bool:
    return "nimblesessionid" in (url or "").lower()


def looks_like_fake_response(raw_bytes: bytes) -> bool:
    if not raw_bytes:
        return True
    sample = raw_bytes[:4096].decode("utf-8", errors="ignore").lower()
    return any(marker in sample for marker in DEAD_PAGE_MARKERS)


def is_working(url: str) -> bool:
    if not url or not url.startswith(("http://", "https://")):
        return False
    if token_expired(url) or has_session_param(url):
        return False

    headers = {
        "User-Agent": "VLC/3.0.20 LibVLC/3.0.20",
        "Accept": "*/*",
    }

    # ১ম ধাপ: আংশিক ডেটা পড়ে আসল স্ট্রিম বা প্লেলিস্ট কি না যাচাই
    try:
        req = urllib.request.Request(
            url,
            headers={**headers, "Range": "bytes=0-4096"},
        )
        with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT) as resp:
            status = getattr(resp, "status", None) or resp.getcode()
            if status not in (200, 206):
                return False

            ctype = (resp.headers.get("Content-Type") or "").lower()
            if "text/html" in ctype:
                return False

            data = resp.read(4096)
            if not data or looks_like_fake_response(data):
                return False

            text_sample = data.decode("utf-8", errors="ignore")
            lower_url = url.lower()

            if ".m3u8" in lower_url or "mpegurl" in ctype:
                return (
                    "#EXTM3U" in text_sample
                    or "#EXTINF" in text_sample
                    or "#EXT-X-" in text_sample
                )

            return len(data) >= 64
    except Exception:
        pass

    # ২য় ধাপ: Range সাপোর্ট না করলে HEAD দিয়ে স্ট্যাটাস যাচাই
    try:
        req = urllib.request.Request(url, method="HEAD", headers=headers)
        with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT) as resp:
            status = getattr(resp, "status", None) or resp.getcode()
            ctype = (resp.headers.get("Content-Type") or "").lower()
            return status == 200 and "text/html" not in ctype
    except Exception:
        return False


def parse_existing_playlist(path: str) -> tuple[list[str], list[dict]]:
    if not os.path.exists(path):
        return ["#EXTM3U", ""], []

    with open(path, "r", encoding="utf-8", errors="ignore") as f:
        lines = f.read().splitlines()

    header_lines = []
    entries = []
    i = 0
    saw_first_extinf = False

    while i < len(lines):
        line = lines[i].strip()
        if line.startswith("#EXTINF"):
            saw_first_extinf = True
            name_m = re.search(r'tvg-name="([^"]*)"', line)
            logo_m = re.search(r'tvg-logo="([^"]*)"', line)
            group_m = re.search(r'group-title="([^"]*)"', line)
            comma_name = line.split(",")[-1].strip() if "," in line else ""

            name = (name_m.group(1) if name_m else "") or comma_name or "Unknown"
            logo = logo_m.group(1).strip() if logo_m else ""
            group = group_m.group(1).strip() if group_m else "General"

            url = ""
            if i + 1 < len(lines) and not lines[i + 1].strip().startswith("#"):
                url = lines[i + 1].strip()
                i += 2
            else:
                i += 1

            entries.append({"name": name, "logo": logo, "group": group, "url": url})
        else:
            if not saw_first_extinf:
                header_lines.append(lines[i])
            i += 1

    if not header_lines or not header_lines[0].strip().startswith("#EXTM3U"):
        header_lines = ["#EXTM3U"]

    return header_lines, entries


def parse_m3u_source(url: str) -> list[dict]:
    try:
        req = urllib.request.Request(
            url,
            headers={"User-Agent": "VLC/3.0.20 LibVLC/3.0.20", "Accept": "*/*"},
        )
        with urllib.request.urlopen(req, timeout=20) as resp:
            text = resp.read().decode("utf-8", errors="ignore")
    except Exception as e:
        print(f"⚠️ M3U source error ({url}): {type(e).__name__}")
        return []

    out = []
    lines = text.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i].strip()
        if line.startswith("#EXTINF"):
            name_m = re.search(r'tvg-name="([^"]*)"', line)
            logo_m = re.search(r'tvg-logo="([^"]*)"', line)
            comma_name = line.split(",")[-1].strip() if "," in line else ""
            name = (name_m.group(1) if name_m else "") or comma_name
            logo = logo_m.group(1).strip() if logo_m else ""
            if i + 1 < len(lines):
                stream_url = lines[i + 1].strip()
                if name and stream_url and not stream_url.startswith("#"):
                    out.append({"name": name.strip(), "logo": logo, "url": stream_url})
            i += 2
        else:
            i += 1
    return out


def main():
    if not UPDATE_CYCLE_RUN:
        print("⏸️ UPDATE_CYCLE_RUN is False. Skipping update.")
        return

    header_lines, entries = parse_existing_playlist(BASE_PLAYLIST_PATH)
    if not entries:
        print(f"⚠️ {BASE_PLAYLIST_PATH} খালি বা পাওয়া যায়নি। আগে বেস প্লেলিস্ট ফাইল রাখুন।")
        return

    # ১. আউটপুট প্লেলিস্টের প্রতিটি চ্যানেলের বর্তমান URL সচল কি না চেক করা
    existing_urls = list({e["url"] for e in entries if e["url"]})
    print(f"🔍 Checking {len(existing_urls)} existing channel links in {BASE_PLAYLIST_PATH}...")
    with concurrent.futures.ThreadPoolExecutor(max_workers=MAX_WORKERS) as ex:
        existing_status = dict(zip(existing_urls, ex.map(is_working, existing_urls)))

    # শুধু যেগুলো সচল নয় (dead / empty / broken), সেগুলোকে রিপ্লেস তালিকায় নেওয়া
    dead_entries = [e for e in entries if not existing_status.get(e["url"], False)]
    working_count = len(entries) - len(dead_entries)
    print(f"✅ Working: {working_count} | 🔄 Dead / Need replacement: {len(dead_entries)}")

    # ২. প্রয়োজন অনুযায়ী সোর্স পুল লোড করা (ডেড চ্যানেলের সচল স্ট্রিমের জন্য অথবা FORCE_CUSTOM_LOGO_ALWAYS=False হলে সোর্স লোগোর জন্য)
    active_urls = [u.strip() for u in M3U_SOURCES[:10] if u and u.strip()]
    source_working = []
    source_logo_pool = []

    if active_urls and (dead_entries or not FORCE_CUSTOM_LOGO_ALWAYS):
        print(f"📥 Loading {len(active_urls)} active M3U source(s) out of 10...")
        raw_pool = []
        for idx, src_url in enumerate(active_urls, 1):
            chs = parse_m3u_source(src_url)
            print(f"   Source #{idx}: {len(chs)} channels")
            raw_pool.extend(chs)

        source_logo_pool = [c for c in raw_pool if c.get("logo")]

        if dead_entries:
            pool_urls = list({c["url"] for c in raw_pool if c["url"]})
            print(f"🔍 Verifying {len(pool_urls)} candidate source URLs...")
            with concurrent.futures.ThreadPoolExecutor(max_workers=MAX_WORKERS) as ex:
                pool_status = dict(zip(pool_urls, ex.map(is_working, pool_urls)))

            source_working = [c for c in raw_pool if pool_status.get(c["url"], False)]
            print(f"⚡ Verified working channels in sources: {len(source_working)}")

    # ৩. শুধু ডেড চ্যানেলগুলোর জন্য সোর্স থেকে সচল স্ট্রিম এনে বসানো
    for e in dead_entries:
        best_score = 0.0
        best_match = None
        for cand in source_working:
            score = similarity_score(e["name"], cand["name"])
            if score >= SIMILARITY_THRESHOLD and score > best_score:
                best_score = score
                best_match = cand

        if best_match:
            e["url"] = best_match["url"]
            if best_match.get("logo"):
                e["logo"] = best_match["logo"]
            print(f"   🔁 Replaced [{e['group']}] {e['name']} -> {best_match['name']} ({best_score:.0%})")
        else:
            print(f"   ❌ No working match found for [{e['group']}] {e['name']} (kept existing)")

    # ৪. ফাইল লেখার সময় True হলে কাস্টম লোগো, False হলে সোর্সের নিজস্ব লোগো / আগের নিজস্ব লোগো
    now = datetime.now(timezone.utc)
    out_lines = list(header_lines)
    out_lines.append(f"# Last Updated (UTC): {now.strftime('%Y-%m-%d %H:%M')}")
    out_lines.append("")

    for e in entries:
        if FORCE_CUSTOM_LOGO_ALWAYS and CUSTOM_LOGO_URL:
            logo = CUSTOM_LOGO_URL
        else:
            matched_logo = ""
            best_logo_score = 0.0
            for src_ch in source_logo_pool:
                sc = similarity_score(e["name"], src_ch["name"])
                if sc >= SIMILARITY_THRESHOLD and sc > best_logo_score:
                    best_logo_score = sc
                    matched_logo = src_ch["logo"]
            logo = matched_logo or e["logo"]

        out_lines.append(
            f'#EXTINF:-1 tvg-name="{e["name"]}" tvg-logo="{logo}" group-title="{e["group"]}",{e["name"]}'
        )
        out_lines.append(e["url"])

    os.makedirs(os.path.dirname(BASE_PLAYLIST_PATH), exist_ok=True)
    with open(BASE_PLAYLIST_PATH, "w", encoding="utf-8") as f:
        f.write("\n".join(out_lines).strip() + "\n")

    print(f"✅ Successfully updated {BASE_PLAYLIST_PATH}")


if __name__ == "__main__":
    main()
