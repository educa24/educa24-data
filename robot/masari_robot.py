#!/usr/bin/env python3
"""Educa24 «مساري المهني» robot (runs free on GitHub Actions).

Every run:
 1. Reads fresh news from sources.json: RSS feeds, WordPress site searches
    (site/?s=words&feed=rss2) and Bing News searches, plus a few pages.
 2. Keeps the items about lists/results the app follows (promotion lists,
    professional exam, transfer movements, abroad, inspection, guidance and
    planning, educational administration) and the announcements (registration
    open for the movement or the exam).
 3. Downloads the list (PDF, Google Drive), reads its text and keeps ONLY the
    salted SHA-256 hashes of the PPR numbers (no names, no PPR in clear).
    For movement results it also keeps where each PPR moves (destination).
 4. Writes masari.json, sends one Firebase notification to the topic of the
    list (national or per academy), and commits.

Secrets (GitHub → Settings → Secrets → Actions):
  GEMINI_API_KEY        optional, key from a Google project WITHOUT billing
  FCM_SERVICE_ACCOUNT   JSON of the Firebase service account (educa24-app)
Nothing is published when a check fails; the run log says why.
"""
from __future__ import annotations

import hashlib
import html
import json
import os
import re
import secrets
import subprocess
import sys
import tempfile
import time
import urllib.parse
from datetime import date, datetime, timezone
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "masari.json"
STATE = ROOT / "robot" / "state.json"
SOURCES = ROOT / "robot" / "sources.json"
REPORT = ROOT / "robot" / "report.json"
UA = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"),
    "Accept-Language": "ar,fr;q=0.8,en;q=0.6",
}
DRY = "--dry" in sys.argv
INIT = "--init" in sys.argv

ACADEMIES = [
    "طنجة تطوان الحسيمة", "الشرق", "فاس مكناس", "الرباط سلا القنيطرة",
    "بني ملال خنيفرة", "الدار البيضاء سطات", "مراكش آسفي", "درعة تافيلالت",
    "سوس ماسة", "كلميم واد نون", "العيون الساقية الحمراء", "الداخلة وادي الذهب",
]
# Short words that identify each academy in a title (index = position above).
ACADEMY_WORDS = [
    ["طنجة", "تطوان", "الحسيمة"], ["الشرق", "وجدة"], ["فاس", "مكناس"],
    ["الرباط", "سلا", "القنيطرة"], ["بني ملال", "خنيفرة"], ["الدار البيضاء", "سطات"],
    ["مراكش", "آسفي"], ["درعة", "تافيلالت", "الرشيدية"], ["سوس", "ماسة", "أكادير"],
    ["كلميم", "واد نون"], ["العيون", "الساقية الحمراء"], ["الداخلة", "وادي الذهب"],
]

TYPES = {
    "promotion_lists": ["الترقية بالاختيار", "لوائح الترقية", "الترقي بالاختيار", "جداول الترقي"],
    "professional_exam": ["امتحان الكفاءة المهنية", "الامتحانات المهنية", "الامتحان المهني",
                          "امتحانات الكفاءة المهنية", "الكفاءة المهنية"],
    "movement": ["حركة الانتقالية", "حركات الانتقالية", "حركة انتقالية", "الحركة المحلية",
                 "الحركة الجهوية", "الحركة الوطنية", "طلبات الانتقال"],
    "abroad": ["الجالية المغربية", "الأساتذة بالخارج", "تدريس اللغة العربية والثقافة المغربية", "مؤسسة الحسن الثاني"],
    "inspection": ["مركز تكوين مفتشي التعليم", "سلك المفتشين", "التفتيش التربوي"],
    "guidance": ["مركز التوجيه والتخطيط", "التوجيه والتخطيط التربوي"],
    "administration": ["الإدارة التربوية", "أطر الإدارة التربوية", "المناصب الإدارية"],
    # Entry contests for future teachers (students follow the app too).
    "crmef": ["المراكز الجهوية لمهن التربية والتكوين", "أطر الأكاديميات", "أطر التدريس",
              "مباراة التعليم", "مباريات التعليم", "توظيف الأساتذة", "مباراة ولوج مهن التدريس",
              "الإجازة في التربية", "سلك تأهيل أطر هيئة التدريس"],
}
TYPE_IDS = {"guidance": "guidance_planning"}  # ids used by the app
RESULT_WORDS = ["نتائج", "لوائح", "لائحة", "المستفيدين", "المستفيدات", "الناجحين",
                "الناجحات", "المقبولين", "الفائزين"]
ANNOUNCE_WORDS = ["فتح باب الترشيح", "بدء التسجيل", "انطلاق عملية", "المذكرة الإطار",
                  "مذكرة وزارية", "المذكرة المنظمة", "آخر أجل", "تمديد", "إجراء الحركة",
                  "المشاركة في الحركة", "التسجيل في", "الترشح"]
