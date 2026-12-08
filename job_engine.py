#!/usr/bin/env python3
"""Ethiopia Job Alert Engine (advanced).

Scrapes Ethiopian job boards, Telegram job channels, university and college
career pages IN PARALLEL, keeps relevant vacancies, reads deadlines (also in the
Ethiopian calendar), drops expired and duplicate jobs, opens each new job's page
for details, ranks the results and e-mails only what is NEW.

Environment variables for sending mail:
    ALERT_TO            recipient address (required)
    WEB3FORMS_KEY       key e-mailed to you by web3forms.com (free relay)
    GMAIL_USER / GMAIL_APP_PASSWORD   optional: send through Gmail instead

Usage:
    python job_engine.py                 # scrape, e-mail new jobs, save state
    python job_engine.py --dry-run       # scrape, write preview.html, send nothing
    python job_engine.py --check         # per-source health table
    python job_engine.py --test-email    # send a test e-mail
    python job_engine.py --baseline      # mark everything currently online as seen
"""
from __future__ import annotations

import argparse
import io
import json
import os
import re
import smtplib
import ssl
import sys
import threading
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, timedelta, timezone
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import parsedate_to_datetime
from html import escape, unescape
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import parse_qsl, quote, urlencode, urljoin, urlparse, urlunparse

import requests
import urllib3
import yaml
from bs4 import BeautifulSoup

ROOT = Path(__file__).resolve().parent
UA = "Mozilla/5.0 (compatible; JobAlertScraper/2.0)"
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)
CERT_WARNING = "site certificate not trusted - open with care"
GENERIC_LINK_TEXT = {
    "read more", "more", "apply", "apply now", "details", "view", "view details",
    "click here", "learn more", "see more", "continue reading", "view job",
}


class FetchError(Exception):
    pass


class NotModified(FetchError):
    """Server answered 304: the page has not changed since the last run."""


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def fromiso(s: str) -> datetime:
    d = datetime.fromisoformat(s)
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


# --------------------------------------------------------------------------- #
# Data model
# --------------------------------------------------------------------------- #
@dataclass
class Job:
    title: str
    url: str
    source: str
    snippet: str = ""
    date: Optional[datetime] = None
    it: bool = False
    priority: int = 1                 # 0 official university site, 1 job board, 2 telegram
    kind: str = "html"
    deadline: Optional[date] = None
    location: str = ""
    qualification: str = ""
    positions: str = ""
    score: float = 0.0
    also_on: list = field(default_factory=list)
    listed: bool = False              # found on a followed vacancy-listing page
    warn: str = ""                    # e.g. the site's security certificate is not trusted

    @property
    def key(self) -> str:
        return normalize_url(self.url)

    def to_dict(self) -> dict:
        d = asdict(self)
        d["date"] = self.date.isoformat() if self.date else None
        d["deadline"] = self.deadline.isoformat() if self.deadline else None
        return d

    @classmethod
    def from_dict(cls, d: dict) -> "Job":
        d = dict(d)
        d["date"] = fromiso(d["date"]) if d.get("date") else None
        d["deadline"] = date.fromisoformat(d["deadline"]) if d.get("deadline") else None
        return cls(**d)


# --------------------------------------------------------------------------- #
# HTTP: parallel-safe, polite per host, conditional requests, dead-host breaker
# --------------------------------------------------------------------------- #
class Fetcher:
    def __init__(self, timeout: int = 20, delay: float = 1.0, retries: int = 2, cache: Optional[dict] = None,
                 ssl_fallback: bool = True):
        self.timeout, self.delay, self.retries = timeout, delay, retries
        self.ssl_fallback = ssl_fallback
        self.insecure_hosts: set[str] = set()        # hosts reached only without certificate checks
        self.cache = cache if cache is not None else {}     # url -> {"etag":..., "lm":...}
        self.dead_hosts: dict[str, str] = {}
        self._lock = threading.Lock()
        self._host_locks: dict[str, threading.Lock] = {}
        self._next_ok: dict[str, float] = {}
        self._local = threading.local()

    def _session(self) -> requests.Session:
        if not hasattr(self._local, "s"):
            s = requests.Session()
            s.headers.update({"User-Agent": UA, "Accept-Language": "en,am;q=0.8"})
            self._local.s = s
        return self._local.s

    def _throttle(self, host: str) -> None:
        with self._lock:
            hl = self._host_locks.setdefault(host, threading.Lock())
        with hl:                                    # requests to one host start >= delay apart
            wait = self._next_ok.get(host, 0) - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            self._next_ok[host] = time.monotonic() + self.delay

    def _get(self, url: str, binary: bool, conditional: bool):
        host = urlparse(url).netloc
        with self._lock:
            dead = self.dead_hosts.get(host)
        if dead:
            raise FetchError(f"{url} -> skipped ({dead})")
        headers = {}
        known = self.cache.get(url) if conditional else None
        if known:
            if known.get("etag"):
                headers["If-None-Match"] = known["etag"]
            if known.get("lm"):
                headers["If-Modified-Since"] = known["lm"]
        last = "unknown error"
        for attempt in range(self.retries + 1):
            self._throttle(host)
            try:
                r = self._session().get(url, timeout=self.timeout, headers=headers,
                                        verify=host not in self.insecure_hosts)
                if r.status_code == 304:
                    raise NotModified(url)
                if r.status_code == 200:
                    if conditional and (r.headers.get("ETag") or r.headers.get("Last-Modified")):
                        self.cache[url] = {"etag": r.headers.get("ETag", ""), "lm": r.headers.get("Last-Modified", "")}
                    if binary:
                        return r.content
                    if not r.encoding or r.encoding.lower() == "iso-8859-1":
                        r.encoding = r.apparent_encoding or "utf-8"
                    return r.text
                last = f"HTTP {r.status_code}"
                if r.status_code in (400, 401, 403, 404, 410):
                    break
            except NotModified:
                raise
            except requests.exceptions.SSLError as exc:
                # broken/untrusted certificate (common on small university sites). We only READ public
                # pages and send no credentials, so retry once without verification and flag the jobs.
                if self.ssl_fallback and host not in self.insecure_hosts:
                    with self._lock:
                        self.insecure_hosts.add(host)
                    return self._get(url, binary, conditional)      # same request, no certificate check
                last = f"SSLError: {str(exc)[:100]}"
                with self._lock:
                    self.dead_hosts[host] = last
                break
            except (requests.ConnectionError, requests.Timeout) as exc:
                last = f"{type(exc).__name__}: {str(exc)[:100]}"
                with self._lock:
                    self.dead_hosts[host] = last
                break
            except requests.RequestException as exc:
                last = f"{type(exc).__name__}: {str(exc)[:100]}"
            time.sleep(2 * (attempt + 1))
        raise FetchError(f"{url} -> {last}")

    def __call__(self, url: str) -> str:
        return self._get(url, binary=False, conditional=True)

    def page(self, url: str) -> str:                # detail pages: always fetch fresh
        return self._get(url, binary=False, conditional=False)

    def bytes(self, url: str) -> bytes:
        return self._get(url, binary=True, conditional=False)


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #
def clean(text: str) -> str:
    return " ".join(unescape(text or "").split())


def strip_tags(html: str) -> str:
    return clean(BeautifulSoup(html or "", "html.parser").get_text(" "))


