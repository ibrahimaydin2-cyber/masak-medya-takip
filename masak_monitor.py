import csv
import html
import io
import json
import os
import re
import smtplib
import time
import urllib.parse
import xml.etree.ElementTree as ET
from datetime import datetime, timezone, timedelta
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText

import feedparser
import requests
from google import genai
from google.genai import types

# --- AYARLAR ---
RECIPIENT_EMAIL = os.environ.get("RECIPIENT_EMAIL", "ibrahim.aydin2@turkcell.com.tr")
SMTP_USER = os.environ["SMTP_USER"]
SMTP_PASSWORD = os.environ["SMTP_PASSWORD"]
GEMINI_API_KEY = os.environ["GEMINI_API_KEY"]

# Manuel "Run workflow" ile tetiklendiyse son 24 saatlik haberleri baştan tarar
IS_MANUAL_RUN = os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch"

SEEN_FILE = "seen_news.json"
TR_TZ = timezone(timedelta(hours=3))
HTTP_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Accept-Language": "tr-TR,tr;q=0.9,en-US;q=0.8,en;q=0.7",
}

MODEL_CANDIDATES = [
    "gemini-2.5-flash",
    "gemini-2.5-flash-lite",
    "gemini-flash-latest",
    "gemini-3-flash-preview",
    "gemini-2.0-flash",
]

# Ulusal En Çok Okunan Haber ve Ekonomi Siteleri
TARGET_DOMAINS = [
    "aa.com.tr", "dha.com.tr", "iha.com.tr", "hurriyet.com.tr", "sozcu.com.tr",
    "milliyet.com.tr", "sabah.com.tr", "haberturk.com", "ntv.com.tr", "cnnturk.com",
    "trthaber.com", "t24.com.tr", "cumhuriyet.com.tr", "ensonhaber.com", "mynet.com",
    "haberler.com", "ekonomim.com", "bloomberght.com", "odatv.com", "odatv4.com",
    "halktv.com.tr", "dunya.com", "patronlardunyasi.com"
]

# Yurt dışı taramasında hariç tutulacak yerli/çeviri İngilizce siteler
EXCLUDED_FOREIGN_DOMAINS = TARGET_DOMAINS + [
    "dailysabah.com", "trtworld.com", "hurriyetdailynews.com",
    "anews.com.tr", "yenisafak.com", "turkiyetoday.com", "ssbulten.com.tr",
    "turkishminute.com", "nordicmonitor.com", "bianet.org", "duvarenglish.com",
    "paturkey.com"
]

# Doğrudan Yüksek Öncelikli (Kırmızı Alarm) sayılacak MASAK kodları ve anahtar kelimeler
HIGH_PRIORITY_CODES = {
    "SK-02", "SK-12", "SK-22", "SK-23", "SK-28",
    "SK-29", "SK-30", "SK-32", "SK-35", "SK-37"
}
HIGH_PRIORITY_KEYWORDS = [
    "masak", "milyar", "ödeme kuruluşu", "elektronik para", "fintech",
    "pos tefeci", "hesap kiralama", "iban kiralama", "kripto", "malvarlığı dondur",
    "mal varlığı dondur", "kayyım", "kayyum", "sahte yatırım", "forex"
]

# AI öncesi temizlenecek bariz alakasız kalıplar (askeri/diplomatik F-35/S-400 dahil)
JUNK_PATTERNS = [
    "kredi kartı aidat", "otomatik paket", "kaba tutum", "numara kime ait",
    "şikayetleri -", "reel by ", "dask poliçe", "tv+ ve superonline",
    "kronor, i ", "rancid turkey", "turkey hill", "roast turkey", "wild turkey",
    "thanksgiving", "turkey recipe", "f-35", "s-400", "eurofighter", "nato summit"
]

# Yanlış pozitif veren kelime grupları (Türkiye ile ilgisi olmayan benzer kelimeler)
FALSE_TR_PHRASES = [
    "turkmenistan", "turkmen", "türkmenistan", "türkmen",
    "turks and caicos", "east turkistan", "eastern turkistan",
    "doğu türkistan", "turkey hill", "wild turkey", "roast turkey",
    "rancid turkey", "cold turkey", "thanksgiving"
]

TR_STRICT_REGEX = re.compile(
    r"\b(turkey|türkiye|turkiye|turkish|türk\s+vatandaş\w*|"
    r"istanbul|ankara|izmir|antalya|mersin|adana|gaziantep|"
    r"bursa|diyarbakır|diyarbakir|hatay|trabzon|konya|kayseri|"
    r"samsun|edirne|şanlıurfa|sanliurfa|muğla|mugla|bodrum)\b",
    re.IGNORECASE,
)

# 1. ULUSAL BASIN SORGULARI (38 MASAK Kategorisi)
DOMESTIC_QUERIES = [
    '("pos tefeciliği" OR "tefeci operasyonu" OR "tefecilik operasyonu" OR "lisanssız ödeme" OR "hesap kiralama" OR "IBAN kiralama" OR "yasa dışı fatura ödeme" OR "hawala") when:1d',
    '("yasa dışı bahis" OR "yasadışı bahis" OR "sanal bahis" OR "sanal kumar" OR "bahis operasyonu" OR "7258 sayılı kanun") when:1d',
    '("terörizmin finansmanı" OR "terörün finansmanı" OR "mal varlığı donduruldu" OR "malvarlığı dondurma" OR "finans yapılanması" OR "7262 sayılı kanun") when:1d',
    '("MASAK" OR "kara para aklama" OR "suç gelirlerini aklama" OR "naylon fatura" OR "borsa manipülasyonu" OR "SPK suç duyurusu" OR "hileli iflas" OR "kayyım atandı") when:1d',
    '("nitelikli dolandırıcılık" OR "siber operasyon" OR "oltalama" OR "sazan sarmalı" OR "saadet zinciri" OR "ponzi" OR "kripto para vurgunu" OR "sahte yatırım") when:1d',
    '("rüşvet operasyonu" OR "zimmet" OR "ihaleye fesat" OR "evrakta sahtecilik" OR "resmi belgede sahtecilik" OR "sahte para" OR "sigorta dolandırıcılığı" OR "SGK dolandırıcılığı") when:1d',
    '("uyuşturucu operasyonu" OR "göçmen kaçakçılığı" OR "insan ticareti" OR "fuhuş operasyonu" OR "organ ticareti" OR "çocuk müstehcenliği") when:1d',
    '("silah kaçakçılığı" OR "tarihi eser kaçakçılığı" OR "gümrük kaçakçılığı" OR "hayali ihracat" OR "altın kaçakçılığı" OR "akaryakıt kaçakçılığı" OR "kaçak sigara") when:1d',
    '("organize suç örgütü" OR "suç örgütüne operasyon" OR "şantaj çetesi" OR "yağma çetesi" OR "kırmızı bülten" OR "izinsiz yardım toplama") when:1d',
]