# Professional exam: the memo is often titled only «مذكرة … تنظيم امتحانات …»
EXAM_ANNOUNCE_WORDS = ["مذكرة", "إعلان عن مباراة", "تنظيم مباراة", "إجراء مباراة",
                       "الانتقاء الأولي", "الاختبارات الكتابية", "استدعاء", "الاستدعاءات", "تنظيم", "إجراء", "موعد", "تاريخ", "مواعيد", "بلاغ",
                  "فتح التسجيل", "الإعلان عن", "منصة", "دورة"]
# News ABOUT results (cancelled, criticised, discussed) is never the list itself.
RESULT_NOISE_WORDS = ["تلغي", "إلغاء", "ألغت", "يلغي", "تحتج", "احتجاج", "هزالة", "تطالب", "يطالب",
                      "جدل", "انتقاد", "طعون", "طعن", "تظلم", "نقابة", "نقابات", "النقابات",
                      "الوزير", "برادة", "لقاء", "حوار", "غضب", "استياء", "فضيحة", "تلاعب",
                      "مصدر", "مرتقب", "موعد الإعلان", "متى", "قريبا", "تأخر", "تأجيل"]
# News that talks about the exam/movement but is not the memo yet.
NOT_YET_WORDS = ["مرتقب", "تأجيل", "تؤجل", "يؤجل", "جدل", "يطالب", "تطالب", "احتجاج"]


RESULT_QUERIES = [  # Bing News, results + announces
    "نتائج مباراة التعليم أطر الأكاديميات", "نتائج الانتقاء الأولي مباراة التعليم",
    "النتائج النهائية مباراة أطر الأكاديميات", "نتائج الامتحان المهني التعليم",
    "لوائح الترقية بالاختيار وزارة التربية الوطنية", "نتائج مباراة الإدارة التربوية",
]
MEN_QUERIES = [  # Bing web search inside the ministry site (blocks GitHub directly)
    "site:men.gov.ma نتائج", "site:men.gov.ma مذكرة", "site:men.gov.ma مباراة",
    "site:men.gov.ma الحركة الانتقالية", "site:men.gov.ma امتحانات الكفاءة المهنية",
]
ANNOUNCE_QUERIES = [
    "مباراة التعليم أطر الأكاديميات التسجيل", "مباراة ولوج المراكز الجهوية لمهن التربية والتكوين",
    "مذكرة مباراة الإدارة التربوية", "مباراة ولوج مركز تكوين مفتشي التعليم",
    "مباراة مركز التوجيه والتخطيط التربوي", "مذكرة الترقية بالاختيار التعليم",
    "انتقاء أساتذة اللغة العربية والثقافة المغربية بالخارج",
"مذكرة امتحانات الكفاءة المهنية", "التسجيل في امتحانات الكفاءة المهنية",
                    "الامتحان المهني التعليم مذكرة", "امتحانات الكفاءة المهنية منصة التسجيل",
                    "مذكرة الحركة الانتقالية التعليم", "فتح باب المشاركة في الحركة الانتقالية",
                    "الحركة الانتقالية الجهوية مذكرة", "الحركة الانتقالية المحلية مذكرة"]
EDUCA24_FEED = "https://www.educa24.ma/feeds/posts/default?alt=rss&max-results=25"


# ── helpers ─────────────────────────────────────────────────────────────────

def log(*a):
    print(*a, flush=True)


def load(p: Path, default):
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return default