def normalize_url(url: str) -> str:
    p = urlparse(url.strip())
    q = [(k, v) for k, v in parse_qsl(p.query) if not k.lower().startswith(("utm_", "fbclid", "searchid"))]
    path = p.path.rstrip("/") or "/"
    return urlunparse((p.scheme.lower(), p.netloc.lower().removeprefix("www."), path, "", urlencode(q), ""))


def parse_date(value: str) -> Optional[datetime]:
    if not value:
        return None
    value = value.strip()
    try:
        d = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        try:
            d = parsedate_to_datetime(value)
        except (TypeError, ValueError):
            return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def origin(url: str) -> str:
    p = urlparse(url)
    return f"{p.scheme}://{p.netloc}"


# --------------------------------------------------------------------------- #
# Deadlines (Gregorian and Ethiopian calendar) and job details
# --------------------------------------------------------------------------- #
EN_MONTHS = {"jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
             "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12}
ET_MONTHS = {"meskerem": 1, "meskeram": 1, "tikimt": 2, "tikmt": 2, "hidar": 3, "hedar": 3,
             "tahsas": 4, "tahsass": 4, "tir": 5, "yekatit": 6, "megabit": 7, "miazia": 8,
             "miyazia": 8, "ginbot": 9, "sene": 10, "hamle": 11, "nehase": 12, "nehasse": 12,
             "pagume": 13,
             "መስከረም": 1, "ጥቅምት": 2, "ኅዳር": 3, "ህዳር": 3, "ኀዳር": 3, "ታኅሣሥ": 4, "ታህሳስ": 4,
             "ጥር": 5, "የካቲት": 6, "መጋቢት": 7, "ሚያዝያ": 8, "ግንቦት": 9, "ሰኔ": 10, "ሐምሌ": 11,
             "ሃምሌ": 11, "ነሐሴ": 12, "ነሀሴ": 12, "ጳጉሜ": 13, "ጳጉሜን": 13}
_EN = r"(Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|June?|July?|Aug(?:ust)?|Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)\.?"
_ET = "(" + "|".join(sorted(map(re.escape, ET_MONTHS), key=len, reverse=True)) + ")"
_NB, _NA = r"(?<![A-Za-z])", r"(?![A-Za-z])"
RE_EN1 = re.compile(_NB + _EN + _NA + r"\s*(\d{1,2})(?:st|nd|rd|th)?\s*,?\s+(\d{4})", re.I)
RE_EN2 = re.compile(r"(\d{1,2})(?:st|nd|rd|th)?[\s,/.-]+(?:of\s+)?" + _NB + _EN + _NA + r"[\s,.-]*(\d{4})", re.I)
RE_ET1 = re.compile(_NB + _ET + _NA + r"\s*(\d{1,2})(?:st|nd|rd|th)?\s*,?\s+(\d{4})", re.I)
RE_ET2 = re.compile(r"(\d{1,2})(?:st|nd|rd|th)?\s+(?:of\s+)?" + _NB + _ET + _NA + r"\s*,?\s*(\d{4})", re.I)
RE_ISO = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b")
RE_NUM = re.compile(r"\b(\d{1,2})[/.-](\d{1,2})[/.-](\d{4})\b")
RE_LABEL = re.compile(r"(?i)(deadline(?:\s+date)?|closing\s+date|closes?\s+on|apply\s+before|application\s+(?:deadline|period|date)|"
                      r"registration\s+(?:date|period)|on\s+or\s+before|no\s+later\s+than|last\s+date|submitted?\s+(?:by|before|until)|"
                      r"የማመልከቻ\s*ማብቂያ|ማብቂያ\s*ቀን)")
RE_REL = re.compile(r"(?i)within\s+(\d{1,2})\s+(consecutive\s+)?(working|calendar|business)?\s*days")
ETHIOPIAN_HINT = re.compile(r"(?i)\bE\.?C\.?\b|ዓ\.?ም")


def ethiopian_to_gregorian(y: int, m: int, d: int) -> date:
    jdn = (1723856 + 365) + 365 * (y - 1) + y // 4 + 30 * m + d - 31
    return date.fromordinal(jdn - 1721425)


def _safe(fn, *a) -> Optional[date]:
    try:
        r = fn(*a)
        return r if 2000 <= r.year <= 2100 else None
    except (ValueError, OverflowError):
        return None


def parse_dates(s: str) -> list[date]:
    out: list[date] = []
    eth = bool(ETHIOPIAN_HINT.search(s))
    for m in RE_EN1.finditer(s):
        out.append(_safe(date, int(m.group(3)), EN_MONTHS[m.group(1)[:3].lower()], int(m.group(2))))
    for m in RE_EN2.finditer(s):
        out.append(_safe(date, int(m.group(3)), EN_MONTHS[m.group(2)[:3].lower()], int(m.group(1))))
    for m in RE_ET1.finditer(s):
        out.append(_safe(ethiopian_to_gregorian, int(m.group(3)), ET_MONTHS[m.group(1).lower()], int(m.group(2))))
    for m in RE_ET2.finditer(s):
        out.append(_safe(ethiopian_to_gregorian, int(m.group(3)), ET_MONTHS[m.group(2).lower()], int(m.group(1))))
    for m in RE_ISO.finditer(s):
        out.append(_safe(date, int(m.group(1)), int(m.group(2)), int(m.group(3))))
    for m in RE_NUM.finditer(s):
        a, b, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
        day, mon = (a, b) if b <= 12 else (b, a)
        if eth and 2000 <= y <= 2030 and mon <= 13:
            out.append(_safe(ethiopian_to_gregorian, y, mon, day))
        else:
            out.append(_safe(date, y, mon, day))
    return sorted({d for d in out if d})


def extract_deadline(text: str, posted: Optional[datetime] = None) -> Optional[date]:
    """Deadline mentioned after a label like 'Deadline:'. None when absent or ambiguous
    (a page listing several jobs with different deadlines)."""
    text = text[:60000]
    found: set[date] = set()
    labels = list(RE_LABEL.finditer(text))
    for i, m in enumerate(labels):
        end = m.end() + 110
        if i + 1 < len(labels):
            end = min(end, labels[i + 1].start())      # a label's window stops at the next label
        ds = parse_dates(text[m.end(): end])
        if ds:
            found.add(max(ds))            # a range "May 26 - June 25" closes on the later date
    if len(found) == 1:
        return next(iter(found))
    if not found and posted:
        r = RE_REL.search(text)
        if r:
            n = int(r.group(1)) * (1.5 if (r.group(3) or "").lower() in ("working", "business") else 1)
            return (posted + timedelta(days=round(n))).date()
    return None


_LABELS = (r"experience|deadline|salary|location|place\s+of\s+work|duty\s+station|number|quantity|employment|"
           r"how\s+to\s+apply|requirements?|qualifications?|education|duties|responsibilit\w+|job\s+\w+|apply|gender|"
           r"age|terms|career\s+level|address|closing|registration|description|skills?")
_STOP = r"(?=\s+(?:" + _LABELS + r")\b[^:\n]{0,25}[:\-–]|\s*[|•\n]|$)"
RE_LOC = re.compile(r"(?i)(?:place\s+of\s+work|duty\s+station|work\s*place|location)\s*[:\-–]\s*(.{3,80}?)" + _STOP)
RE_QUAL = re.compile(r"(?i)(?:qualifications?|education(?:al)?(?:\s+level)?)\s*[:\-–]\s*(.{5,140}?)" + _STOP)
RE_POS = re.compile(r"(?i)(?:number\s+of\s+positions?|quantity|number\s+required|required\s+number|no\.?\s+of\s+positions?)\s*[:\-–]?\s*(\d{1,3})\b")


def apply_fields(job: Job, text: str) -> None:
    if not job.deadline:
        job.deadline = extract_deadline(text, job.date)
    for attr, rx in (("location", RE_LOC), ("qualification", RE_QUAL), ("positions", RE_POS)):
        if not getattr(job, attr):
            m = rx.search(text[:20000])
            if m:
                setattr(job, attr, clean(m.group(1)))


# --------------------------------------------------------------------------- #
# Filtering
# --------------------------------------------------------------------------- #
DEFAULT_SKIP_URL = (r"(/(?:category|categories|job-category|companies|company|resumes?|tags?|events?|gallery|videos?|"
                    r"downloads?|about|contact|login|register|cpd|staff|people|profile)(?:/|$|\.php)|google\.[a-z.]+/search|"
                    r"__trashed|/s/|\.(?:jpe?g|png|gif|css|js|zip)(?:\?|$))")
DEFAULT_GENERIC = ("vacancies vacancy announcement announcements job jobs career careers opportunities opportunity news events "
                   "event gallery videos video photos downloads download cpd program programs programme home about contact us page "
                   "more view all it and telecommunication telecom tech technology ict in ethiopia ethiopian for of the browse category "
                   "categories latest new current open list listing apply now click here read positions position recruitment hiring "
                   "join work with our team a an").split()
DEFAULT_EVIDENCE = r"vacanc|recruit|hiring|apply|deadline|position|announcement|career|job|ቅጥር|ክፍት"
LISTING_RE = re.compile(r"(?i)(vacanc|career|recruit|job|announcement|hiring)")


class Matcher:
    def __init__(self, cfg: dict):
        self.skip_url = re.compile(cfg.get("skip_url_pattern", DEFAULT_SKIP_URL), re.I)
        self.generic = {w.lower() for w in cfg.get("generic_words", DEFAULT_GENERIC)}
        self.evidence = re.compile(cfg.get("vacancy_evidence", DEFAULT_EVIDENCE), re.I)
        kw = cfg.get("keywords", [])
        self.keywords = re.compile(r"(?i)(?<![a-z])(?:" + "|".join(kw) + r")(?![a-z])") if kw else None
        cs = cfg.get("case_sensitive_keywords", [])
        self.cs = re.compile(r"(?<![A-Za-z])(?:" + "|".join(re.escape(k) for k in cs) + r")(?![A-Za-z])") if cs else None
        ex = cfg.get("exclude", [])
        self.exclude = re.compile(r"(?i)\b(?:" + "|".join(ex) + r")\b") if ex else None
        jw = cfg.get("job_words", [])
        self.job_words = re.compile(r"(?i)(?:" + "|".join(jw) + r")") if jw else None
        aw = cfg.get("academic_job_words", [])
        self.academic_words = re.compile(r"(?i)(?:" + "|".join(aw) + r")") if aw else None
        self.max_age = timedelta(days=cfg.get("max_age_days", 30))

    def is_it(self, text: str) -> bool:
        return bool((self.keywords and self.keywords.search(text)) or (self.cs and self.cs.search(text)))

    def is_generic(self, title: str) -> bool:
        """Menu/category titles such as 'Vacancies', 'IT and Telecommunication', 'Downloads'."""
        toks = re.findall(r"[^\W_]+", title.lower())
        return bool(toks) and all(t in self.generic or t.isdigit() for t in toks)

    def accept(self, job: Job, src: dict) -> bool:
        if self.skip_url.search(job.url) or self.is_generic(job.title):
            return False
        if re.search(r"(?i)\.(jpe?g|png|gif|webp)\s*$", job.title):
            return False
        years = [int(y) for y in re.findall(r"\b(20\d\d)\b", job.title)]
        if years and max(years) < date.today().year - 1:        # e.g. "Vacancy 2022.pdf"
            return False
        all_jobs = bool(src.get("all_jobs"))          # university/college mode: every kind of vacancy
        text = job.title if src.get("match_in") == "title" else f"{job.title} {job.snippet}"
        if not all_jobs and not self.is_it(text):
            return False
        if self.exclude and self.exclude.search(job.title):
            return False
        if all_jobs:
            if self.academic_words and not self.academic_words.search(job.title):
                return False
            # must look like a vacancy: evidence in text/URL, or (from a vacancy listing page) a
            # descriptive role title; one- or two-word titles ("Registrar Office") are departments
            if not (self.evidence.search(f"{job.title} {job.snippet} {job.url}")
                    or (job.listed and len(job.title.split()) >= 3)):
                return False
        elif src.get("require_job_word") and self.job_words and not self.job_words.search(f"{job.title} {job.snippet}"):
            return False
        if job.date and now_utc() - job.date > self.max_age:
            return False
        return True


# --------------------------------------------------------------------------- #
# Parsers (each returns a list[Job])
# --------------------------------------------------------------------------- #
def parse_html_links(html: str, base: str, source: str) -> list[Job]:
    soup = BeautifulSoup(html, "html.parser")
    for t in soup(["script", "style", "noscript", "nav", "footer"]):
        t.decompose()
    jobs, seen = [], set()
    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        if href.startswith(("#", "mailto:", "javascript:", "tel:")):
            continue
        url = urljoin(base, href)
        if url in seen:
            continue
        title = clean(a.get_text(" ")) or clean(a.get("title", ""))
        block = a.find_parent(["article", "li", "tr", "div", "p"])
        ctx = clean(block.get_text(" ")) if block else ""
        if len(ctx) > 600:
            ctx = ""
        if title.lower() in GENERIC_LINK_TEXT or len(title) < 8:
            heading = block.find(["h1", "h2", "h3", "h4", "h5"]) if block else None
            title = clean(heading.get_text(" ")) if heading else (ctx[:140] if ctx else "")
        if len(title) < 8:
            continue
        seen.add(url)
        date_ = None
        if block:
            t = block.find("time", attrs={"datetime": True})
            date_ = parse_date(t["datetime"]) if t else None
        jobs.append(Job(title[:200], url, source, ctx[:400], date_))
    return jobs


def parse_telegram(html: str, base: str, source: str) -> list[Job]:
    soup = BeautifulSoup(html, "html.parser")
    jobs = []
    for msg in soup.select("div.tgme_widget_message[data-post]"):
        body = msg.select_one(".tgme_widget_message_text")
        if not body:
            continue
        text = clean(body.get_text(" "))
        if not text:
            continue
        url = "https://t.me/" + msg["data-post"]
        t = msg.select_one("a.tgme_widget_message_date time[datetime]")
        date_ = parse_date(t["datetime"]) if t else None
        ext = next((a["href"] for a in body.find_all("a", href=True) if "t.me" not in a["href"]), "")
        snippet = text[:500] + (f"  [apply/info: {ext}]" if ext else "")
        jobs.append(Job(text[:140], url, source, snippet, date_, kind="telegram"))
    return jobs


def parse_rss(xml_text: str, source: str) -> list[Job]:
    root = ET.fromstring(xml_text.encode("utf-8") if isinstance(xml_text, str) else xml_text)
    jobs = []
    for item in root.iter("item"):
        title = clean(item.findtext("title", ""))
        link = clean(item.findtext("link", ""))
        if not title or not link:
            continue
        desc = strip_tags(item.findtext("description", ""))
        jobs.append(Job(title, link, source, desc[:400], parse_date(item.findtext("pubDate", ""))))
    ns = "{http://www.w3.org/2005/Atom}"
    for entry in root.iter(f"{ns}entry"):
        link_el = entry.find(f"{ns}link")
        title = clean(entry.findtext(f"{ns}title", ""))
        if link_el is None or not title:
            continue
        jobs.append(Job(title, link_el.get("href", ""), source,
                        strip_tags(entry.findtext(f"{ns}summary", ""))[:400],
                        parse_date(entry.findtext(f"{ns}updated", ""))))
    return jobs


def parse_wp_json(text: str, source: str) -> list[Job]:
    data = json.loads(text)
    if not isinstance(data, list):
        raise ValueError("not a WordPress post list")
    jobs = []
    for p in data:
        title = strip_tags((p.get("title") or {}).get("rendered", ""))
        link = p.get("link", "")
        if not (title and link):
            continue
        gmt = p.get("date_gmt")
        date_ = parse_date(gmt + "+00:00") if gmt else parse_date(p.get("date", ""))
        jobs.append(Job(title, link, source, strip_tags((p.get("excerpt") or {}).get("rendered", ""))[:400], date_))
    return jobs


# --------------------------------------------------------------------------- #
# Source memory / health
# --------------------------------------------------------------------------- #
def should_skip(mem: dict, now: datetime) -> bool:
    """A source dead for over 7 days is retried only once a day."""
    fs = mem.get("fail_since")
    if not fs or now - fromiso(fs) <= timedelta(days=7):
        return False
    nr = mem.get("next_retry")
    return bool(nr and now < fromiso(nr))


def update_health(mem: dict, reachable: bool, scanned: int, now: datetime, skipped: bool) -> None:
    mem.setdefault("first_seen", now.isoformat())
    if skipped:
        return
    if reachable:
        mem["last_ok"] = now.isoformat()
        mem.pop("fail_since", None)
        mem.pop("next_retry", None)
        if scanned > 0:
            mem["last_items"] = now.isoformat()
    else:
        mem.setdefault("fail_since", now.isoformat())
        mem["next_retry"] = (now + timedelta(hours=22)).isoformat()


def attention(health: dict, names: list[str], now: datetime) -> list[str]:
    notes = []
    for n in names:
        mem = health.get(n, {})
        fs = mem.get("fail_since")
        if fs and now - fromiso(fs) > timedelta(days=5):
            notes.append(f"{n}: unreachable since {fs[:10]} - check the address in sources.yaml")
        elif mem.get("last_ok"):
            li = fromiso(mem.get("last_items") or mem.get("first_seen"))
            if now - li > timedelta(days=14):
                notes.append(f"{n}: reachable but no links found for 14+ days - use its real vacancy page")
    return notes


def probe_allowed(mem: dict, key: str, now: datetime) -> bool:
    su = mem.get("probes", {}).get(key, {}).get("skip_until")
    return not (su and now < fromiso(su))


def probe_record(mem: dict, key: str, ok: bool, now: datetime) -> None:
    p = mem.setdefault("probes", {}).setdefault(key, {"fails": 0})
    if ok:
        p["fails"] = 0
        p.pop("skip_until", None)
    else:
        p["fails"] += 1
        if p["fails"] >= 3:                        # stop probing for a week
            p["skip_until"] = (now + timedelta(days=7)).isoformat()


# --------------------------------------------------------------------------- #
# Per-source scraping
# --------------------------------------------------------------------------- #
def expand_urls(src: dict, defaults: dict) -> list[str]:
    urls = list(src.get("urls", []))
    terms = src.get("search_terms", defaults.get("search_terms", []))
    for tpl in src.get("search_urls", []):
        urls.extend(tpl.replace("{q}", quote(t)) for t in terms)
    out = []
    for u in urls:
        if "{page}" in u:
            out.extend(u.replace("{page}", str(n)) for n in range(1, int(src.get("pages", 2)) + 1))
        else:
            out.append(u)
    return list(dict.fromkeys(out))


def scrape_source(src: dict, fetch: Callable[[str], str], defaults: dict,
                  mem: Optional[dict] = None, matcher: Optional["Matcher"] = None
                  ) -> tuple[list[Job], bool, list[str], int]:
    """Returns (raw_items, reachable, errors, unchanged_pages)."""
    matcher = matcher or Matcher({})
    name, kind = src["name"], src.get("type", "auto")
    mem = mem if mem is not None else {}
    now = now_utc()
    urls = expand_urls(src, defaults)
    items: list[Job] = []
    errors: list[str] = []
    state = {"reachable": False, "unchanged": 0}

    def run(url: str, parser: Callable[[str], list[Job]], speculative: bool = False) -> str:
        try:
            got = parser(fetch(url))
            state["reachable"] = True
            items.extend(got)
            return "ok" if got else "empty"
        except NotModified:
            state["reachable"] = True
            state["unchanged"] += 1
            return "unchanged"
        except Exception as exc:
            if not speculative:
                errors.append(str(exc)[:200])
            return "fail"

    if kind == "telegram":
        for u in urls:
            run(u, lambda h, u=u: parse_telegram(h, u, name))
    elif kind == "rss":
        for u in urls:
            run(u, lambda h: parse_rss(h, name))
    elif kind == "html":
        for u in urls:
            run(u, lambda h, u=u: parse_html_links(h, u, name))
    else:  # auto: WordPress API + RSS probes (remembered), then HTML link scan
        base = origin(urls[0])
        probes = (("wp", f"{base}/wp-json/wp/v2/posts?per_page=100&_fields=link,title,date_gmt,excerpt",
                   lambda h: parse_wp_json(h, name)),
                  ("feed", f"{base}/feed/", lambda h: parse_rss(h, name)))
        for key, url, parser in probes:
            if probe_allowed(mem, key, now):
                status = run(url, parser, speculative=True)
                probe_record(mem, key, status in ("ok", "unchanged"), now)
        for u in urls:
            run(u, lambda h, u=u: parse_html_links(h, u, name))

    # follow generic "Vacancies" / "Announcements" links on university pages to read the real listings
    if kind != "telegram" and src.get("follow_listings", bool(src.get("all_jobs"))):
        host = urlparse(urls[0]).netloc.removeprefix("www.")
        done = {normalize_url(u) for u in urls}
        cands = []
        for j in list(items):
            if (normalize_url(j.url) not in done and urlparse(j.url).netloc.removeprefix("www.") == host
                    and LISTING_RE.search(urlparse(j.url).path) and matcher.is_generic(j.title)
                    and not matcher.skip_url.search(j.url)):
                done.add(normalize_url(j.url))
                cands.append(j.url)
        for u in cands[:int(src.get("max_listing_pages", 3))]:
            start = len(items)
            run(u, lambda h, u=u: parse_html_links(h, u, name))
            for x in items[start:]:
                x.listed = True

    uniq: dict[str, Job] = {}
    for j in items:
        if j.key in uniq:
            uniq[j.key].listed = uniq[j.key].listed or j.listed
        else:
            uniq[j.key] = j
    return list(uniq.values()), state["reachable"], errors, state["unchanged"]


def collect(cfg: dict, fetch: Callable[[str], str], state: Optional[dict] = None) -> tuple[list[Job], list[dict]]:
    matcher = Matcher(cfg)
    defaults = cfg.get("defaults", {})
    health = state.setdefault("health", {}) if state is not None else {}
    sources = [s for s in cfg["sources"] if not s.get("disabled")]
    now = now_utc()
    today = date.today()

    def work(src: dict):
        mem = health.setdefault(src["name"], {})
        if should_skip(mem, now):
            return src, [], False, ["skipped: dead for 7+ days, retried once a day"], 0, True
        return (src, *scrape_source(src, fetch, defaults, mem, matcher), False)

    with ThreadPoolExecutor(max_workers=int(defaults.get("workers", 8))) as ex:
        results = list(ex.map(work, sources))

    all_jobs: dict[str, Job] = {}
    report = []
    insecure = getattr(fetch, "insecure_hosts", set())
    for src, raw, reachable, errors, unchanged, skipped in results:
        prio = src.get("priority", 0 if src.get("all_jobs") else (2 if src.get("type") == "telegram" else 1))
        matched, expired = [], 0
        for j in raw:
            if not matcher.accept(j, src):
                continue
            j.priority = prio
            if urlparse(j.url).netloc in insecure:
                j.warn = CERT_WARNING
            j.it = matcher.is_it(f"{j.title} {j.snippet}")
            apply_fields(j, f"{j.title}. {j.snippet}")
            if j.deadline and j.deadline < today:
                expired += 1
                continue
            matched.append(j)
        for j in matched:
            all_jobs.setdefault(j.key, j)
        update_health(health.setdefault(src["name"], {}), reachable, len(raw), now, skipped)
        report.append({"name": src["name"], "reachable": reachable or skipped, "scanned": len(raw),
                       "matched": len(matched), "expired": expired, "unchanged": unchanged,
                       "skipped": skipped, "errors": errors})
    return list(all_jobs.values()), report


# --------------------------------------------------------------------------- #
# Detail pages, duplicates, ranking
# --------------------------------------------------------------------------- #
def page_text(url: str, fetch) -> str:
    if url.lower().split("?")[0].endswith(".pdf"):
        getter = getattr(fetch, "bytes", None)
        if not getter:
            raise FetchError("pdf not supported by this fetcher")
        try:
            from pypdf import PdfReader
        except ImportError:
            raise FetchError("pypdf not installed")
        reader = PdfReader(io.BytesIO(getter(url)))
        return "\n".join((p.extract_text() or "") for p in reader.pages[:6])
    html = getattr(fetch, "page", fetch)(url)
    soup = BeautifulSoup(html, "html.parser")
    for t in soup(["script", "style", "noscript", "nav", "footer", "header"]):
        t.decompose()
    main = soup.find("article") or soup.find("main") or soup.body or soup
    return main.get_text("\n", strip=True)


def enrich(jobs: list[Job], fetch, cfg: dict) -> None:
    """Open each new job's page (not Telegram posts) for deadline, location, qualification."""
    defaults = cfg.get("defaults", {})
    cap = int(defaults.get("max_detail_fetches", 60))
    skip_src = {s["name"] for s in cfg["sources"] if s.get("detail") is False}
    targets = [j for j in jobs if j.kind != "telegram" and j.source not in skip_src][:cap]

    def filename_title(j: Job) -> bool:
        return bool(re.search(r"(?i)\.(pdf|docx?)\s*$|_", j.title))

    def work(j: Job):
        is_file = filename_title(j)
        try:
            text = page_text(j.url, fetch)
        except Exception:
            if is_file:
                j.title = f"{j.source}: {j.title}"
            return
        if is_file:                                  # "Vacancy.pdf" -> "<University>: first words of the notice"
            first = " ".join(clean(text).split()[:18])
            j.title = f"{j.source}: {first or j.title}"[:200]
        apply_fields(j, text)
        if len(j.snippet) < 40:
            j.snippet = clean(text)[:300]

    with ThreadPoolExecutor(max_workers=int(defaults.get("detail_workers", 6))) as ex:
        list(ex.map(work, targets))


def _tokens(job: Job) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9ሀ-፿]{3,}", f"{job.title} {job.snippet[:300]}".lower())}