# 2. YURT DIŞI BASIN SORGULARI (Google RSS uyumlu sadeleştirilmiş sözdizimi + 2 günlük saat farkı penceresi)
FOREIGN_QUERIES = [
    '("Turkish" OR "Turkey" OR "Türkiye") ("money laundering" OR "illegal betting" OR "online gambling" OR "Curacao" OR "Curaçao" OR "terrorist financing") when:2d',
    '("Turkish citizen" OR "Turkish national" OR "Turkish man" OR "Turkish woman" OR "Turkish suspect" OR "Turkish businessman") ("arrested" OR "indicted" OR "charged" OR "extradited" OR "convicted" OR "wanted") when:2d',
    '("Turkey" OR "Türkiye" OR "Turkish" OR "Istanbul") ("FBI" OR "Interpol" OR "Europol" OR "OFAC" OR "sanctions evasion" OR "frozen assets") when:2d',
    '("Turkish" OR "Turkey-based" OR "Istanbul-based") ("fraud" OR "ponzi" OR "crypto" OR "scam" OR "cybercrime" OR "bribery" OR "corruption") when:2d',
    '("Turkish" OR "Turkey" OR "Istanbul") ("cocaine" OR "drug trafficking" OR "smuggling" OR "crime boss" OR "mafia" OR "organized crime" OR "gang") when:2d',
    '(site:justice.gov OR site:europol.europa.eu OR site:occrp.org OR site:igamingbusiness.com OR site:sbcnews.co.uk OR site:balkaninsight.com) ("Turkey" OR "Türkiye" OR "Turkish" OR "Istanbul") when:7d',
]

# 3. SOSYAL MEDYA SORGULARI (Instagram'ın diğer platformları ezmemesi için platform bazlı ayrıştırıldı)
SOCIAL_GOOGLE_QUERIES = [
    ("X (Twitter)", '(site:x.com OR site:twitter.com) ("MASAK" OR "yasa dışı bahis" OR "kara para" OR "IBAN kiralama" OR "hesap kiralama" OR "POS tefeciliği" OR "kırmızı bülten") when:2d'),
    ("Instagram / TikTok", '(site:instagram.com OR site:tiktok.com) ("yasa dışı bahis" OR "IBAN kiralama" OR "hesap kiralama" OR "POS tefeciliği" OR "sazan sarmalı" OR "kara para operasyonu") when:1d'),
    ("Sosyal Medya Liste / İfşa", '(site:x.com OR site:twitter.com OR site:instagram.com) ("IŞİD listesi" OR "terör listesi" OR "haksız oturum" OR "sahte ikamet" OR "sahte pasaport" OR "arananlar listesi") when:2d'),
    ("YouTube / LinkedIn", '(site:youtube.com OR site:linkedin.com) ("MASAK raporu" OR "kara para soruşturması" OR "yasa dışı bahis operasyonu" OR "kripto vurgunu" OR "malvarlığı donduruldu") when:2d'),
    ("Ekşi Sözlük / Şikayetvar", '(site:eksisozluk.com OR site:sikayetvar.com) ("yasa dışı bahis" OR "yasadışı bahis" OR "hesap kiralama" OR "IBAN kiralama" OR "hesabım kiralandı" OR "POS tefeciliği" OR "MASAK bloke") when:2d'),
]

REDDIT_SEARCH_TERMS = [
    "yasa dışı bahis",
    "MASAK kara para",
    "IBAN hesap kiralama",
    "Turkish fraud OR Curacao betting",
]

MASAK_CATEGORIES_TEXT = """
SK-01: Tefecilik
SK-02: POS tefeciliği
SK-03: Fuhuşa teşvik veya aracılık etmek
SK-04: Göçmen kaçakçılığı / insan ticareti
SK-05: Uyuşturucu madde ticareti
SK-06: Silah ve mühimmat kaçakçılığı
SK-07: Tarihi eser kaçakçılığı
SK-08: Gümrük kaçakçılığı / hayali ihracat
SK-09: Kıymetli maden ve taşların kaçakçılığı
SK-10: Bilişim suçları
SK-11: Vergi kaçakçılığı ve vergi kaçırma
SK-12: Sermaye piyasalarına ilişkin suçlar
SK-13: Yolsuzluk ve kamu görevlileriyle ilgili suçlar (rüşvet, irtikap, zimmet)
SK-14: Resmî / özel evrakta sahtecilik
SK-15: Para ve kıymetli evrak dolandırıcılığı / sahteciliği
SK-16: Sigorta dolandırıcılığı / poliçe sahteciliği
SK-17: Dolandırıcılık
SK-18: Organ ve doku ticareti
SK-19: Tehdit / şantaj / cebir ve adam kaçırma / organize suç örgütü
SK-20: Mal varlığına karşı suçlar (hırsızlık, yağma)
SK-21: Hileli iflas
SK-22: Yasa dışı bahis ve kumar oynatma/oynanmasına aracılık etme
SK-23: Terörizmin finansmanı
SK-24: İhaleye fesat karıştırma
SK-25: Sosyal güvenlik mevzuatına aykırılıklar
SK-26: Bankacılık mevzuatına ilişkin suçlar
SK-27: Akaryakıt kaçakçılığı
SK-28: Yasa dışı fatura ödeme merkezi faaliyetleri
SK-29: Lisanssız ödeme ve elektronik para hizmetlerinde bulunma
SK-30: Başkası hesabına işlem yapıldığının beyan edilmemesi (hesap/IBAN kiralama)
SK-31: Sigara, alkol ve tütün mamulleri kaçakçılığı
SK-32: Piramit satış sistemleri (saadet zincirleri)
SK-33: Sivil toplum kuruluşlarının suiistimali
SK-34: Yasadışı yardım ve bağış toplama
SK-35: Mal varlığının dondurulması kararının ihlali
SK-36: Kitle imha silahlarının yayılmasının finansmanı
SK-37: Yükümlülüklere Aykırı Hareket Edilmesi / Kara Para Aklama
SK-38: Müstehcenlik
"""


def is_strictly_tr_related(text):
    if not text:
        return False
    cleaned = text.lower()
    for phrase in FALSE_TR_PHRASES:
        cleaned = cleaned.replace(phrase, " ")
    return bool(TR_STRICT_REGEX.search(cleaned))


def is_recent_entry(entry, max_hours=36):
    pub_parsed = entry.get("published_parsed") or entry.get("updated_parsed")
    if not pub_parsed:
        return True
    try:
        pub_dt = datetime(*pub_parsed[:6], tzinfo=timezone.utc)
        age_hours = (datetime.now(timezone.utc) - pub_dt).total_seconds() / 3600.0
        return -12 <= age_hours <= max_hours
    except Exception:
        return True


def is_recent_iso_date(date_str, days=5):
    if not date_str:
        return False
    m = re.search(r"(\d{4}-\d{2}-\d{2})", str(date_str))
    if not m:
        return False
    try:
        dt = datetime.strptime(m.group(1), "%Y-%m-%d").replace(tzinfo=timezone.utc)
        diff_days = (datetime.now(timezone.utc) - dt).total_seconds() / 86400.0
        return -1 <= diff_days <= days
    except Exception:
        return False