def save(p: Path, obj):
    p.write_text(json.dumps(obj, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")


LAST_ERROR: dict[str, str] = {}
ANNOUNCED: dict[str, str] = {}  # type -> day of the last announce push (state.json)
DEAD: dict[str, int] = {}  # failures per site during this run


def get(url: str, tries: int = 3, timeout: int = 40, **kw) -> requests.Response | None:
    for i in range(tries):
        try:
            r = requests.get(url, headers=UA, timeout=timeout, **kw)
            if r.status_code == 200:
                return r
            log(f"  HTTP {r.status_code} {url}")
            LAST_ERROR[url] = f"HTTP {r.status_code}"
            return None
        except Exception as e:  # network hiccup: retry
            log(f"  retry {i + 1} {url}: {e}")
            LAST_ERROR[url] = type(e).__name__
            time.sleep(4 * (i + 1))
    return None


def strip_tags(s: str) -> str:
    return html.unescape(re.sub(r"<[^>]+>", " ", s)).strip()


# The year a type's memo is named after, at the earliest (v1.1.27 robot):
# Google News sometimes dates an OLD article as new (an Agadir24 article of
# March 2026 on the «حركة الإدارة التربوية 2026» came back on 6 Dec 2026).
# Movements are named after the spring they happen in: from September on,
# only next year's memo is news. Promotion lists of year N come out in N+1.
def min_year_for(typ: str) -> int:
    t = date.today()
    if typ in ("movement", "administration"):
        return t.year + 1 if t.month >= 9 else t.year
    if typ == "promotion_lists":
        return t.year - 1
    return t.year


def stale_year(typ: str, title: str) -> bool:
    """True when the title only names years that are already past for [typ]."""
    ys = [int(y) for y in re.findall(r"20[2-3]\d", title)]
    return bool(ys) and max(ys) < min_year_for(typ)


def school_year_ok(text: str) -> bool:
    """Only this year's (and last year's) lists."""
    y = date.today().year
    return any(str(v) in text for v in (y - 1, y, y + 1))


# ── 1. news items ───────────────────────────────────────────────────────────

STATS: dict[str, dict] = {}  # per source: items read or the error (report.json)


def _stat(url: str, n: int | None, err: str = "") -> None:
    STATS[url] = {"items": n, **({"error": err} if err else {})}


def real_url(link: str) -> str:
    """Bing News links are redirects: the article is in the url= parameter."""
    if "bing.com/news/apiclick" in link:
        q = urllib.parse.parse_qs(urllib.parse.urlparse(link).query)
        if q.get("url"):
            return q["url"][0]
    return link


def rss(url: str, days: int = 4) -> list[dict]:
    """Items of an RSS / Atom feed published in the last [days] days."""
    from email.utils import parsedate_to_datetime
    host = urllib.parse.urlparse(url).netloc
    if DEAD.get(host, 0) >= 2:  # this site failed twice in this run: skip it
        _stat(url, None, "skipped (site not answering)")
        return []
    r = get(url, tries=1, timeout=25)
    if not r:
        DEAD[host] = DEAD.get(host, 0) + 1
        _stat(url, None, LAST_ERROR.get(url, "no answer"))
        return []
    items = []
    now = datetime.now(timezone.utc)
    blocks = re.findall(r"<item[\s>](.*?)</item>", r.text, re.S) or \
        re.findall(r"<entry[\s>](.*?)</entry>", r.text, re.S)
    for it in blocks:
        t = re.search(r"<title[^>]*>(.*?)</title>", it, re.S)
        l = re.search(r"<link>(.*?)</link>", it, re.S) or \
            re.search(r'<link[^>]+href="([^"]+)"', it)
        d = re.search(r"<(?:pubDate|published|updated)>(.*?)</", it, re.S)
        if not (t and l):
            continue
        try:
            if d:
                raw = d.group(1).strip()
                when = (datetime.fromisoformat(raw.replace("Z", "+00:00")) if "T" in raw[:20]
                        else parsedate_to_datetime(raw))
                if (now - when).days > days:
                    continue
        except Exception:
            pass
        title = strip_tags(re.sub(r"<!\[CDATA\[(.*?)\]\]>", r"\1", t.group(1), flags=re.S))
        link = real_url(html.unescape(strip_tags(re.sub(r"<!\[CDATA\[(.*?)\]\]>", r"\1", l.group(1)))))
        items.append({"title": title, "url": link, "fresh": True})
    _stat(url, len(items))
    return items


def search_feeds(cfg: dict) -> list[str]:
    """WordPress searches (site/?s=words&feed=rss2) and Bing News searches."""
    out = []
    for site in cfg.get("wordpress_sites", []):
        for w in cfg.get("search_words", []):
            out.append(f"{site.rstrip('/')}/?s={urllib.parse.quote(w)}&feed=rss2")
    for w in cfg.get("bing_news", []):
        out.append("https://www.bing.com/news/search?format=rss&setlang=ar&cc=MA&q="
                   + urllib.parse.quote(w))
    return out


def page_links(url: str) -> list[dict]:
    r = get(url)
    if not r:
        _stat(url, None, LAST_ERROR.get(url, "no answer"))
        return []
    out = []
    for m in re.finditer(r'<a[^>]+href="([^"]+)"[^>]*>(.*?)</a>', r.text, re.S | re.I):
        href, text = m.group(1), strip_tags(m.group(2))
        if len(text) < 8:
            continue
        out.append({"title": text, "url": urllib.parse.urljoin(r.url, href)})
    _stat(url, len(out))
    return out


def norm_title(t: str) -> str:
    """Same news on several sites: compare titles without punctuation/spaces."""
    t = re.sub(r"[\u064B-\u0652ـ]", "", t)  # harakat, tatweel
    t = re.sub(r"[^\w]+", " ", t).strip()
    return " ".join(t.split()[:12])


def classify_words(title: str) -> tuple[str | None, str | None]:
    """(type, kind) from keywords; kind = result | announce."""
    t = title.replace("ـ", "")
    typ = None
    for k, words in TYPES.items():
        if any(w in t for w in words):
            typ = TYPE_IDS.get(k, k)
            break
    if not typ:
        return None, None
    if any(w in t for w in RESULT_WORDS):
        return typ, "result"
    words = ANNOUNCE_WORDS + (EXAM_ANNOUNCE_WORDS if typ != "movement" else [])
    if any(w in t for w in words) and not any(w in t for w in NOT_YET_WORDS):
        return typ, "announce"
    return typ, None


def academy_of(text: str) -> int:
    for i, words in enumerate(ACADEMY_WORDS):
        if any(w in text for w in words):
            return i
    return -1


def scope_of(text: str) -> str | None:
    if "المحلية" in text:
        return "local"
    if "الجهوية" in text:
        return "regional"
    if "الوطنية" in text:
        return "national"
    return None


# ── 2. Gemini (optional, free tier) ─────────────────────────────────────────

GEMINI = os.environ.get("GEMINI_API_KEY", "").strip()
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-2.5-flash")


def gemini_json(prompt: str) -> dict | None:
    if not GEMINI:
        return None
    url = (f"https://generativelanguage.googleapis.com/v1beta/models/"
           f"{GEMINI_MODEL}:generateContent")
    body = {"contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {"responseMimeType": "application/json", "temperature": 0}}
    for i in range(3):
        try:
            r = requests.post(url, json=body, timeout=90,
                              headers={"x-goog-api-key": GEMINI})
            if r.status_code == 429:
                time.sleep(30 * (i + 1))
                continue
            r.raise_for_status()
            txt = r.json()["candidates"][0]["content"]["parts"][0]["text"]
            return json.loads(txt)
        except Exception as e:
            log(f"  gemini: {e}")
            time.sleep(5)
    return None


def gemini_check(title: str, text: str) -> dict | None:
    return gemini_json(
        "أنت تساعد تطبيقاً للأساتذة في المغرب. هذا عنوان ومقتطف من وثيقة.\n"
        f"العنوان: {title}\nالمقتطف:\n{text[:3500]}\n\n"
        "أجب بـ JSON فقط: {\"relevant\": true/false (هل هي لائحة نتائج أو مستفيدين رسمية لموظفي التربية الوطنية، أو لائحة نتائج مباراة ولوج مهن التدريس وأطر الأكاديميات، لهذه السنة)، "
        "\"type\": واحد من promotion_lists, professional_exam, movement, abroad, inspection, guidance_planning, administration, crmef, "
        "\"scope\": national أو regional أو local أو null، \"academy\": رقم الأكاديمية 1-12 حسب الترتيب "
        + "، ".join(ACADEMIES) + " أو 0 إذا كانت وطنية، \"title\": عنوان عربي قصير وواضح للائحة}")


# ── 3. lists → hashes ───────────────────────────────────────────────────────

def drive_direct(url: str) -> str:
    m = re.search(r"drive\.google\.com/(?:file/d/|open\?id=)([\w-]+)", url)
    if m:
        return f"https://drive.google.com/uc?export=download&id={m.group(1)}"
    m = re.search(r"docs\.google\.com/document/d/([\w-]+)", url)
    if m:
        return f"https://docs.google.com/document/d/{m.group(1)}/export?format=pdf"
    return url


def pdf_urls(article_url: str) -> list[str]:
    """PDF / Drive links inside an article (or the URL itself if it is one)."""
    if re.search(r"\.pdf($|\?)|drive\.google|docs\.google", article_url, re.I):
        return [drive_direct(article_url)]
    r = get(article_url)
    if not r:
        return []
    urls = []
    for m in re.finditer(r'href="([^"]+)"', r.text):
        u = urllib.parse.urljoin(r.url, html.unescape(m.group(1)))
        if re.search(r"\.pdf($|\?)|drive\.google\.com/(file|open)|docs\.google\.com/document", u, re.I):
            u = drive_direct(u)
            if u not in urls:
                urls.append(u)
    return urls[:30]


def pdf_text(url: str) -> str:
    r = get(url)
    if not r or not r.content.startswith(b"%PDF"):
        return ""
    with tempfile.TemporaryDirectory() as d:
        p = Path(d) / "l.pdf"
        p.write_bytes(r.content)
        try:
            out = subprocess.run(["pdftotext", "-layout", str(p), "-"],
                                 capture_output=True, timeout=300)
            return out.stdout.decode("utf-8", "ignore")
        except Exception as e:
            log(f"  pdftotext: {e}")
            return ""


PPR_RE = re.compile(r"(?<![\d/.-])(\d{5,10})(?![\d/.-])")


def norm_ppr(s: str) -> str:
    s = s.translate(str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789"))
    s = re.sub(r"\D", "", s)
    return s.lstrip("0") or s


def pprs_by_line(text: str) -> list[tuple[str, str]]:
    """(ppr, line) for lines that look like a person row: a 5-10 digit number
    and some letters (the name). Numbers repeated 3+ times are codes, not PPR."""
    text = text.translate(str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789"))
    rows, count = [], {}
    for line in text.splitlines():
        if not re.search(r"[A-Za-z؀-ۿ]{2,}", line):
            continue
        for n in PPR_RE.findall(line):
            if n.startswith(("19", "20")) and len(n) == 8 and n[4:6] <= "12":
                continue  # 20260115 = a date
            rows.append((norm_ppr(n), line))
            count[norm_ppr(n)] = count.get(norm_ppr(n), 0) + 1
    return [(p, l) for p, l in rows if count[p] < 3]


def destinations(rows: list[tuple[str, str]]) -> dict[str, str]:
    """Movement lists: learn the destination columns from a sample (one Gemini
    call), then apply them to every row of the same shape."""
    if not rows or not GEMINI:
        return {}
    split = [re.split(r"\s{2,}", l.strip()) for _, l in rows]
    widths = {}
    for cols in split:
        widths[len(cols)] = widths.get(len(cols), 0) + 1
    width = max(widths, key=widths.get)
    sample = [c for c in split if len(c) == width][:12]
    ans = gemini_json(
        "هذه صفوف من لائحة نتائج الحركة الانتقالية لأساتذة المغرب، كل صف مقسم إلى أعمدة (JSON):\n"
        + json.dumps(sample, ensure_ascii=False)
        + "\nأعطني بـ JSON فقط أرقام الأعمدة (تبدأ من 0) التي تصف مكان الانتقال الجديد (المؤسسة/الجماعة/المديرية المستقبلة)، "
        "بالترتيب الذي يُقرأ به: {\"dest\": [..]}. إذا لم تكن واضحة أعط {\"dest\": []}.")
    cols = [i for i in (ans or {}).get("dest", []) if isinstance(i, int) and 0 <= i < width]
    if not cols:
        return {}
    out = {}
    for (ppr, _), c in zip(rows, split):
        if len(c) == width:
            d = "، ".join(c[i].strip() for i in cols if c[i].strip() and not PPR_RE.fullmatch(c[i].strip()))
            if 3 <= len(d) <= 160:
                out[ppr] = d
    # Sanity: most rows of the modal shape must have a destination.
    return out if len(out) >= 0.6 * widths[width] else {}


# ── 4. Firebase notification ────────────────────────────────────────────────

PUSHES: list[tuple] = []  # sent at the end, once masari.json is online


def fcm_send(topic: str, title: str, body: str, screen: str = "masari-results") -> None:
    PUSHES.append((topic, title, body, screen))


def publish_then_push() -> None:
    """Pushes only after masari.json is on GitHub (and the raw cache of 5 min
    has expired), so a teacher who taps the notification sees the new data."""
    if not PUSHES:
        return
    if not DRY and os.environ.get("GITHUB_ACTIONS"):
        import subprocess
        sh = lambda *c: subprocess.run(list(c), cwd=ROOT, check=False)
        sh("git", "config", "user.name", "educa24-robot")
        sh("git", "config", "user.email", "robot@users.noreply.github.com")
        sh("git", "add", "masari.json", "robot/state.json", "robot/report.json")
        sh("git", "commit", "-m", "robot: " + datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M"))
        if sh("git", "push").returncode == 0:
            log("  data online, waiting for the cache before the pushes")
            time.sleep(330)
    for p in PUSHES:
        _fcm_send_now(*p)


def _fcm_send_now(topic: str, title: str, body: str, screen: str) -> None:
    raw = os.environ.get("FCM_SERVICE_ACCOUNT", "").strip()
    if not raw or DRY:
        log(f"  (no push) {topic}: {title}")
        return
    from google.oauth2 import service_account
    import google.auth.transport.requests as gtr
    info = json.loads(raw)
    cred = service_account.Credentials.from_service_account_info(
        info, scopes=["https://www.googleapis.com/auth/firebase.messaging"])
    cred.refresh(gtr.Request())
    msg = {"message": {
        "topic": topic,
        "notification": {"title": title, "body": body},
        "data": {"screen": screen, "masari": "1"},
        "android": {"priority": "high", "notification": {"channel_id": "educa24_masari"}},
    }}
    r = requests.post(
        f"https://fcm.googleapis.com/v1/projects/{info['project_id']}/messages:send",
        json=msg, headers={"Authorization": f"Bearer {cred.token}"}, timeout=30)
    log(f"  push {topic}: {r.status_code}")


PUSH_TEXT = {
    "promotion_lists": "صدرت لوائح الترقية بالاختيار",
    "professional_exam": "صدرت نتائج امتحان الكفاءة المهنية",
    "movement": "صدرت نتائج الحركة الانتقالية",
    "abroad": "صدرت نتائج انتقاء أساتذة الجالية",
    "inspection": "صدرت نتائج مباراة التفتيش",
    "guidance_planning": "صدرت نتائج مباراة التوجيه والتخطيط",
    "administration": "صدرت نتائج الإدارة التربوية",
    "crmef": "صدرت نتائج مباراة التعليم (أطر الأكاديميات)",
}


# ── main ────────────────────────────────────────────────────────────────────

def main() -> int:
    data = load(DATA, None)
    if not data:
        log("masari.json missing")
        return 1
    state = load(STATE, {"seen": []})
    seen = set(state["seen"])
    ANNOUNCED.update(state.get("announced", {}))
    # Contest announcements («…_news») leave the list after 60 days.
    old_news = [d for d in data.get("deadlines", []) if str(d.get("id", "")).endswith("_news")
                and (date.today() - date.fromisoformat(d.get("announced", "2000-01-01"))).days > 60]
    # …and at once when their title only names past years (old article
    # dated as new by a news search).
    old_news += [d for d in data.get("deadlines", []) if str(d.get("id", "")).endswith("_news")
                 and d not in old_news and stale_year(d.get("kind", ""), d.get("title", ""))]
    if old_news:
        data["deadlines"] = [d for d in data["deadlines"] if d not in old_news]
        data["updated"] = date.today().isoformat()
        if not DRY:
            save(DATA, data)
    pin_announced(data)
    # Results without a real list (published by older robots) are removed.
    # (crmef lists name candidates by exam number / CIN, never by PPR: kept.)
    def has_list(r):
        return len(r.get("hashes", [])) >= 3 or (r.get("type") == "crmef" and r.get("pdf"))
    bad = [r for r in data.get("results", []) if not has_list(r)]
    if bad:
        data["results"] = [r for r in data["results"] if has_list(r)]
        data["updated"] = date.today().isoformat()
        log(f"removed {len(bad)} results without a list")
        if not DRY:
            save(DATA, data)
    for d in data.get("deadlines", []):
        if d.get("announced") and not d.get("note") and d.get("kind") in ANNOUNCE_SUB:
            d["sub"] = ANNOUNCE_SUB[d["kind"]]
            d["note"] = "اضغط «المذكرة الرسمية» لقراءة الشروط والآجال."
            data["updated"] = date.today().isoformat()
            if not DRY:
                save(DATA, data)
    cfg = load(SOURCES, {"queries": [], "pages": []})
    # New or edited sources: this run only remembers what they already list,
    # so old news found by a new source never triggers a notification.
    global INIT
    sig = hashlib.sha1(SOURCES.read_bytes()).hexdigest()[:12] if SOURCES.exists() else ""
    if state.get("sources_sig") != sig:
        if state.get("sources_sig"):
            log("sources changed: this run only remembers the existing news")
        INIT = True
        state["sources_sig"] = sig

    items = []
    for q in cfg.get("feeds", []) + search_feeds(cfg):
        items += rss(q)
    # Educa24's own blog often posts the memo first. Kept here (not in
    # sources.json) so adding it does not restart the robot's memory.
    items += rss(EDUCA24_FEED, days=1)
    # Google News + Bing News searches for the memos themselves (all Moroccan
    # sites). Used ONLY for announces, so they can never trigger a results push.
    code_items = []
    for q in ANNOUNCE_QUERIES:
        qq = urllib.parse.quote(q)
        for u in ("https://news.google.com/rss/search?hl=ar&gl=MA&ceid=MA:ar&q=" + qq,
                  "https://www.bing.com/news/search?format=rss&setlang=ar&cc=MA&q=" + qq):
            code_items += [dict(x, announce_only=True) for x in rss(u, days=2)]
    for q in RESULT_QUERIES:
        code_items += rss("https://www.bing.com/news/search?format=rss&setlang=ar&cc=MA&q="
                          + urllib.parse.quote(q), days=3)
    for q in MEN_QUERIES:
        code_items += rss("https://www.bing.com/search?format=rss&setlang=ar&cc=MA&q="
                          + urllib.parse.quote(q), days=7)
    # Searches written in the code: when they change, this run only remembers
    # what they find (old news never triggers a notification).
    csig = hashlib.sha1(json.dumps([ANNOUNCE_QUERIES, RESULT_QUERIES, MEN_QUERIES,
                                    sorted(TYPES)], ensure_ascii=False).encode()).hexdigest()[:12]
    if state.get("code_sig") != csig:
        log("code searches changed: this run only remembers what they find")
        for it in code_items:
            it["learn_only"] = True
        state["code_sig"] = csig
    items += code_items
    for p in cfg.get("pages", []):
        items += page_links(p)
    log(f"{len(items)} items")
    # Manual announces: robot/manual.json, filled by hand on GitHub when the
    # news is only on Facebook or a site the robot cannot read.
    manual = load(ROOT / "robot" / "manual.json", []) if (ROOT / "robot" / "manual.json").exists() else []
    for m in manual if isinstance(manual, list) else []:
        t, u, typ = m.get("title", ""), m.get("url", ""), m.get("type", "professional_exam")
        if not t or not u or "manual:" + u in seen:
            continue
        seen.add("manual:" + u)
        log(f"* manual {typ}: {t}")
        if not INIT:
            changed_manual = announce(data, typ, {"title": t, "url": u})
            if changed_manual:
                data["updated"] = date.today().isoformat()
                if not DRY:
                    save(DATA, data)
    titles = state.setdefault("titles", {})  # normalized title -> day seen
    today_n = date.today().toordinal()
    for k in [k for k, v in titles.items() if today_n - v > 30]:
        del titles[k]

    results = data.setdefault("results", [])
    known = {r.get("url") for r in results}
    changed = False
    for it in items:
        key = it["url"]
        typ, kind = classify_words(it["title"])
        # An announce already read once is checked again: an older robot may
        # have skipped it (title words), and announce() never notifies twice.
        if key in seen and kind != "announce":
            continue
        if it.get("announce_only") and kind != "announce":
            continue  # news searches: memos only, never results
        seen.add(key)
        if not typ or not kind:
            continue
        nt = norm_title(it["title"])
        if nt in titles:
            continue  # the same news already read on another site
        titles[nt] = today_n
        if not it.get("fresh") and not school_year_ok(it["title"]):
            continue
        if INIT or it.get("learn_only"):
            continue  # first run: only remember what already exists
        if kind == "result" and any(w in it["title"] for w in RESULT_NOISE_WORDS):
            log(f"  news about results, not a list: {it['title']}")
            continue
        log(f"* {typ}/{kind}: {it['title']}")
        if kind == "announce":
            if stale_year(typ, it["title"]):
                log(f"  old news (past year in the title), skipped: {it['title']}")
                continue
            changed |= announce(data, typ, it)
            continue
        for u in pdf_urls(it["url"]) or [None]:
            if u in known:
                continue
            text = pdf_text(u) if u else ""
            rows = pprs_by_line(text)
            if rows:
                fp = hashlib.sha256("|".join(sorted({p for p, _ in rows})).encode()).hexdigest()[:20]
                fps = state.setdefault("lists", {})
                if fp in fps:
                    log(f"  same list already published: {u}")
                    known.add(u)
                    continue
                fps[fp] = today_n
            g = gemini_check(it["title"], text or it["title"]) if GEMINI else None
            if g is not None and not g.get("relevant", False):
                log(f"  not relevant: {u}")
                continue
            typ2 = (g or {}).get("type") or typ
            if typ2 not in PUSH_TEXT:
                typ2 = typ
            # The academy comes from the title only: the rows of a national
            # list are full of city names.
            acad = int((g or {}).get("academy") or 0) - 1 if g else academy_of(it["title"])
            if not -1 <= acad <= 11:
                acad = -1
            scope = ((g or {}).get("scope") or scope_of(it["title"])) if typ2 == "movement" else None
            if scope == "national" or "الوطني" in it["title"]:
                acad = -1
            salt = secrets.token_hex(8)
            h = lambda p: hashlib.sha256(f"{salt}:{p}".encode()).hexdigest()
            entry = {
                "id": hashlib.sha1((u or key).encode()).hexdigest()[:12],
                "type": typ2,
                "title": ((g or {}).get("title") or it["title"])[:120],
                "published": date.today().isoformat(),
                "academy": acad,
                "url": u or key,
                "salt": salt,
                "hashes": sorted({h(p) for p, _ in rows}),
            }
            if scope:
                entry["scope"] = scope
            if typ2 == "movement" and rows:
                dest = destinations(rows)
                if dest:
                    entry["details"] = {h(p): d for p, d in dest.items()}
            if typ2 == "crmef" and u:
                entry["pdf"] = True  # candidates' list: opened by the reader, no PPR
            if len(entry["hashes"]) < 3 and not entry.get("pdf"):
                # No real list of PPR numbers: an article ABOUT results, an
                # old page or a PDF we cannot read. Never publish or notify.
                log(f"  no list of PPR numbers, skipped: {u or key}")
                continue
            log(f"  + {entry['title']} · academy {acad} · {len(entry['hashes'])} PPR"
                f" · {len(entry.get('details', {}))} destinations")
            results.insert(0, entry)
            known.add(u)
            changed = True
            topic = f"masari_{typ2}" + (f"_{acad + 1}" if acad >= 0 else "")
            where = f" ({ACADEMIES[acad]})" if acad >= 0 else ""
            fcm_send(topic, PUSH_TEXT[typ2] + where,
                     "افتح «نتائجي» لترى اللائحة." if typ2 == "crmef" else
                     "افتح «نتائجي»: هاتفك يبحث عن رقم تأجيرك في اللائحة.")

    # keep the file small: results of the last 400 days only
    limit = date.today().toordinal() - 400
    data["results"] = [r for r in results
                       if date.fromisoformat(r["published"]).toordinal() >= limit]
    state["seen"] = sorted(seen)[-5000:]
    state["announced"] = ANNOUNCED
    state["lists"] = dict(sorted(state.get("lists", {}).items(), key=lambda kv: kv[1])[-300:])
    ok = sum(1 for v in STATS.values() if v.get("items"))
    report = {
        "run": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "sources_answering": f"{ok}/{len(STATS)}",
        "items": len(items),
        "gemini": bool(GEMINI),
        "sources": STATS,
    }
    log(f"sources answering: {ok}/{len(STATS)}")
    if not DRY:
        save(STATE, state)
        save(REPORT, report)
    if changed:
        data["updated"] = date.today().isoformat()
        if not DRY:
            save(DATA, data)
        log("masari.json updated")
    publish_then_push()
    return 0


ANNOUNCE_SUB = {
    "exam": "صدرت المذكرة: سجّل الآن في منصة الوزارة قبل آخر أجل",
    "movement": "صدرت المذكرة: قدّم طلب المشاركة قبل آخر أجل",
}


def pin_announced(data: dict) -> None:
    """A memo published in the last 30 days goes to the top of «مواعيدي
    الإدارية» (newest first): it is what the teacher must do now."""
    dl = data.get("deadlines", [])
    def recent(d):
        a = d.get("announced")
        return bool(a) and (date.today() - date.fromisoformat(a)).days < 30
    new = sorted([d for d in dl if recent(d)], key=lambda d: d["announced"], reverse=True) + \
        [d for d in dl if not recent(d)]
    if [d.get("id") for d in new] != [d.get("id") for d in dl]:
        data["deadlines"] = new
        data["updated"] = date.today().isoformat()
        if not DRY:
            save(DATA, data)


def announce(data: dict, typ: str, it: dict) -> bool:
    """Registration opened (movement / exam): mark the deadline and notify."""
    kind = {"movement": "movement", "professional_exam": "exam"}.get(typ)
    if not kind:
        last = ANNOUNCED.get(typ)
        if last and (date.today() - date.fromisoformat(last)).days < 30:
            return False
        ANNOUNCED[typ] = date.today().isoformat()
        # v1.1.25: the memo also appears on top of «مواعيدي الإدارية» (and in
        # «مباريات التعليم» for students), with its link.
        did = f"{typ}_news"
        dl = data.setdefault("deadlines", [])
        d = next((x for x in dl if x.get("id") == did), None)
        if d is None:
            d = {"id": did, "kind": typ}
            dl.insert(0, d)
        d.update({
            "title": it["title"][:110],
            "sub": "صدر إعلان جديد: اقرأ الشروط والآجال في المذكرة",
            "label": "صدر الإعلان: " + datetime.now(timezone.utc).strftime("%d/%m/%Y"),
            "announced": date.today().isoformat(),
            "url": it["url"],
            "note": "تأكد دائماً من موقع الوزارة أو الأكاديمية.",
        })
        pin_announced(data)
        data["updated"] = date.today().isoformat()
        if not DRY:
            save(DATA, data)
        fcm_send(f"masari_{typ}", it["title"][:90],
                 "خبر جديد يخص مباراة تتابعها في «مساري المهني». تأكد من التفاصيل على موقع الوزارة.",
                 "masari")
        return False
    want = {"regional": "movement_regional", "local": "movement_local"}.get(
        scope_of(it["title"]) or "", "movement_2") if kind == "movement" else "exam"
    for d in data.get("deadlines", []):
        if d.get("kind") == kind and want in d.get("id", "") and d.get("url") != it["url"]:
            last = d.get("announced")
            if last and (date.today() - date.fromisoformat(last)).days < 30:
                return False  # already announced (same news on another site)
            d["announced"] = date.today().isoformat()
            d["label"] = "صدرت المذكرة: " + datetime.now(timezone.utc).strftime("%d/%m/%Y")
            d["url"] = it["url"]
            d.pop("date", None)
            d["sub"] = ANNOUNCE_SUB.get(kind, d.get("sub", ""))
            d["note"] = "اضغط «المذكرة الرسمية» لقراءة الشروط والآجال."
            pin_announced(data)
            fcm_send(f"masari_{typ}", it["title"][:90],
                     "افتح «مواعيدي الإدارية» في مساري المهني لترى التفاصيل والرابط.", "masari")
            return True
    return False


if __name__ == "__main__":
    sys.exit(main())