def _jaccard(a: set, b: set) -> float:
    return len(a & b) / len(a | b) if a and b else 0.0


def dedupe(jobs: list[Job], threshold: float = 0.6) -> tuple[list[Job], list[Job]]:
    """Merge the same vacancy posted on several sites. Official/earlier-priority source wins."""
    kept: list[tuple[Job, set]] = []
    dropped: list[Job] = []
    for j in sorted(jobs, key=lambda x: x.priority):
        t = _tokens(j)
        for k, kt in kept:
            if k.source != j.source and _jaccard(t, kt) >= threshold:
                if j.source not in k.also_on:
                    k.also_on.append(j.source)
                dropped.append(j)
                break
        else:
            kept.append((j, t))
    return [k for k, _ in kept], dropped


def score_jobs(jobs: list[Job], cfg: dict) -> None:
    r = cfg.get("ranking", {})
    pats = [(re.compile(p["pattern"], re.I), p.get("points", 1)) for p in r.get("patterns", [])]
    today = date.today()
    for j in jobs:
        text = f"{j.title} {j.snippet} {j.location}"
        s = float(r.get("it_bonus", 0)) if j.it else 0.0
        s += sum(pts for rx, pts in pats if rx.search(text))
        if j.deadline and 0 <= (j.deadline - today).days <= int(r.get("deadline_soon_days", 7)):
            s += float(r.get("deadline_soon_bonus", 0))
        if j.date and now_utc() - j.date <= timedelta(days=int(r.get("recent_days", 2))):
            s += float(r.get("recent_bonus", 0))
        j.score = s