def clean_title(text):
    if not text:
        return ""
    text = html.unescape(text)
    text = re.sub(r"<[^>]+>", " ", text)
    # Hem http/https hem de TrendMicro'nun uzattığı www. uzantılı ham linkleri temizle
    text = re.sub(r"https?://\S+", "", text)
    text = re.sub(r"\bwww\.\S+", "", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def strip_source_suffix(title):
    parts = title.rsplit(" - ", 1)
    return parts[0].strip() if len(parts) == 2 and len(parts[1]) < 45 else title


def extract_snippet(entry, clean_headline):
    """RSS özetinden başlık harici ek detay/isim varsa ayıklar."""
    raw_sum = entry.get("summary") or entry.get("description") or ""
    cleaned = strip_source_suffix(clean_title(raw_sum))
    if not cleaned or cleaned.lower() == clean_headline.lower():
        return ""
    if cleaned.lower().startswith(clean_headline.lower()):
        cleaned = cleaned[len(clean_headline):].strip(" -—:|.")
    return cleaned[:240]


def domain_matches(url_str, domain_list):
    if not url_str:
        return False
    host = urllib.parse.urlparse(url_str).netloc.lower()
    if not host:
        host = url_str.lower()
    return any(host == d or host.endswith("." + d) for d in domain_list)


def compute_high_priority(item):
    if item.get("sk_code") in HIGH_PRIORITY_CODES:
        return True
    combined = f"{item.get('title', '')} {item.get('reason', '')} {item.get('entities', '')}".lower()
    return any(kw in combined for kw in HIGH_PRIORITY_KEYWORDS)


def pre_deduplicate_candidates(items):
    unique_items = []
    seen_word_sets = []

    for item in items:
        core = strip_source_suffix(item["title"]).lower()
        if any(pat in core for pat in JUNK_PATTERNS):
            continue

        words = {w for w in re.findall(r"\w+", core) if len(w) > 2}
        if len(words) < 3:
            continue

        is_dup = False
        for existing_words in seen_word_sets:
            overlap = len(words & existing_words) / min(len(words), len(existing_words))
            if overlap >= 0.68:
                is_dup = True
                break

        if not is_dup:
            seen_word_sets.append(words)
            unique_items.append(item)

    return unique_items


def load_seen():
    if os.path.exists(SEEN_FILE):
        with open(SEEN_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            data.setdefault("urls", [])
            data.setdefault("official_ids", [])
            data.setdefault("recent_events", [])
            return data
    return {"urls": [], "official_ids": [], "recent_events": [], "last_run": ""}


def save_seen(seen_data):
    seen_data["urls"] = list(dict.fromkeys(seen_data["urls"]))[-4000:]
    seen_data["official_ids"] = list(dict.fromkeys(seen_data["official_ids"]))[-5000:]
    # Son 6 günün raporlanan olay hafızasını tut (en fazla 120 kayıt)
    cutoff_date = (datetime.now(TR_TZ) - timedelta(days=6)).strftime("%Y-%m-%d")
    seen_data["recent_events"] = [
        ev for ev in seen_data.get("recent_events", [])
        if ev.get("date", "") >= cutoff_date
    ][-120:]
    seen_data["last_run"] = datetime.now(TR_TZ).strftime("%Y-%m-%d %H:%M:%S")
    with open(SEEN_FILE, "w", encoding="utf-8") as f:
        json.dump(seen_data, f, ensure_ascii=False, indent=2)


# --- 1. ULUSAL BASIN TARAMASI ---
def fetch_domestic_news(seen_urls):
    candidates = []
    seen_in_run = set(seen_urls)

    for query in DOMESTIC_QUERIES:
        encoded_q = urllib.parse.quote(query)
        rss_url = f"https://news.google.com/rss/search?q={encoded_q}&hl=tr&gl=TR&ceid=TR:tr"
        feed = feedparser.parse(rss_url)

        matched_in_query = 0
        # Yerel siteler ilk 30'u doldurabildiği için tüm RSS listesini tarayıp domain filtresinden sonra sınırla
        for entry in feed.entries:
            if not is_recent_entry(entry, max_hours=36):
                continue
            source_href = getattr(entry, "source", {}).get("href", "").lower()
            if not domain_matches(source_href, TARGET_DOMAINS):
                continue

            link = entry.get("link", "")
            title = strip_source_suffix(clean_title(entry.get("title", "")))
            if link in seen_in_run or not title:
                continue

            source_title = clean_title(getattr(entry, "source", {}).get("title", "Ulusal Basın"))
            snippet = extract_snippet(entry, title)

            seen_in_run.add(link)
            candidates.append({
                "channel": "domestic",
                "source": source_title,
                "title": title,
                "snippet": snippet,
                "link": link,
                "extra": ""
            })
            matched_in_query += 1
            if matched_in_query >= 20:
                break
        time.sleep(0.7)

    return candidates


# --- 2. YURT DIŞI BASIN TARAMASI ---
def fetch_foreign_news(seen_urls):
    candidates = []
    seen_in_run = set(seen_urls)

    # Hem ABD/Global hem İngiltere/Avrupa İngilizce RSS edisyonlarını tara
    editions = [
        ("hl=en&gl=US&ceid=US:en", FOREIGN_QUERIES),
        ("hl=en-GB&gl=GB&ceid=GB:en", FOREIGN_QUERIES[:3]),
    ]

    for edition_params, query_list in editions:
        for query in query_list:
            max_h = 168 if "site:" in query else 60
            encoded_q = urllib.parse.quote(query)
            rss_url = f"https://news.google.com/rss/search?q={encoded_q}&{edition_params}"
            feed = feedparser.parse(rss_url)

            matched_in_query = 0
            for entry in feed.entries:
                if not is_recent_entry(entry, max_hours=max_h):
                    continue
                source_href = getattr(entry, "source", {}).get("href", "").lower()
                if domain_matches(source_href, EXCLUDED_FOREIGN_DOMAINS):
                    continue

                link = entry.get("link", "")
                title = strip_source_suffix(clean_title(entry.get("title", "")))
                if link in seen_in_run or not title:
                    continue

                snippet = extract_snippet(entry, title)
                # Başlık veya özette gerçekten Türkiye/Türk bağlantısı olduğunu doğrula
                if not is_strictly_tr_related(f"{title} {snippet}"):
                    continue

                source_title = clean_title(getattr(entry, "source", {}).get("title", "Foreign Media"))
                seen_in_run.add(link)
                candidates.append({
                    "channel": "foreign",
                    "source": f"{source_title} (Yurt Dışı)",
                    "title": title,
                    "snippet": snippet,
                    "link": link,
                    "extra": ""
                })
                matched_in_query += 1
                if matched_in_query >= 12:
                    break
            time.sleep(0.7)

    return candidates


# --- 3. SOSYAL MEDYA & ÇEVRİM İÇİ PLATFORMLAR ---
def fetch_social_media(seen_urls):
    candidates = []
    seen_in_run = set(seen_urls)

    for platform_label, query in SOCIAL_GOOGLE_QUERIES:
        encoded_q = urllib.parse.quote(query)
        rss_url = f"https://news.google.com/rss/search?q={encoded_q}&hl=tr&gl=TR&ceid=TR:tr"
        feed = feedparser.parse(rss_url)

        for entry in feed.entries[:12]:
            if not is_recent_entry(entry, max_hours=48):
                continue
            source_title = clean_title(getattr(entry, "source", {}).get("title", platform_label))
            link = entry.get("link", "")
            title = strip_source_suffix(clean_title(entry.get("title", "")))

            if link in seen_in_run or not title:
                continue

            snippet = extract_snippet(entry, title)
            seen_in_run.add(link)
            candidates.append({
                "channel": "social",
                "source": source_title,
                "title": title,
                "snippet": snippet,
                "link": link,
                "extra": ""
            })
        time.sleep(0.7)

    for term in REDDIT_SEARCH_TERMS:
        try:
            q = urllib.parse.quote(term)
            url = f"https://www.reddit.com/search.json?q={q}&sort=top&t=day&limit=8"
            resp = requests.get(url, headers=HTTP_HEADERS, timeout=12)
            if resp.status_code == 200:
                posts = resp.json().get("data", {}).get("children", [])
                for p in posts:
                    d = p.get("data", {})
                    permalink = f"https://www.reddit.com{d.get('permalink', '')}"
                    title = clean_title(d.get("title", ""))
                    if permalink in seen_in_run or not title:
                        continue
                    selftext = clean_title(d.get("selftext", ""))[:220]
                    score = d.get("score", 0)
                    comments = d.get("num_comments", 0)
                    subreddit = d.get("subreddit_name_prefixed", "r/reddit")
                    seen_in_run.add(permalink)
                    candidates.append({
                        "channel": "social",
                        "source": f"Reddit ({subreddit})",
                        "title": title,
                        "snippet": selftext,
                        "link": permalink,
                        "extra": f"Etkileşim: {score} beğeni, {comments} yorum"
                    })
            time.sleep(1)
        except Exception as e:
            print(f"Reddit tarama uyarısı ({term}): {e}")

    return candidates


# --- 4. RESMİ LİSTELER (YALNIZCA TÜRK VATANDAŞI / TÜRKİYE BAĞLANTILI KAYITLAR) ---
def fetch_official_lists(seen_official_ids, seen_urls):
    has_v3_baseline = "baseline_tr_v3" in seen_official_ids
    known_tr_ids = {x for x in seen_official_ids if x.startswith("trv3_")} if has_v3_baseline else set()

    updates = []
    web_official_candidates = []

    # 1) FBI Wanted API
    try:
        for page in [1, 2]:
            r = requests.get(
                f"https://api.fbi.gov/wanted/v1/list?pageSize=50&page={page}",
                headers=HTTP_HEADERS,
                timeout=15,
            )
            if r.status_code != 200:
                break
            for item in r.json().get("items", []):
                title = (item.get("title") or "").strip()
                if not title:
                    continue
                nats = [str(n).lower() for n in (item.get("nationalities") or [])]
                pob = item.get("place_of_birth") or ""
                desc = item.get("description") or ""
                caution = item.get("caution") or ""
                details = item.get("details") or ""

                is_tr = ("turkish" in nats) or is_strictly_tr_related(f"{pob} {desc} {caution} {details}")
                if not is_tr:
                    continue

                uid = f"trv3_fbi_{item.get('uid', '')}"
                if uid not in known_tr_ids:
                    known_tr_ids.add(uid)
                    pub_date = item.get("publication") or item.get("modified") or ""
                    if has_v3_baseline or is_recent_iso_date(pub_date, days=5):
                        subjects = ", ".join(item.get("subjects") or ["Aranan Şahıs"])
                        updates.append({
                            "agency": "FBI Wanted (TR Bağlantılı)",
                            "status": "YENİ EKLENDİ",
                            "entity": title,
                            "detail": f"Kategori: {subjects} — {clean_title(desc)[:180]}",
                            "link": item.get("url", "https://www.fbi.gov/wanted"),
                        })
    except Exception as e:
        print(f"FBI API uyarısı: {e}")

    # 2) INTERPOL Red Notices & UN Special Notices
    try:
        interpol_endpoints = [
            ("INTERPOL Red Notice (Türk Vatandaşı)", "https://ws-public.interpol.int/notices/v1/red?nationality=TR&resultPerPage=40"),
            ("INTERPOL Red Notice (Türkiye Talebi)", "https://ws-public.interpol.int/notices/v1/red?arrestWarrantCountryId=TR&resultPerPage=40"),
            ("INTERPOL-UN Special Notice (TR)", "https://ws-public.interpol.int/notices/v1/un?nationality=TR&resultPerPage=40"),
        ]
        for label, i_url in interpol_endpoints:
            r = requests.get(i_url, headers=HTTP_HEADERS, timeout=15)
            if r.status_code == 200:
                notices = r.json().get("_embedded", {}).get("notices", [])
                for n in notices:
                    name = f"{n.get('forename') or ''} {n.get('name') or ''}".strip()
                    if not name:
                        continue
                    eid = f"trv3_interpol_{n.get('entity_id', '')}"
                    if eid not in known_tr_ids:
                        known_tr_ids.add(eid)
                        if has_v3_baseline:
                            dob = n.get("date_of_birth", "-")
                            nat = ", ".join(n.get("nationalities") or ["TR"])
                            updates.append({
                                "agency": label,
                                "status": "YENİ BÜLTEN",
                                "entity": name,
                                "detail": f"Uyruk: {nat} | Doğum: {dob}",
                                "link": "https://www.interpol.int/How-we-work/Notices/Red-Notices/View-Red-Notices",
                            })
    except Exception as e:
        print(f"INTERPOL API uyarısı: {e}")

    # 3) BM (UN) Consolidated Sanctions XML
    try:
        r = requests.get("https://scsanctions.un.org/resources/xml/en/consolidated.xml", headers=HTTP_HEADERS, timeout=25)
        if r.status_code == 200:
            root = ET.fromstring(r.content)
            for tag in ["INDIVIDUAL", "ENTITY"]:
                for node in root.findall(f".//{tag}"):
                    full_node_text = " ".join(node.itertext())
                    if not is_strictly_tr_related(full_node_text):
                        continue

                    dataid = (node.findtext("DATAID") or "").strip()
                    upd_vals = [v.text.strip() for v in node.findall("./LAST_DAY_UPDATED/VALUE") if v.text and v.text.strip()]
                    listed_on = (node.findtext("LISTED_ON") or "").strip()
                    last_upd = upd_vals[-1] if upd_vals else listed_on

                    first = (node.findtext("FIRST_NAME") or "").strip()
                    second = (node.findtext("SECOND_NAME") or "").strip()
                    third = (node.findtext("THIRD_NAME") or "").strip()
                    full_name = " ".join(x for x in [first, second, third] if x).strip()
                    if not full_name:
                        continue

                    uid = f"trv3_un_{dataid}_{last_upd}"
                    if uid not in known_tr_ids:
                        known_tr_ids.add(uid)
                        if has_v3_baseline or is_recent_iso_date(last_upd, days=5):
                            list_type = (node.findtext("UN_LIST_TYPE") or "BM Yaptırım").strip()
                            comments = clean_title(node.findtext("COMMENTS1") or "")[:180]
                            updates.append({
                                "agency": "BM (UN) Yaptırım Listesi (TR)",
                                "status": "YENİ / GÜNCELLENDİ",
                                "entity": full_name,
                                "detail": f"Liste: {list_type} ({last_upd}) — {comments}",
                                "link": "https://main.un.org/securitycouncil/en/content/un-sc-consolidated-list",
                            })
    except Exception as e:
        print(f"UN XML uyarısı: {e}")

    # 4) OFAC SDN + Adres Tablosu
    try:
        tr_ofac_ent_nums = set()
        r_add = requests.get("https://www.treasury.gov/ofac/downloads/add.csv", headers=HTTP_HEADERS, timeout=20)
        if r_add.status_code == 200:
            for row in csv.reader(io.StringIO(r_add.text)):
                if len(row) >= 5 and is_strictly_tr_related(f"{row[3]} {row[4]}"):
                    tr_ofac_ent_nums.add(row[0].strip())

        r_sdn = requests.get("https://www.treasury.gov/ofac/downloads/sdn.csv", headers=HTTP_HEADERS, timeout=25)
        if r_sdn.status_code == 200:
            for row in csv.reader(io.StringIO(r_sdn.text)):
                if len(row) < 4:
                    continue
                ent_num = row[0].strip()
                sdn_name = row[1].strip()
                if not ent_num.isdigit() or not sdn_name:
                    continue
                sdn_type = row[2].strip()
                program = row[3].strip()
                remarks = row[11].strip() if len(row) > 11 else ""

                if ent_num not in tr_ofac_ent_nums and not is_strictly_tr_related(f"{sdn_name} {remarks}"):
                    continue

                uid = f"trv3_ofac_{ent_num}"
                if uid not in known_tr_ids:
                    known_tr_ids.add(uid)
                    if has_v3_baseline:
                        updates.append({
                            "agency": "OFAC SDN Yaptırım Listesi (TR)",
                            "status": "YENİ EKLENDİ",
                            "entity": sdn_name,
                            "detail": f"Tür: {sdn_type} | Program: {program} — {remarks[:180]}",
                            "link": "https://sanctionssearch.ofac.treas.gov/",
                        })
    except Exception as e:
        print(f"OFAC CSV uyarısı: {e}")

    # 5) UK Sanctions List
    try:
        feed = feedparser.parse("https://www.gov.uk/government/publications/the-uk-sanctions-list.atom")
        for entry in feed.entries[:25]:
            title = clean_title(entry.get("title", ""))
            summary = clean_title(entry.get("summary", ""))
            if not title or not is_strictly_tr_related(f"{title} {summary}"):
                continue
            eid = f"trv3_uk_{entry.get('id', entry.get('link', ''))}"
            if eid not in known_tr_ids:
                known_tr_ids.add(eid)
                if has_v3_baseline:
                    updates.append({
                        "agency": "UK Sanctions List (TR Bağlantılı)",
                        "status": "LİSTE GÜNCELLEMESİ",
                        "entity": title,
                        "detail": summary[:180],
                        "link": entry.get("link", "https://www.gov.uk/government/publications/the-uk-sanctions-list"),
                    })
    except Exception as e:
        print(f"UK Sanctions uyarısı: {e}")

    # 6) Kanada Sanctions Listesi
    try:
        r = requests.get(
            "https://www.international.gc.ca/world-monde/assets/office_docs/international_relations-relations_internationales/sanctions/sema-lmes.xml",
            headers=HTTP_HEADERS,
            timeout=25,
        )
        if r.status_code == 200:
            root = ET.fromstring(r.content)
            for rec in root.iter():
                if rec.tag.split("}")[-1].lower() != "record":
                    continue
                child_map = {
                    child.tag.split("}")[-1].lower(): (child.text or "").strip()
                    for child in rec
                }
                country = child_map.get("country", "")
                given = child_map.get("givenname", "")
                last = child_map.get("lastname", "")
                entity_name = (
                    child_map.get("entity")
                    or child_map.get("entityorship")
                    or child_map.get("ship")
                    or ""
                )
                full_name = entity_name or f"{given} {last}".strip()
                if not full_name or not is_strictly_tr_related(f"{country} {full_name}"):
                    continue

                schedule = child_map.get("schedule", "")
                item_no = child_map.get("item", "")
                uid = f"trv3_ca_{country}_{schedule}_{item_no}_{full_name[:40]}"
                if uid not in known_tr_ids:
                    known_tr_ids.add(uid)
                    if has_v3_baseline:
                        updates.append({
                            "agency": "Canada Sanctions List (TR)",
                            "status": "YENİ EKLENDİ",
                            "entity": full_name,
                            "detail": f"Ülke/Rejim: {country or 'Türkiye Bağlantılı'} | Program: {schedule or '-'}",
                            "link": "https://www.international.gc.ca/world-monde/international_relations-relations_internationales/sanctions/consolidated-consolide.aspx",
                        })
    except Exception as e:
        print(f"Canada XML uyarısı: {e}")

    # 7A) Yurt İçi Resmi Duyurular (TR RSS Kanalı: Resmî Gazete, MASAK, İçişleri Terör Arananlar)
    tr_official_queries = [
        ("Resmî Gazete / MASAK Kararı", '(site:resmigazete.gov.tr OR site:masak.hazine.gov.tr) ("malvarlığının dondurulması" OR "mal varlığının dondurulması" OR "6415" OR "7262") when:7d'),
        ("T.C. İçişleri Terör Arananlar", '(site:terorarananlar.pol.tr OR site:icisleri.gov.tr) ("terör arananlar" OR "kırmızı kategori" OR "turuncu kategori" OR "gri kategori" OR "malvarlığı dondurma") when:3d'),
    ]
    for agency_name, oq in tr_official_queries:
        try:
            encoded_q = urllib.parse.quote(oq)
            feed = feedparser.parse(f"https://news.google.com/rss/search?q={encoded_q}&hl=tr&gl=TR&ceid=TR:tr")
            for entry in feed.entries[:6]:
                if not is_recent_entry(entry, max_hours=168):
                    continue
                link = entry.get("link", "")
                title = strip_source_suffix(clean_title(entry.get("title", "")))
                oid = f"trv3_weboff_{link}"
                if oid not in known_tr_ids and link not in seen_urls and title:
                    known_tr_ids.add(oid)
                    web_official_candidates.append({
                        "channel": "official_web",
                        "source": agency_name,
                        "title": title,
                        "snippet": extract_snippet(entry, title),
                        "link": link,
                        "extra": "",
                    })
        except Exception as e:
            print(f"{agency_name} web tarama uyarısı: {e}")

    # 7B) Yurt Dışı Resmi Duyurular (EN RSS Kanalı: NCA, AB Konseyi, ABD Hazine Duyuruları)
    intl_official_queries = [
        ("NCA (UK) Most Wanted", 'site:nationalcrimeagency.gov.uk ("Turkey" OR "Türkiye" OR "Turkish") ("most wanted" OR "arrested" OR "extradited" OR "smuggling" OR "fraud") when:7d'),
        ("EU Financial Sanctions", 'site:consilium.europa.eu ("sanctions" OR "restrictive measures") ("Turkey" OR "Türkiye" OR "Turkish") when:7d'),
        ("US Treasury (OFAC Press)", 'site:home.treasury.gov ("Turkey" OR "Türkiye" OR "Turkish" OR "Istanbul") ("sanctions" OR "OFAC") when:7d'),
    ]
    for agency_name, oq in intl_official_queries:
        try:
            encoded_q = urllib.parse.quote(oq)
            feed = feedparser.parse(f"https://news.google.com/rss/search?q={encoded_q}&hl=en&gl=US&ceid=US:en")
            for entry in feed.entries[:6]:
                if not is_recent_entry(entry, max_hours=192):
                    continue
                link = entry.get("link", "")
                title = strip_source_suffix(clean_title(entry.get("title", "")))
                oid = f"trv3_weboff_{link}"
                if oid not in known_tr_ids and link not in seen_urls and title:
                    known_tr_ids.add(oid)
                    web_official_candidates.append({
                        "channel": "official_web",
                        "source": agency_name,
                        "title": title,
                        "snippet": extract_snippet(entry, title),
                        "link": link,
                        "extra": "",
                    })
        except Exception as e:
            print(f"{agency_name} web tarama uyarısı: {e}")

    saved_ids = ["baseline_tr_v3"] + sorted(known_tr_ids)
    return updates, web_official_candidates, saved_ids


# --- GEMINI AI ANALİZ VE GÜNLER ARASI TEKİLLEŞTİRME KATMANI ---
def call_gemini_with_fallback(client, prompt, preferred_model=None):
    ordered_models = []
    if preferred_model:
        ordered_models.append(preferred_model)
    for m in MODEL_CANDIDATES:
        if m not in ordered_models:
            ordered_models.append(m)

    for attempt in range(3):
        for model_name in ordered_models:
            try:
                response = client.models.generate_content(
                    model=model_name,
                    contents=prompt,
                    config=types.GenerateContentConfig(
                        response_mime_type="application/json",
                        temperature=0.0,
                        max_output_tokens=8192,
                    ),
                )
                if response and response.text:
                    parsed_json = json.loads(response.text)
                    return parsed_json, model_name
            except Exception as e:
                err_str = str(e)
                print(f"Model {model_name} uyarısı (Deneme {attempt + 1}): {err_str}")
                if "429" in err_str or "RESOURCE_EXHAUSTED" in err_str or "503" in err_str:
                    time.sleep(8)
                else:
                    time.sleep(2)
        time.sleep(12)
    return None, None


def deduplicate_findings(results, past_events, client, working_model):
    if not results:
        return results

    for idx, r in enumerate(results, start=201):
        r["_dedup_id"] = f"KAYIT_{idx}"

    summary_lines = "\n".join(
        [
            f"[{r['_dedup_id']}] Kanal: {r['channel']} | Kod: {r['sk_code']} | Şahıs/Kurum: {r['entities']} | Başlık: {r['title']} | Özet: {r['reason']}"
            for r in results
        ]
    )

    past_text = "Yok"
    if past_events:
        past_text = "\n".join(
            [f"- ({ev.get('date')}) {ev.get('entities')} | {ev.get('title')}" for ev in past_events[-80:]]
        )

    prompt = f"""
Aşağıda bugünkü MASAK uyum raporuna aday kayıtlar ve SON 6 GÜNDE ZATEN RAPORLANMIŞ eski vakaların listesi yer alıyor.

GÖREVLERİN:
1. GÜNLER ARASI TEKRAR ENGELİ: Aday kayıtlardan biri SON 6 GÜNDE ZATEN RAPORLANMIŞ bir olayı (örneğin dün gazetede çıkan bir iade/operasyon/duruşma haberinin bugün Instagram'da tekrar paylaşılması) anlatıyorsa ve olayda YENİ BİR ADLİ AŞAMA (yeni tutuklama kararı, yeni gözaltı dalgası, iddianame kabulü vb.) YOKSA o kaydı ÇIKAR.
2. BUGÜN İÇİ TEKİLLEŞTİRME: Bugünkü kayıtlar arasında aynı olayı anlatan birden fazla haber varsa sadece en kapsamlı 1 tanesini tut (öncelikle 'domestic' kanalını veya açık isim içerenini tercih et).
3. GÜRÜLTÜ TEMİZLİĞİ:
   - Eski yıllara ait kapanmış olayların belgesel/tarihçe videolarını (ör. 2018 Çiftlik Bank/Tosuncuk nasıl çöktü vb.),
   - Aktif yeni bir adli işlem/soruşturma içermeyen salt siyasi parti/Meclis polemiklerini,
   - Şüpheli veya kurum adı içermeyen rutin aylık istatistikleri ('Kasım ayında X makaron ele geçirildi', 'X siteye erişim engeli' gibi somut öznesi olmayan bültenleri),
   - Yurt dışı (foreign) kanalında olup Türkiye, Türk vatandaşı veya Türkiye bağlantılı kurumla doğrudan ilgisi olmayan haberleri ÇIKAR.

SON 6 GÜNDE ZATEN RAPORLANAN VAKALAR:
{past_text}

BUGÜNKÜ ADAY KAYITLAR:
{summary_lines}

Sadece bugünkü raporda KALMASI GEREKEN kayıtların kodlarını aşağıdaki JSON formatında döndür:
{{
  "keep_ids": ["KAYIT_201", "KAYIT_205"]
}}
"""
    time.sleep(5)
    parsed, _ = call_gemini_with_fallback(client, prompt, working_model)
    if not isinstance(parsed, dict):
        return results

    keep_set = {str(x).strip().strip("[]") for x in parsed.get("keep_ids", [])}
    if "keep_ids" in parsed:
        return [r for r in results if r["_dedup_id"] in keep_set]

    return results


def analyze_all_items(all_items, past_events):
    if not all_items:
        return []

    for idx, item in enumerate(all_items, start=1001):
        item["item_code"] = f"KOD_{idx}"

    client = genai.Client(api_key=GEMINI_API_KEY)
    results = []
    working_model = None

    batch_size = 35
    for i in range(0, len(all_items), batch_size):
        if i > 0:
            time.sleep(6)

        batch = all_items[i:i + batch_size]
        lines = []
        for c in batch:
            snip_part = f" | Detay: {c['snippet']}" if c.get("snippet") else ""
            lines.append(
                f"[{c['item_code']}] Kanal: {c['channel']} | Kaynak: {c['source']} | Başlık: {c['title']}{snip_part}"
            )
        items_text = "\n".join(lines)

        prompt = f"""
Sen bir Ödeme ve Elektronik Para Kuruluşunda (Paycell) çalışan kıdemli MASAK Uyum (Compliance) Uzmanısın.
Aşağıdaki ulusal haber, yurt dışı haber, sosyal medya ve resmi duyuru kayıtlarını incele. Amacımız müşteri kabul (KYC), yaptırım taraması ve şüpheli işlem (ŞİB) süreçlerinde risk teşkil eden; hakkında güncel adli operasyon, gözaltı, tutuklama, iddianame, soruşturma, MASAK raporu, malvarlığı dondurma, yaptırım listesine eklenme, arananlar listesi, sızdırılan suç/terör/sahte ikamet listeleri, yasa dışı bahis/POS tefeciliği/hesap kiralama şebekesi bulunan GERÇEK veya TÜZEL kişileri ve suç ağlarını tespit etmektir.

KESİN ELEME KURALLARI:
- Yurt dışı basın (channel: foreign) ve resmi duyuru (channel: official_web) kayıtlarında olayda AÇIKÇA bir TÜRK VATANDAŞI, TÜRK ŞİRKETİ, TÜRK SUÇ ÖRGÜTÜ veya TÜRKİYE bağlantılı bir yapı/eylem geçmiyorsa KESİNLİKLE ELE.
- Geçmiş yıllardaki eski vakaları anlatan tarihçe/belgesel içeriklerini (ör. 'Çiftlik Bank nasıl çöktü?' gibi güncel adli gelişme içermeyen videoları) KESİNLİKLE ELE.
- Aktif bir savcılık işlemi, gözaltı, MASAK raporu veya yaptırım içermeyen salt siyasi parti/Meclis soru önergesi polemiklerini ve askeri/diplomatik haberleri KESİNLİKLE ELE.
- Şüpheli/şirket/operasyon öznesi bulunmayan rutin aylık/yıllık istatistik bültenlerini ('Kasım ayında X paket makaron yakalandı', 'X adet site erişime engellendi' vb.) ve bireysel tüketici şikayetlerini KESİNLİKLE ELE.
- Deprem/bina yıkımı kusuru, orman yangını, trafik kazası, adi kavga gibi mali suç veya MASAK öncül suçu olmayan olayları KESİNLİKLE ELE.
- Başlık ve Detay metnini dikkatle oku; şahıs, şirket, platform veya suç örgütü adı geçiyorsa "entities" alanına mutlaka yaz.
- Yabancı dildeki kayıtların özetini (reason) TÜRKÇE yaz.
- ÇOK ÖNEMLİ: Seçtiğin her kaydın başındaki [KOD_XXXX] değerini "item_code" alanına BİREBİR KOPYALA. Asla yeniden numaralandırma yapma!

MASAK KATEGORİLERİ:
{MASAK_CATEGORIES_TEXT}

İNCELENECEK KAYITLAR:
{items_text}

Çıktıyı SADECE aşağıdaki JSON formatında bir liste olarak döndür:
[
  {{
    "item_code": "KOD_1014",
    "sk_code": "SK-22",
    "sk_name": "Yasa dışı bahis ve kumar oynatma/oynanmasına aracılık etme",
    "entities": "Geçen şüpheli şahıs, şirket, platform veya örgüt adı (metinde açık isim yoksa 'Başlıkta isim belirtilmemiş - Detay incelenmeli' yaz)",
    "reason": "Seçilen başlıkla birebir örtüşen 1 cümlelik Türkçe uyum riski özeti"
  }}
]
Eğer riskli kayıt yoksa boş liste [] döndür.
"""
        parsed, used_model = call_gemini_with_fallback(client, prompt, working_model)
        if parsed is None:
            print("Uyarı: Bu paket için AI yanıt vermedi, ham veri basılmadı.")
            continue

        working_model = used_model
        if isinstance(parsed, dict):
            for val in parsed.values():
                if isinstance(val, list):
                    parsed = val
                    break

        if isinstance(parsed, list):
            code_map = {c["item_code"]: c for c in batch}
            for item in parsed:
                if not isinstance(item, dict):
                    continue
                raw_code = str(item.get("item_code", "")).strip().strip("[]")
                orig = code_map.get(raw_code)
                if orig:
                    item["channel"] = orig["channel"]
                    item["source"] = orig["source"]
                    item["title"] = orig["title"]
                    item["link"] = orig["link"]
                    item["extra"] = orig["extra"]
                    item["is_high_priority"] = compute_high_priority(item)
                    results.append(item)

    results = deduplicate_findings(results, past_events, client, working_model)
    return results


# --- HTML E-POSTA RAPORU OLUŞTURMA ---
def build_email_html(findings, official_updates, stats):
    today_str = datetime.now(TR_TZ).strftime("%d.%m.%Y")

    domestic_high = [f for f in findings if f["channel"] == "domestic" and f["is_high_priority"]]
    domestic_norm = [f for f in findings if f["channel"] == "domestic" and not f["is_high_priority"]]
    foreign_items = [f for f in findings if f["channel"] == "foreign"]
    social_items = [f for f in findings if f["channel"] == "social"]

    sec_num = 0
    sections_html = []

    def next_num():
        nonlocal sec_num
        sec_num += 1
        return sec_num

    def make_news_rows(items, badge_color):
        rows = ""
        for item in items:
            extra_html = f"<br><small style='color:#00695c; font-weight:bold;'>{item['extra']}</small>" if item.get("extra") else ""
            rows += f"""
            <tr>
                <td style="padding:10px; border:1px solid #ddd; white-space:nowrap; vertical-align:top;">
                    <span style="background:{badge_color}; color:#fff; padding:3px 7px; border-radius:4px; font-weight:bold; font-size:12px;">
                        {item['sk_code']}
                    </span><br>
                    <small style="color:#555;">{item['sk_name']}</small>
                </td>
                <td style="padding:10px; border:1px solid #ddd; vertical-align:top;">
                    <strong>{item['entities']}</strong>
                </td>
                <td style="padding:10px; border:1px solid #ddd; vertical-align:top;">
                    <a href="{item['link']}" style="color:#0056b3; text-decoration:none; font-weight:bold;">{item['title']}</a><br>
                    <small style="color:#555;">Kaynak: {item['source']} — {item['reason']}</small>{extra_html}
                </td>
            </tr>
            """
        return rows

    def add_news_section(title, color, bg_header, items, badge_color):
        if not items:
            return
        n = next_num()
        sections_html.append(f"""
        <h3 style="color:{color}; border-bottom:2px solid {color}; padding-bottom:5px; margin-top:25px;">
            {n}. {title} ({len(items)} Kayıt)
        </h3>
        <table style="border-collapse:collapse; width:100%; font-size:13px; margin-bottom:20px;">
            <thead>
                <tr style="background:{bg_header}; text-align:left;">
                    <th style="padding:10px; border:1px solid #ddd; width:160px;">MASAK Kodu</th>
                    <th style="padding:10px; border:1px solid #ddd; width:220px;">Geçen Şahıs / Kurum</th>
                    <th style="padding:10px; border:1px solid #ddd;">İçerik ve Uyum Özeti</th>
                </tr>
            </thead>
            <tbody>{make_news_rows(items, badge_color)}</tbody>
        </table>
        """)

    if not findings:
        n = next_num()
        sections_html.append(f"""
        <h3 style="color:#2e7d32; border-bottom:2px solid #2e7d32; padding-bottom:5px; margin-top:25px;">
            {n}. Basın ve Sosyal Medya Taraması (0 Kayıt)
        </h3>
        <div style="background:#e8f5e9; border-left:4px solid #2e7d32; padding:10px 14px; font-size:13px; color:#333; margin-bottom:20px;">
            Son 24 saatte taranan ulusal/yurt dışı haber kaynakları ve sosyal medya platformlarında yeni bir uyum riski tespit edilmedi.
        </div>
        """)
    else:
        add_news_section("Yüksek Öncelikli / Kırmızı Alarm (Ulusal Basın)", "#c62828", "#fdecea", domestic_high, "#c62828")

    off_num = next_num()
    if official_updates:
        off_rows = ""
        for u in official_updates:
            off_rows += f"""
            <tr>
                <td style="padding:10px; border:1px solid #ddd; white-space:nowrap; vertical-align:top;">
                    <span style="background:#4a148c; color:#fff; padding:3px 7px; border-radius:4px; font-weight:bold; font-size:11px;">
                        {u['agency']}
                    </span><br>
                    <small style="color:#6a1b9a; font-weight:bold;">{u['status']}</small>
                </td>
                <td style="padding:10px; border:1px solid #ddd; vertical-align:top;">
                    <strong>{u['entity']}</strong>
                </td>
                <td style="padding:10px; border:1px solid #ddd; vertical-align:top;">
                    <a href="{u['link']}" style="color:#0056b3; text-decoration:none; font-weight:bold;">Resmi Kayıt / Duyuru Bağlantısı</a><br>
                    <small style="color:#555;">{u['detail']}</small>
                </td>
            </tr>
            """
        sections_html.append(f"""
        <h3 style="color:#4a148c; border-bottom:2px solid #4a148c; padding-bottom:5px; margin-top:25px;">
            {off_num}. Resmi Kurum Arananlar &amp; Yaptırım Listeleri — Sadece TR Bağlantılı ({len(official_updates)} Yeni Güncelleme)
        </h3>
        <table style="border-collapse:collapse; width:100%; font-size:13px; margin-bottom:20px;">
            <thead>
                <tr style="background:#f3e5f5; text-align:left;">
                    <th style="padding:10px; border:1px solid #ddd; width:180px;">Kurum / Liste</th>
                    <th style="padding:10px; border:1px solid #ddd; width:220px;">Kişi / Kuruluş</th>
                    <th style="padding:10px; border:1px solid #ddd;">Detay ve Resmi Link</th>
                </tr>
            </thead>
            <tbody>{off_rows}</tbody>
        </table>
        """)
    else:
        sections_html.append(f"""
        <h3 style="color:#4a148c; border-bottom:2px solid #4a148c; padding-bottom:5px; margin-top:25px;">
            {off_num}. Resmi Kurum Arananlar &amp; Yaptırım Listeleri — Sadece TR Bağlantılı (0 Yeni Güncelleme)
        </h3>
        <div style="background:#f3e5f5; border-left:4px solid #4a148c; padding:10px 14px; font-size:13px; color:#333; margin-bottom:20px;">
            Resmî Gazete / MASAK Malvarlığı Dondurma Kararları, T.C. İçişleri Terör Arananlar, FBI Wanted, INTERPOL (Red &amp; UN Notices), BM Güvenlik Konseyi, OFAC SDN, UK Sanctions, NCA Most Wanted, AB Mali Yaptırımlar ve Kanada Sanctions listeleri kontrol edildi; son 24 saatte Türkiye veya Türk vatandaşı bağlantılı <strong>yeni bir kayıt eklenmedi.</strong>
        </div>
        """)

    if findings:
        add_news_section("Yurt Dışı Basın — Türkiye / Türk Vatandaşı Bağlantılı Vakalar", "#00695c", "#e0f2f1", foreign_items, "#00695c")
        add_news_section("Sosyal Medya & Çevrim İçi Platformlar (X, Reddit, YouTube, TikTok, Instagram, Şikayetvar, Ekşi)", "#e65100", "#fff3e0", social_items, "#e65100")
        add_news_section("Diğer Şüphe Kategorileri (Ulusal Basın)", "#1565c0", "#e8f0fe", domestic_norm, "#1565c0")

    body_sections = "".join(sections_html)

    return f"""
    <html>
    <body style="font-family: Arial, sans-serif; color:#222; line-height:1.5;">
        <h2 style="color:#0b3d91;">Günlük MASAK İstihbarat &amp; Olumsuz Medya Raporu — {today_str}</h2>
        <div style="background:#f8f9fa; border:1px solid #e0e0e0; padding:12px; border-radius:6px; font-size:13px; margin-bottom:20px;">
            <strong>Tarama Özeti:</strong>
            Ulusal Basın Adayı: <strong>{stats['domestic']}</strong> |
            Yurt Dışı Basın Adayı: <strong>{stats['foreign']}</strong> |
            Sosyal Medya/Platform: <strong>{stats['social']}</strong> |
            Resmi Liste (TR) Yeni Kayıt: <strong>{len(official_updates)}</strong> |
            Net Raporlanan Risk: <strong>{len(findings) + len(official_updates)}</strong>
        </div>
        {body_sections}
        <hr style="margin-top:30px; border:none; border-top:1px solid #eee;">
        <p style="font-size:11px; color:#888;">
            Kapsam: Ulusal Haber ve Ekonomi Basını, Yurt Dışı Basın (TR Bağlantılı), Sosyal Medya (X, Instagram, TikTok, YouTube, LinkedIn, Reddit, Şikayetvar, Ekşi Sözlük) ve Resmi Listeler — Sadece Türkiye/Türk Vatandaşı Bağlantılı (Resmî Gazete/MASAK, T.C. İçişleri, FBI, INTERPOL, BM, OFAC, UK/NCA, AB, Kanada).
        </p>
    </body>
    </html>
    """


def send_email(html_content, total_count):
    today_str = datetime.now(TR_TZ).strftime("%d.%m.%Y")
    recipients = [addr.strip() for addr in RECIPIENT_EMAIL.split(",") if addr.strip()]

    msg = MIMEMultipart("alternative")
    msg["Subject"] = f"[MASAK İstihbarat Raporu] {today_str} — {total_count} Kritik Kayıt Tespit Edildi"
    msg["From"] = SMTP_USER
    msg["To"] = ", ".join(recipients)
    msg.attach(MIMEText(html_content, "html", "utf-8"))

    with smtplib.SMTP_SSL("smtp.gmail.com", 465) as server:
        server.login(SMTP_USER, SMTP_PASSWORD)
        server.sendmail(SMTP_USER, recipients, msg.as_string())
    print(f"E-posta başarıyla gönderildi -> {', '.join(recipients)}")


def main():
    seen_data = load_seen()
    today_iso = datetime.now(TR_TZ).strftime("%Y-%m-%d")

    seen_urls = set() if IS_MANUAL_RUN else set(seen_data["urls"])
    # Manuel tekrar çalıştırmada bugünün kayıtlarını geçmiş engeline sokma, sadece önceki günleri kontrol et
    past_events = [
        ev for ev in seen_data.get("recent_events", [])
        if ev.get("date") != today_iso
    ]

    if IS_MANUAL_RUN:
        print("Manuel tetikleme algılandı: Son 24 saatlik haberler baştan taranıyor...")

    domestic = fetch_domestic_news(seen_urls)
    foreign = fetch_foreign_news(seen_urls)
    social = fetch_social_media(seen_urls)
    official_updates, web_official_candidates, updated_official_ids = fetch_official_lists(
        seen_data["official_ids"], seen_urls
    )

    raw_all_candidates = domestic + foreign + social + web_official_candidates
    filtered_candidates = pre_deduplicate_candidates(raw_all_candidates)

    stats = {
        "domestic": len(domestic),
        "foreign": len(foreign),
        "social": len(social),
    }

    all_findings = analyze_all_items(filtered_candidates, past_events)

    news_findings = []
    for f in all_findings:
        if f["channel"] == "official_web":
            official_updates.append({
                "agency": f["source"],
                "status": "RESMİ DUYURU / KARAR",
                "entity": f["entities"] if "Detay incelenmeli" not in f["entities"] else f["title"],
                "detail": f["reason"],
                "link": f["link"],
            })
        else:
            news_findings.append(f)

    total_reported = len(news_findings) + len(official_updates)
    print(
        f"Rapor özeti -> Ham Aday: {len(raw_all_candidates)}, Tekil Aday: {len(filtered_candidates)}, Raporlanan: {total_reported}"
    )

    html_out = build_email_html(news_findings, official_updates, stats)
    send_email(html_out, total_reported)

    # Hafızayı güncelle (URL'ler + Resmi ID'ler + Son 6 Günlük Olay Özeti)
    seen_data["urls"].extend([c["link"] for c in raw_all_candidates if c.get("link")])
    seen_data["official_ids"] = updated_official_ids
    todays_events = [
        {"date": today_iso, "entities": f["entities"], "title": f["title"]}
        for f in news_findings
    ]
    seen_data["recent_events"] = past_events + todays_events
    save_seen(seen_data)


if __name__ == "__main__":
    main()