def rank_key(j: Job):
    floor = datetime.min.replace(tzinfo=timezone.utc)
    return (-j.score, not j.it, j.priority, -(j.date or floor).timestamp())


# --------------------------------------------------------------------------- #
# State (seen jobs, pending e-mails, health, HTTP validators, recent fingerprints)
# --------------------------------------------------------------------------- #
def load_state(path: Path) -> dict:
    state = {}
    if path.exists():
        try:
            state = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            state = {}
    for k, v in (("seen", {}), ("health", {}), ("http_cache", {}), ("pending", []), ("recent", [])):
        state.setdefault(k, v)
    return state


def save_state(path: Path, state: dict) -> None:
    cutoff = (now_utc() - timedelta(days=400)).isoformat()
    state["seen"] = {k: v for k, v in state["seen"].items() if v.get("first_seen", cutoff) >= cutoff}
    rc = (now_utc() - timedelta(days=21)).isoformat()
    state["recent"] = [r for r in state["recent"] if r["d"] >= rc][-3000:]
    state["http_cache"] = dict(list(state["http_cache"].items())[-1500:])
    ac = (now_utc() - timedelta(days=90)).isoformat()
    state["archive"] = [r for r in state.get("archive", []) if r.get("sent", ac) >= ac][-800:]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(state, indent=1, ensure_ascii=False, sort_keys=True), encoding="utf-8")


def split_new(jobs: list[Job], state: dict) -> list[Job]:
    return [j for j in jobs if j.key not in state["seen"]]


def mark_seen(jobs: list[Job], state: dict) -> None:
    now = now_utc().isoformat()
    for j in jobs:
        state["seen"][j.key] = {"title": j.title[:120], "url": j.url, "first_seen": now}
        state["recent"].append({"t": " ".join(sorted(_tokens(j)))[:600], "d": now})


def seen_recently(job: Job, state: dict, threshold: float = 0.75) -> bool:
    t = _tokens(job)
    return any(_jaccard(t, set(r["t"].split())) >= threshold for r in state["recent"])


# --------------------------------------------------------------------------- #
# Public job page (docs/index.html) built from the archive of e-mailed jobs
# --------------------------------------------------------------------------- #
def archive_entry(j: Job, sent: str) -> dict:
    return {"title": j.title, "url": j.url, "source": j.source, "snippet": j.snippet[:300],
            "date": j.date.isoformat() if j.date else None, "it": j.it,
            "deadline": j.deadline.isoformat() if j.deadline else None, "location": j.location,
            "qualification": j.qualification, "positions": j.positions, "score": j.score,
            "also_on": j.also_on, "warn": j.warn, "sent": sent}


def backfill_archive(state: dict, cfg: dict) -> list[dict]:
    """First build: turn earlier 'seen' entries (title + link only) into archive entries,
    dropping menu/category junk with the current filters."""
    m = Matcher(cfg)
    out = []
    for v in state["seen"].values():
        host = urlparse(v["url"]).netloc.removeprefix("www.")
        j = Job(v["title"], v["url"], host)
        if "t.me" in v["url"] or m.accept(j, {"all_jobs": host.endswith(".edu.et")}):
            j.it = m.is_it(j.title)
            out.append(archive_entry(j, v.get("first_seen", now_utc().isoformat())))
    return out


PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Ethiopia Job Alerts</title>
<style>
:root{--bg:#f6f7f9;--card:#fff;--ink:#1c2430;--mute:#5d6b7c;--line:#dde2e8;--accent:#1a73e8}
@media(prefers-color-scheme:dark){:root{--bg:#12161c;--card:#1a2029;--ink:#e6eaf0;--mute:#9aa7b6;--line:#2b3441;--accent:#6ea8fe}}
*{box-sizing:border-box}body{margin:0;font:15px/1.45 system-ui,Segoe UI,Arial,sans-serif;background:var(--bg);color:var(--ink)}
header{padding:20px 16px 8px;max-width:900px;margin:auto}h1{margin:0 0 4px;font-size:22px}
.sub{color:var(--mute);font-size:13px}
.bar{max-width:900px;margin:8px auto;padding:0 16px;display:flex;flex-wrap:wrap;gap:8px;align-items:center}
input[type=search],select{padding:8px 10px;border:1px solid var(--line);border-radius:8px;background:var(--card);color:var(--ink);font:inherit}
input[type=search]{flex:1 1 220px}label{font-size:13px;color:var(--mute);display:flex;gap:4px;align-items:center}
main{max-width:900px;margin:auto;padding:8px 16px 40px}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:12px 14px;margin:10px 0}
.card a.t{font-weight:600;color:var(--accent);text-decoration:none;font-size:16px}.card a.t:hover{text-decoration:underline}
.meta{color:var(--mute);font-size:12.5px;margin-top:4px}.det{font-size:13.5px;margin-top:6px}
.b{display:inline-block;border-radius:4px;padding:1px 7px;font-size:11px;margin-right:6px;color:#fff;background:#6b7a8c}
.b.it{background:#1a73e8}.b.soon{background:#d93025}.b.exp{background:#999}
#count{max-width:900px;margin:0 auto;padding:0 16px;color:var(--mute);font-size:13px}
</style></head><body>
<header><h1>Ethiopia Job Alerts</h1><div class="sub" id="upd"></div></header>
<div class="bar"><input type="search" id="q" placeholder="Search title, university, location...">
<select id="src"><option value="">All sources</option></select>
<select id="sort"><option value="new">Newest first</option><option value="score">Best match</option><option value="deadline">Closing soonest</option></select>
<label><input type="checkbox" id="it"> IT only</label><label><input type="checkbox" id="exp"> show expired</label></div>
<div id="count"></div><main id="list"></main>
<script>
const JOBS = __DATA__;
const $ = id => document.getElementById(id);
const today = new Date(); today.setHours(0,0,0,0);
const left = d => d ? Math.round((new Date(d + "T00:00:00") - today) / 86400000) : null;
const SOURCES = __SOURCES__;
const counts = {}; JOBS.forEach(j => counts[j.source] = (counts[j.source] || 0) + 1);
const known = new Set(SOURCES.map(s => s.name));
const extra = Object.keys(counts).filter(n => !known.has(n)).sort().map(n => ({name: n, group: "Other", down: false}));
const groups = {};
[...SOURCES, ...extra].forEach(s => (groups[s.group] = groups[s.group] || []).push(s));
Object.entries(groups).forEach(([g, items]) => {
  const og = document.createElement("optgroup"); og.label = g;
  items.forEach(s => { const o = document.createElement("option"); o.value = s.name;
    o.textContent = s.name + " (" + (counts[s.name] || 0) + ")" + (s.down ? " - site unreachable" : ""); og.appendChild(o); });
  $("src").appendChild(og);
});
$("upd").textContent = JOBS.length ? "Last job added " + JOBS.reduce((m, j) => j.sent > m ? j.sent : m, "").slice(0, 10) + " - updated automatically every few hours" : "No jobs yet - the first results appear after the next run";
function el(tag, cls, text) { const e = document.createElement(tag); if (cls) e.className = cls; if (text) e.textContent = text; return e; }
function render() {
  const q = $("q").value.toLowerCase().trim(), it = $("it").checked, ex = $("exp").checked, sr = $("src").value, so = $("sort").value;
  let rows = JOBS.filter(j => {
    const dl = left(j.deadline);
    if (it && !j.it) return false; if (sr && j.source !== sr) return false; if (!ex && dl !== null && dl < 0) return false;
    return !q || [j.title, j.snippet, j.location, j.qualification, j.source].join(" ").toLowerCase().includes(q);
  });
  rows.sort((a, b) => so === "score" ? (b.score - a.score) || (b.sent > a.sent ? 1 : -1)
    : so === "deadline" ? ((left(a.deadline) ?? 9999) - (left(b.deadline) ?? 9999))
    : (b.sent > a.sent ? 1 : -1));
  $("count").textContent = rows.length + " job" + (rows.length === 1 ? "" : "s");
  const list = $("list"); list.replaceChildren();
  rows.forEach(j => {
    const c = el("div", "card"), a = el("a", "t", j.title); a.href = j.url; a.target = "_blank"; a.rel = "noopener";
    c.appendChild(a);
    const m = el("div", "meta"); if (j.it) m.appendChild(el("span", "b it", "IT"));
    const dl = left(j.deadline);
    if (dl !== null) m.appendChild(el("span", "b " + (dl < 0 ? "exp" : dl <= 7 ? "soon" : ""), dl < 0 ? "closed" : dl === 0 ? "closes today" : dl + " days left"));
    if (j.warn) m.appendChild(el("span", "b soon", "certificate warning"));
    m.appendChild(document.createTextNode(j.source + (j.sent ? " - added " + j.sent.slice(0, 10) : ""))); c.appendChild(m);
    const bits = [j.deadline && "Deadline " + j.deadline, j.location && "Location: " + j.location, j.positions && "Positions: " + j.positions,
      j.qualification && "Qualification: " + j.qualification, j.also_on.length && "Also on: " + j.also_on.join(", ")].filter(Boolean);
    if (bits.length) c.appendChild(el("div", "det", bits.join(" | ")));
    else if (j.snippet) c.appendChild(el("div", "det", j.snippet.slice(0, 220)));
    list.appendChild(c);
  });
}
["q", "src", "sort", "it", "exp"].forEach(i => $(i).addEventListener("input", render)); render();
</script></body></html>"""


def source_lookup(cfg: dict) -> dict:
    """Map website host / Telegram channel -> the source's configured name."""
    m: dict = {}
    for s in cfg.get("sources", []):
        for u in list(s.get("urls", [])) + [t.split("{q}")[0] for t in s.get("search_urls", [])]:
            p = urlparse(u)
            host = p.netloc.removeprefix("www.")
            if host == "t.me":
                parts = [x for x in p.path.split("/") if x]
                if len(parts) >= 2 and parts[0] == "s":
                    m[("tg", parts[1].lower())] = s["name"]
            else:
                m.setdefault(("host", host), s["name"])
    return m


def resolve_source(entry: dict, lookup: dict, names: set) -> str:
    if entry.get("source") in names:
        return entry["source"]
    p = urlparse(entry["url"])
    host = p.netloc.removeprefix("www.")
    if host == "t.me":
        parts = [x for x in p.path.split("/") if x]
        return lookup.get(("tg", parts[0].lower()), entry.get("source", host)) if parts else entry.get("source", host)
    return lookup.get(("host", host), entry.get("source", host))


def site_sources(state: dict, cfg: dict) -> list[dict]:
    health = state.get("health", {})
    out = []
    for s in cfg.get("sources", []):
        if s.get("disabled"):
            continue
        group = ("Universities & colleges" if s.get("all_jobs")
                 else "Telegram channels" if s.get("type") == "telegram" else "Job boards")
        out.append({"name": s["name"], "group": group, "down": bool(health.get(s["name"], {}).get("fail_since"))})
    return out


def build_site(state: dict, out_dir: Path, cfg: Optional[dict] = None) -> int:
    out_dir.mkdir(parents=True, exist_ok=True)
    jobs = sorted((dict(r) for r in state.get("archive", [])), key=lambda r: r.get("sent", ""), reverse=True)
    sources: list[dict] = []
    if cfg:
        sources = site_sources(state, cfg)
        lookup, names = source_lookup(cfg), {x["name"] for x in sources}
        for r in jobs:
            r["source"] = resolve_source(r, lookup, names)
    esc = lambda o: json.dumps(o, ensure_ascii=False).replace("</", "<\\/")
    html = PAGE.replace("__DATA__", esc(jobs)).replace("__SOURCES__", esc(sources))
    (out_dir / "index.html").write_text(html, encoding="utf-8")
    (out_dir / "jobs.json").write_text(json.dumps(jobs, indent=1, ensure_ascii=False), encoding="utf-8")
    (out_dir / ".nojekyll").write_text("", encoding="utf-8")
    return len(jobs)


# --------------------------------------------------------------------------- #
# E-mail
# --------------------------------------------------------------------------- #
def _detail_line(j: Job) -> str:
    bits = []
    if j.deadline:
        days = (j.deadline - date.today()).days
        bits.append(f"Deadline {j.deadline:%d %b %Y} ({'today' if days == 0 else f'{days} days left'})")
    if j.location:
        bits.append(f"Location: {j.location}")
    if j.positions:
        bits.append(f"Positions: {j.positions}")
    if j.qualification:
        bits.append(f"Qualification: {j.qualification}")
    if j.also_on:
        bits.append("Also on: " + ", ".join(j.also_on))
    if j.warn:
        bits.append("WARNING: " + j.warn)
    return " | ".join(bits)


def render_email(new_jobs: list[Job], report: list[dict], notes: Optional[list[str]] = None) -> tuple[str, str, str]:
    today = datetime.now().strftime("%Y-%m-%d")
    n_it = sum(j.it for j in new_jobs)
    subject = f"{len(new_jobs)} new job{'s' if len(new_jobs) != 1 else ''} in Ethiopia ({n_it} IT) - {today}"
    by_source: dict[str, list[Job]] = {}
    for j in sorted(new_jobs, key=rank_key):
        by_source.setdefault(j.source, []).append(j)
    broken = [r["name"] for r in report if not r["reachable"]]

    html = [f"<div style='font-family:Arial,sans-serif;max-width:720px'><h2>{escape(subject)}</h2>"]
    text = [subject, "=" * len(subject), ""]
    for source, jobs in by_source.items():
        html.append(f"<h3 style='border-bottom:1px solid #ccc;padding-bottom:4px'>{escape(source)} ({len(jobs)})</h3>"
                    "<ul style='padding-left:18px'>")
        text.append(f"## {source} ({len(jobs)})")
        for j in jobs:
            d = f" &middot; {j.date:%d %b %Y}" if j.date else ""
            tag = "<span style='background:#1a73e8;color:#fff;padding:1px 6px;border-radius:3px;font-size:11px'>IT</span> " if j.it else ""
            detail = _detail_line(j)
            snip = "" if detail else ((escape(j.snippet[:220]) + ("..." if len(j.snippet) > 220 else "")) if j.snippet else "")
            html.append(f"<li style='margin-bottom:10px'>{tag}<a href='{escape(j.url)}'><b>{escape(j.title)}</b></a>{d}"
                        f"<div style='color:#555;font-size:13px'>{escape(detail) or snip}</div></li>")
            text += [f"- {'[IT] ' if j.it else ''}{j.title}", f"  {j.url}"]
            if detail:
                text.append(f"  {detail}")
        html.append("</ul>")
        text.append("")
    foot = []
    if notes:
        foot.append("Needs attention: " + " ; ".join(notes))
    if broken:
        foot.append(f"Sources not reachable this run: {', '.join(broken)}")
    for f in foot:
        html.append(f"<p style='color:#a33;font-size:12px'>{escape(f)}</p>")
        text.append(f)
    html.append("</div>")
    return subject, "\n".join(html), "\n".join(text)


def send_via_formsubmit(subject: str, text: str, to_addr: str) -> None:
    """No-account relay: the first message makes the service e-mail an activation link."""
    r = requests.post(
        f"https://formsubmit.co/ajax/{to_addr}",
        json={"_subject": subject, "_captcha": "false", "_template": "box",
              "jobs": text[:20000], "source": "Ethiopia job alerts"},
        headers={"Accept": "application/json", "User-Agent": UA}, timeout=30)
    try:
        data = r.json()
    except ValueError:
        data = {}
    if r.status_code != 200 or str(data.get("success", "")).lower() != "true":
        raise RuntimeError(f"FormSubmit refused the message (HTTP {r.status_code}): {str(data or r.text)[:200]}")
    print(f"FormSubmit: {data.get('message', 'accepted')}")


def send_via_web3forms(subject: str, text: str, to_addr: str) -> None:
    """Needs WEB3FORMS_KEY: type your address on web3forms.com and the key is e-mailed to you."""
    key = os.environ.get("WEB3FORMS_KEY", "").strip()
    if not key:
        raise RuntimeError("WEB3FORMS_KEY not set")
    r = requests.post("https://api.web3forms.com/submit", timeout=30,
                      json={"access_key": key, "subject": subject, "from_name": "Ethiopia job alerts",
                            "message": text[:20000]},
                      headers={"Accept": "application/json", "User-Agent": UA})
    try:
        data = r.json()
    except ValueError:
        data = {}
    if r.status_code != 200 or data.get("success") is not True:
        raise RuntimeError(f"HTTP {r.status_code}: {str(data or r.text)[:200]}")
    print("Web3Forms: accepted")


def send_via_relays(subject: str, text: str, to_addr: str) -> None:
    errors = []
    for name, fn in (("Web3Forms", send_via_web3forms), ("FormSubmit", send_via_formsubmit)):
        try:
            return fn(subject, text, to_addr)
        except Exception as exc:
            errors.append(f"{name}: {str(exc)[:160]}")
            print(f"Warning: {errors[-1]}", file=sys.stderr)
    raise RuntimeError("All e-mail routes failed. " + " | ".join(errors))


def send_email(subject: str, html: str, text: str, to_addr: str) -> None:
    """Gmail SMTP if GMAIL_USER and GMAIL_APP_PASSWORD are set, otherwise the free relays."""
    if not to_addr:
        raise RuntimeError("Set ALERT_TO to the address that should receive the alerts.")
    user = os.environ.get("GMAIL_USER")
    pwd = os.environ.get("GMAIL_APP_PASSWORD")
    if not (user and pwd):
        return send_via_relays(subject, text, to_addr)
    msg = MIMEMultipart("alternative")
    msg["Subject"], msg["From"], msg["To"] = subject, user, to_addr
    msg.attach(MIMEText(text, "plain", "utf-8"))
    msg.attach(MIMEText(html, "html", "utf-8"))
    with smtplib.SMTP_SSL("smtp.gmail.com", 465, context=ssl.create_default_context(), timeout=30) as s:
        s.login(user, pwd.replace(" ", ""))
        s.sendmail(user, [to_addr], msg.as_string())


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def main(argv=None, fetch: Optional[Callable[[str], str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--config", default=str(ROOT / "sources.yaml"))
    ap.add_argument("--state", default=str(ROOT / "state" / "seen.json"))
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--test-email", action="store_true")
    ap.add_argument("--baseline", action="store_true")
    ap.add_argument("--no-details", action="store_true", help="skip opening each job page")
    ap.add_argument("--build-site", action="store_true", help="rebuild docs/index.html from saved state and exit")
    args = ap.parse_args(argv)

    cfg = yaml.safe_load(Path(args.config).read_text(encoding="utf-8"))
    to_addr = os.environ.get("ALERT_TO", "")

    if args.test_email:
        send_email("Ethiopia job alerts - test", "<p>Alerts will arrive here.</p>", "Alerts will arrive here.", to_addr)
        print("Test e-mail sent.")
        return 0

    state_path = Path(args.state)
    state = load_state(state_path)
    if "archive" not in state:
        state["archive"] = backfill_archive(state, cfg)
    defaults = cfg.get("defaults", {})
    if args.build_site:
        save_state(state_path, state)
        print(f"Built docs/index.html with {build_site(state, ROOT / 'docs', cfg)} jobs.")
        return 0
    fetch = fetch or Fetcher(delay=defaults.get("delay_seconds", 1.0), cache=state["http_cache"],
                             ssl_fallback=defaults.get("ssl_fallback", True))
    started = time.monotonic()
    jobs, report = collect(cfg, fetch, state)
    names = [r["name"] for r in report]

    for r in report:
        if not r["reachable"] and not r["skipped"]:
            print(f"UNREACHABLE: {r['name']}: {(r['errors'] or ['no detail'])[0][:150]}")
    if getattr(fetch, "insecure_hosts", None):
        print("Reached without certificate check: " + ", ".join(sorted(fetch.insecure_hosts)))

    if args.check:
        print(f"{'SOURCE':42} {'OK':3} {'SCANNED':>7} {'MATCH':>6} {'EXPIRED':>7} {'304':>4}")
        for r in report:
            ok = "skp" if r["skipped"] else ("yes" if r["reachable"] else "NO")
            print(f"{r['name'][:42]:42} {ok:3} {r['scanned']:>7} {r['matched']:>6} {r['expired']:>7} {r['unchanged']:>4}")
            for e in r["errors"][:2]:
                print(f"    ! {e}")
        print(f"\n{sum(r['reachable'] for r in report)}/{len(report)} sources reachable, {len(jobs)} jobs found "
              f"in {time.monotonic() - started:.0f}s.")
        return 0

    if report and not any(r["reachable"] for r in report):
        print("ERROR: no source was reachable (network problem?).", file=sys.stderr)
        return 1

    if args.baseline:
        mark_seen(jobs, state)
        save_state(state_path, state)
        print(f"Baseline saved ({len(jobs)} jobs); no e-mail sent.")
        return 0

    # new = freshly found + anything a previous failed send left pending
    pending = [Job.from_dict(d) for d in state["pending"]]
    by_key = {j.key: j for j in pending}
    for j in jobs:
        by_key.setdefault(j.key, j)
    new_jobs = split_new(list(by_key.values()), state)
    print(f"{len(jobs)} jobs found, {len(new_jobs)} new.")

    if new_jobs and not args.no_details:
        enrich(new_jobs, fetch, cfg)
    today = date.today()
    expired = [j for j in new_jobs if j.deadline and j.deadline < today]
    reposts = [j for j in new_jobs if j not in expired and seen_recently(j, state)]
    new_jobs = [j for j in new_jobs if j not in expired and j not in reposts]
    new_jobs, dups = dedupe(new_jobs)
    silent = expired + reposts + dups                  # never e-mailed, never re-processed
    print(f"Dropped: {len(expired)} expired, {len(reposts)} reposts, {len(dups)} duplicates.")
    score_jobs(new_jobs, cfg)
    new_jobs.sort(key=rank_key)
    notes = attention(state["health"], names, now_utc())

    if args.dry_run:
        subject, html, _ = render_email(new_jobs, report, notes)
        (ROOT / "preview.html").write_text(html, encoding="utf-8")
        print(f"Dry run: wrote preview.html ({subject}); nothing sent, state unchanged.")
        return 0

    mark_seen(silent, state)
    state["pending"] = [j.to_dict() for j in new_jobs]
    save_state(state_path, state)                       # pending survives a failed send

    size = 40
    batches = [new_jobs[i:i + size] for i in range(0, len(new_jobs), size)]
    for n, batch in enumerate(batches, 1):
        subject, html, text = render_email(batch, report, notes if n == 1 else None)
        if len(batches) > 1:
            subject += f" [part {n}/{len(batches)}]"
        send_email(subject, html, text, to_addr)        # raises on failure -> rest stays pending
        mark_seen(batch, state)
        stamp = now_utc().isoformat()
        state["archive"] += [archive_entry(j, stamp) for j in batch]
        sent = {j.key for j in batch}
        state["pending"] = [d for d in state["pending"] if normalize_url(d["url"]) not in sent]
        save_state(state_path, state)
        time.sleep(2)
    if not batches:
        save_state(state_path, state)
    if batches or not (ROOT / "docs" / "index.html").exists():
        build_site(state, ROOT / "docs", cfg)
    print(f"E-mailed {len(new_jobs)} new jobs in {len(batches)} message(s); run took {time.monotonic() - started:.0f}s.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
