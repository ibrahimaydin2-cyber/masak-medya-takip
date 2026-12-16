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

HIGH_PRIORITY_CODES = {
    "SK-02", "SK-12", "SK-22", "SK-23", "SK-28",
    "SK-29", "SK-30", "SK-32", "SK-35", "SK-37"
}
HIGH_PRIORITY_KEYWORDS = [
    "masak", "milyar", "ödeme kuruluşu", "elektronik para", "fintech",
    "pos tefeci", "hesap kiralama", "iban kiralama", "kripto", "malvarlığı dondur",
    "mal varlığı dondur", "kayyım", "kayyum", "sahte yatırım", "forex",
    "bahis", "kumar", "kara para", "karapara", "aklama", "terör", "finansman"
]

# Çalışma sırasında hata veren / veri döndürmeyen kaynaklar (e-postada uyarı olarak gösterilir)
SOURCE_WARNINGS = []


def warn_source(name, detail):
    msg = f"{name}: {detail}"
    print(f"KAYNAK UYARISI -> {msg}")
    SOURCE_WARNINGS.append(msg)

JUNK_PATTERNS = [
    "kredi kartı aidat", "otomatik paket", "kaba tutum", "numara kime ait",
    "şikayetleri -", "reel by ", "dask poliçe", "tv+ ve superonline",
    "kronor, i ", "rancid turkey", "turkey hill", "roast turkey", "wild turkey",
    "thanksgiving", "turkey recipe", "f-35", "s-400", "eurofighter", "nato summit"
]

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

GENERIC_CRIME_ROOTS = {
    "opera", "şüphe", "suphe", "gözal", "gozal", "tutuk", "yakal",
    "merke", "ildek", "soruş", "sorus", "kişin", "kisin", "zanlı",
    "zanli", "ekiple", "polis", "janda", "adliy", "mahke", "karar",
    "düzen", "duzen", "ilişk", "ilisk", "kapsa", "suçla", "sucla"
}

# Konu kelimeleri: farklı şehirlerdeki farklı operasyonlarda da geçtikleri için
# "aynı olay" kararında tek başına kanıt sayılmazlar.
TOPIC_ROOTS = {
    "yasa", "dışı", "disi", "yasad", "bahis", "kumar", "sanal", "kara", "para", "karap",
    "aklam", "masak", "terör", "teror", "finan", "uyuşt", "uyust", "kaçak", "kacak",
    "dolan", "tefec", "rüşve", "rusve", "zimme", "sahte", "kripto", "yatır", "yatir",
    "örgüt", "orgut", "çete", "cetes", "çetes", "vurgu", "milyo", "milya",
    "lira", "liral", "kilo", "ele", "geçir", "gecir", "isim", "açıkl", "acikl",
    "kişi", "kişil", "kisi", "baskı", "adres", "ilde", "ilçe", "gözal", "tutuk",
}

# Zorunlu Gemini JSON Şemaları (Tırnak hatası ve paket kaybını %100 önler)
ANALYSIS_RESPONSE_SCHEMA = types.Schema(
    type=types.Type.ARRAY,
    items=types.Schema(
        type=types.Type.OBJECT,
        properties={
            "item_code": types.Schema(type=types.Type.STRING),
            "sk_code": types.Schema(type=types.Type.STRING),
            "sk_name": types.Schema(type=types.Type.STRING),
            "entities": types.Schema(type=types.Type.STRING),
            "clean_headline": types.Schema(type=types.Type.STRING),
            "reason": types.Schema(type=types.Type.STRING),
        },
        required=["item_code", "sk_code", "sk_name", "entities", "clean_headline", "reason"],
    ),
)

DEDUP_RESPONSE_SCHEMA = types.Schema(
    type=types.Type.OBJECT,
    properties={
        "keep_ids": types.Schema(
            type=types.Type.ARRAY,
            items=types.Schema(type=types.Type.STRING),
        )
    },
    required=["keep_ids"],
)

# 1. ULUSAL BASIN SORGULARI
DOMESTIC_QUERIES = [
    '("pos tefeciliği" OR "tefeci operasyonu" OR "tefecilik operasyonu" OR "lisanssız ödeme" OR "hesap kiralama" OR "IBAN kiralama" OR "yasa dışı fatura ödeme" OR "hawala") when:1d',
    '("yasa dışı bahis" OR "yasadışı bahis" OR "sanal bahis" OR "sanal kumar" OR "bahis operasyonu" OR "7258 sayılı kanun") when:1d',
    '("terörizmin finansmanı" OR "terörün finansmanı" OR "mal varlığı donduruldu" OR "mal varlıkları donduruldu" OR "malvarlıkları donduruldu" OR "malvarlığı dondurma" OR "malvarlığının dondurulması" OR "finans yapılanması" OR "7262 sayılı kanun") when:1d',
    '("MASAK" OR "kara para aklama" OR "kara para" OR "suç gelirlerini aklama" OR "naylon fatura" OR "borsa manipülasyonu" OR "SPK suç duyurusu" OR "hileli iflas" OR "kayyım atandı") when:1d',
    '("nitelikli dolandırıcılık" OR "dolandırıcılık operasyonu" OR "siber operasyon" OR "oltalama" OR "sazan sarmalı" OR "saadet zinciri" OR "ponzi" OR "kripto para vurgunu" OR "sahte yatırım") when:1d',
    '("rüşvet operasyonu" OR "rüşvet" OR "zimmet" OR "ihaleye fesat" OR "evrakta sahtecilik" OR "resmi belgede sahtecilik" OR "sahte para" OR "sigorta dolandırıcılığı" OR "SGK dolandırıcılığı") when:1d',
    '("uyuşturucu operasyonu" OR "göçmen kaçakçılığı" OR "insan ticareti" OR "fuhuş operasyonu" OR "organ ticareti" OR "çocuk müstehcenliği") when:1d',
    '("silah kaçakçılığı" OR "tarihi eser kaçakçılığı" OR "gümrük kaçakçılığı" OR "hayali ihracat" OR "altın kaçakçılığı" OR "akaryakıt kaçakçılığı" OR "kaçak sigara") when:1d',
    '("organize suç örgütü" OR "suç örgütüne operasyon" OR "yeni nesil suç örgütü" OR "şantaj çetesi" OR "yağma çetesi" OR "kırmızı bülten" OR "izinsiz yardım toplama") when:1d',
]

# 2. YURT DIŞI BASIN SORGULARI
# 2. YURT DIŞI BASIN SORGULARI (Google 32 kelime sınırına tam uyumlu)
FOREIGN_QUERIES = [
    '("Turkish citizen" OR "Turkish national" OR "Turkish businessman" OR "Turkish company") ("money laundering" OR "fraud" OR "sanctions" OR "bribery") when:2d',
    '("Turkish man" OR "Turkish woman" OR "Turkish suspect" OR "Turkish crime boss") ("arrested" OR "indicted" OR "extradited" OR "cocaine" OR "smuggling") when:2d',
    '("Turkey" OR "Türkiye" OR "Turkish") ("illegal betting" OR "Curacao" OR "Curaçao" OR "OFAC" OR "sanctions evasion" OR "terrorist financing") when:2d',
    '("Turkey-based" OR "Istanbul-based" OR "Turkish") ("FBI" OR "Interpol" OR "Europol" OR "frozen assets" OR "ponzi" OR "crypto scam") when:2d',
    '(site:justice.gov OR site:europol.europa.eu OR site:occrp.org OR site:igamingbusiness.com OR site:balkaninsight.com) ("Turkey" OR "Türkiye" OR "Turkish") when:7d',
]

# 3. SOSYAL MEDYA SORGULARI (İsim/Platform/İfşa Odaklı)
SOCIAL_GOOGLE_QUERIES = [
    ("X (Twitter)", '(site:x.com OR site:twitter.com) ("MASAK" OR "yasa dışı bahis" OR "kara para" OR "IBAN kiralama" OR "hesap kiralama" OR "POS tefeciliği") when:1d'),
    ("Instagram / TikTok", '(site:instagram.com OR site:tiktok.com) ("yasa dışı bahis" OR "IBAN kiralama" OR "hesap kiralama" OR "POS tefeciliği" OR "sazan sarmalı" OR "MASAK raporu") when:1d'),
    ("Sosyal Medya Liste / İfşa", '(site:x.com OR site:twitter.com OR site:instagram.com) ("IŞİD listesi" OR "terör listesi" OR "haksız oturum" OR "sahte ikamet" OR "arananlar listesi") when:1d'),
    ("YouTube / LinkedIn", '(site:youtube.com OR site:linkedin.com) ("MASAK raporu" OR "kara para soruşturması" OR "yasa dışı bahis operasyonu" OR "kripto vurgunu" OR "malvarlığı donduruldu") when:1d'),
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


def is_turkish_ofac_individual(remarks):
    """OFAC gerçek kişi kayıtlarında Rus/İran vb. yabancı uyrukluları eler; sadece Türk vatandaşı/doğumluları kabul eder."""
    if not remarks:
        return False
    if re.search(r"\b(nationality|citizen)\s+(turkey|türkiye|turkiye|turkish)\b", remarks, re.I):
        return True
    if re.search(r"\b(Passport|National ID|Identification|Tax ID)[^;]*\((Turkey|Türkiye|Turkiye)\)", remarks, re.I):
        return True
    if re.search(
        r"\bPOB\s+[^;]*\b(turkey|türkiye|turkiye|istanbul|ankara|izmir|antalya|mersin|adana|gaziantep|bursa|diyarbakir|hatay|trabzon|konya|kayseri|samsun)\b",
        remarks,
        re.I,
    ):
        # Doğum yeri Türkiye olsa bile açıkça başka ülke vatandaşı yazıyorsa ve Türkiye vatandaşı değilse ele
        if re.search(r"\bnationality\s+(?!turkey|türkiye|turkiye|turkish)\w+", remarks, re.I):
            return False
        return True
    return False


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
    text = re.sub(r"[\x00-\x1f\x7f]", " ", text)
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"https?://\S+", "", text)
    text = re.sub(r"\bwww\.\S+", "", text)
    text = re.sub(r"#\S+", "", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def strip_source_suffix(title):
    parts = title.rsplit(" - ", 1)
    return parts[0].strip() if len(parts) == 2 and len(parts[1]) < 45 else title


def extract_snippet(entry, clean_headline):
    raw_sum = entry.get("summary") or entry.get("description") or ""
    cleaned = strip_source_suffix(clean_title(raw_sum))
    if not cleaned or cleaned.lower() == clean_headline.lower():
        return ""
    if cleaned.lower().startswith(clean_headline.lower()):
        cleaned = cleaned[len(clean_headline):].strip(" -—:|.")
    return cleaned[:220]


def domain_matches(url_str, domain_list):
    if not url_str:
        return False
    host = urllib.parse.urlparse(url_str).netloc.lower()
    if not host:
        host = url_str.lower()
    return any(host == d or host.endswith("." + d) for d in domain_list)


def normalize_sk_code(code):
    """'SK-22: Yasa dışı bahis', 'SK22', ' sk-5 ' gibi değerleri 'SK-22' / 'SK-05' biçimine getirir."""
    m = re.search(r"SK\s*-?\s*(\d{1,2})", str(code or ""), re.I)
    return f"SK-{int(m.group(1)):02d}" if m else str(code or "").strip()


def compute_high_priority(item):
    if normalize_sk_code(item.get("sk_code")) in HIGH_PRIORITY_CODES:
        return True
    combined = f"{item.get('title', '')} {item.get('reason', '')} {item.get('entities', '')}".lower()
    return any(kw in combined for kw in HIGH_PRIORITY_KEYWORDS)


def extract_event_signature(text):
    """Türkçe ek farklarını aşmak için 5 harfli kelime kökleri ve sayılardan olay imzası üretir."""
    lower = text.replace("İ", "i").replace("I", "ı").lower()
    nums = set(re.findall(r"\b\d{1,6}\b", lower))
    words = {
        w[:5] for w in re.findall(r"[a-zçğıöşü]{4,}", lower)
        if w[:5] not in GENERIC_CRIME_ROOTS and w[:5] not in TOPIC_ROOTS
    }
    return words, nums


def is_same_event_signature(sig_a, sig_b):
    """İki olay imzası aynı olayı mı anlatıyor? Ortak konu kelimeleri (bahis, kara para...)
    tek başına yeterli değildir; şehir/isim/kurum gibi ayırt edici kelimeler ortak olmalıdır."""
    words_a, nums_a = sig_a
    words_b, nums_b = sig_b
    if len(words_a) < 2 or len(words_b) < 2:
        return False
    # İki metinde de sayı varsa ve hiçbir sayı uyuşmuyorsa farklı operasyondur
    if nums_a and nums_b and not (nums_a & nums_b):
        return False
    common = words_a & words_b
    if len(common) < 2:
        return False
    overlap_min = len(common) / min(len(words_a), len(words_b))
    overlap_max = len(common) / max(len(words_a), len(words_b))
    if overlap_min >= 0.75 and overlap_max >= 0.4:
        return True
    if (nums_a & nums_b) and len(common) >= 3 and overlap_min >= 0.5:
        return True
    return False


def is_same_past_event(item, past_events):
    """Geçmiş 15 günde raporlanmış bir haberin Instagram/sosyal medya kopyası olup olmadığını Python'da yakalar."""
    cur_sig = extract_event_signature(f"{item.get('title', '')} {item.get('entities', '')}")
    for ev in past_events:
        ev_sig = extract_event_signature(f"{ev.get('title', '')} {ev.get('entities', '')}")
        if is_same_event_signature(cur_sig, ev_sig):
            return True
    return False


def pre_deduplicate_candidates(items, past_events):
    unique_items = []
    seen_sigs = []

    for item in items:
        core = strip_source_suffix(item["title"]).lower()
        if any(pat in core for pat in JUNK_PATTERNS):
            continue
        if len(re.findall(r"\w{3,}", core)) < 3:
            continue
        if is_same_past_event(item, past_events):
            continue

        sig = extract_event_signature(core)
        if any(is_same_event_signature(sig, s) for s in seen_sigs):
            continue
        seen_sigs.append(sig)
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
    seen_data["urls"] = list(dict.fromkeys(seen_data["urls"]))[-4500:]
    seen_data["official_ids"] = list(dict.fromkeys(seen_data["official_ids"]))[-6000:]
    cutoff_date = (datetime.now(TR_TZ) - timedelta(days=15)).strftime("%Y-%m-%d")
    seen_data["recent_events"] = [
        ev for ev in seen_data.get("recent_events", [])
        if ev.get("date", "") >= cutoff_date
    ][-350:]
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

    editions = [
        ("hl=en&gl=US&ceid=US:en", FOREIGN_QUERIES),
        ("hl=en-GB&gl=GB&ceid=GB:en", FOREIGN_QUERIES[:3]),
    ]

    for edition_params, query_list in editions:
        for query in query_list:
            max_h = 168 if "site:" in query else 54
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
                if matched_in_query >= 10:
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
            if not is_recent_entry(entry, max_hours=36):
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


# --- 4. RESMİ LİSTELER (GERÇEK KİŞİLERDE SADECE TÜRK VATANDAŞI, KURUMLARDA TÜRKİYE ŞİRKETİ) ---
def fetch_official_lists(seen_official_ids, seen_urls):
    has_v3_baseline = "baseline_tr_v3" in seen_official_ids
    known_tr_ids = {x for x in seen_official_ids if x.startswith("trv3_")} if has_v3_baseline else set()

    updates = []
    web_official_candidates = []

    # 1) FBI Wanted API (Sadece Uyruğu Turkish veya Doğum Yeri Türkiye olanlar)
    try:
        for page in [1, 2]:
            r = requests.get(
                f"https://api.fbi.gov/wanted/v1/list?pageSize=50&page={page}",
                headers=HTTP_HEADERS,
                timeout=15,
            )
            if r.status_code != 200:
                warn_source("FBI Wanted API", f"HTTP {r.status_code}")
                break
            for item in r.json().get("items", []):
                title = (item.get("title") or "").strip()
                if not title:
                    continue
                nats = [str(n).lower() for n in (item.get("nationalities") or [])]
                pob = item.get("place_of_birth") or ""

                is_tr_person = ("turkish" in nats) or ("turkey" in nats) or is_strictly_tr_related(pob)
                if not is_tr_person:
                    continue

                uid = f"trv3_fbi_{item.get('uid', '')}"
                if uid not in known_tr_ids:
                    known_tr_ids.add(uid)
                    pub_date = item.get("publication") or item.get("modified") or ""
                    if has_v3_baseline or is_recent_iso_date(pub_date, days=5):
                        subjects = ", ".join(item.get("subjects") or ["Aranan Şahıs"])
                        desc = clean_title(item.get("description") or "")[:180]
                        updates.append({
                            "agency": "FBI Wanted (Türk Vatandaşı)",
                            "status": "YENİ EKLENDİ",
                            "entity": title,
                            "detail": f"Kategori: {subjects} — {desc}",
                            "link": item.get("url", "https://www.fbi.gov/wanted"),
                        })
    except Exception as e:
        warn_source("FBI Wanted API", str(e)[:150])

    # 2) INTERPOL Red Notices & UN Special Notices (Sadece TR Uyruklu Vatandaşlar)
    try:
        interpol_endpoints = [
            ("INTERPOL Red Notice (Türk Vatandaşı)", "https://ws-public.interpol.int/notices/v1/red?nationality=TR&resultPerPage=40"),
            ("INTERPOL-UN Special Notice (Türk Vatandaşı)", "https://ws-public.interpol.int/notices/v1/un?nationality=TR&resultPerPage=40"),
        ]
        for label, i_url in interpol_endpoints:
            r = requests.get(i_url, headers=HTTP_HEADERS, timeout=15)
            if r.status_code != 200:
                warn_source(label, f"HTTP {r.status_code} (INTERPOL bulut/GitHub IP'lerini sıkça engeller)")
            else:
                notices = r.json().get("_embedded", {}).get("notices", [])
                for n in notices:
                    nats = n.get("nationalities") or []
                    if "TR" not in nats:
                        continue
                    name = f"{n.get('forename') or ''} {n.get('name') or ''}".strip()
                    if not name:
                        continue
                    eid = f"trv3_interpol_{n.get('entity_id', '')}"
                    if eid not in known_tr_ids:
                        known_tr_ids.add(eid)
                        if has_v3_baseline:
                            dob = n.get("date_of_birth", "-")
                            updates.append({
                                "agency": label,
                                "status": "YENİ BÜLTEN",
                                "entity": name,
                                "detail": f"Uyruk: {', '.join(nats)} | Doğum: {dob}",
                                "link": "https://www.interpol.int/How-we-work/Notices/Red-Notices/View-Red-Notices",
                            })
    except Exception as e:
        warn_source("INTERPOL API", str(e)[:150])

    # 3) BM (UN) Consolidated Sanctions XML (Bireylerde Sadece TR Uyruk/Doğum/Belge, Kurumlarda TR Adres)
    try:
        r = requests.get("https://scsanctions.un.org/resources/xml/en/consolidated.xml", headers=HTTP_HEADERS, timeout=25)
        if r.status_code != 200:
            warn_source("BM (UN) Konsolide Liste", f"HTTP {r.status_code}")
        else:
            root = ET.fromstring(r.content)
            for tag in ["INDIVIDUAL", "ENTITY"]:
                for node in root.findall(f".//{tag}"):
                    if tag == "INDIVIDUAL":
                        nat_text = " ".join(v.text or "" for v in node.findall(".//NATIONALITY/VALUE"))
                        pob_text = " ".join(node.find(".//INDIVIDUAL_PLACE_OF_BIRTH").itertext()) if node.find(".//INDIVIDUAL_PLACE_OF_BIRTH") is not None else ""
                        doc_text = " ".join(node.find(".//INDIVIDUAL_DOCUMENT").itertext()) if node.find(".//INDIVIDUAL_DOCUMENT") is not None else ""
                        if not is_strictly_tr_related(f"{nat_text} {pob_text} {doc_text}"):
                            continue
                    else:
                        full_entity_text = " ".join(node.itertext())
                        if not is_strictly_tr_related(full_entity_text):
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
        warn_source("BM (UN) Konsolide Liste", str(e)[:150])

    # 4) OFAC SDN (Bireylerde Sadece Türk Vatandaşı/Doğumlu; Şirketlerde Türkiye Adresli Kuruluşlar)
    try:
        tr_ofac_addresses = {}
        r_add = requests.get("https://www.treasury.gov/ofac/downloads/add.csv", headers=HTTP_HEADERS, timeout=25)
        if r_add.status_code == 200:
            for row in csv.reader(io.StringIO(r_add.text)):
                if len(row) >= 5 and row[4].strip().lower() in {"turkey", "türkiye", "turkiye"}:
                    ent_id = row[0].strip()
                    city_info = clean_title(row[3])
                    tr_ofac_addresses[ent_id] = f"{city_info}, Türkiye".strip(", ")

        if r_add.status_code != 200:
            warn_source("OFAC add.csv", f"HTTP {r_add.status_code}")
        r_sdn = requests.get("https://www.treasury.gov/ofac/downloads/sdn.csv", headers=HTTP_HEADERS, timeout=25)
        if r_sdn.status_code != 200:
            warn_source("OFAC SDN", f"HTTP {r_sdn.status_code}")
        else:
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

                if sdn_type.lower() == "individual":
                    # Rus, İran, Suriye vb. yabancı vatandaşları kesin olarak ele
                    if not is_turkish_ofac_individual(remarks):
                        continue
                    addr_note = ""
                else:
                    # Şirket / Kuruluş / Gemi ise Türkiye adresli veya Türkiye bağlantılı olmalı
                    if ent_num not in tr_ofac_addresses and not is_strictly_tr_related(f"{sdn_name} {remarks}"):
                        continue
                    addr_note = f" | Konum: {tr_ofac_addresses[ent_num]}" if ent_num in tr_ofac_addresses else ""

                uid = f"trv3_ofac_{ent_num}"
                if uid not in known_tr_ids:
                    known_tr_ids.add(uid)
                    if has_v3_baseline:
                        updates.append({
                            "agency": "OFAC SDN Yaptırım Listesi (TR)",
                            "status": "YENİ EKLENDİ",
                            "entity": sdn_name,
                            "detail": f"Tür: {sdn_type} | Program: {program}{addr_note} — {remarks[:180]}",
                            "link": "https://sanctionssearch.ofac.treas.gov/",
                        })
    except Exception as e:
        warn_source("OFAC SDN", str(e)[:150])

    # 5) UK Sanctions List
    try:
        feed = feedparser.parse("https://www.gov.uk/government/publications/the-uk-sanctions-list.atom")
        if not feed.entries:
            warn_source("UK Sanctions List", "Atom akışı boş/erişilemedi")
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
        warn_source("UK Sanctions List", str(e)[:150])

    # 6) Kanada Sanctions Listesi
    try:
        r = requests.get(
            "https://www.international.gc.ca/world-monde/assets/office_docs/international_relations-relations_internationales/sanctions/sema-lmes.xml",
            headers=HTTP_HEADERS,
            timeout=25,
        )
        if r.status_code != 200:
            warn_source("Kanada Sanctions", f"HTTP {r.status_code}")
        else:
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
        warn_source("Kanada Sanctions", str(e)[:150])

    # 7A) Yurt İçi Resmi Duyurular (Resmî Gazete / MASAK & T.C. İçişleri)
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
            warn_source(agency_name, str(e)[:150])

    # 7B) Yurt Dışı Resmi Duyurular (NCA, AB Konseyi, ABD Hazine)
    intl_official_queries = [
        ("NCA (UK) Most Wanted", 'site:nationalcrimeagency.gov.uk ("Turkish citizen" OR "Turkish national" OR "Turkey") ("most wanted" OR "arrested" OR "extradited" OR "smuggling" OR "fraud") when:7d'),
        ("EU Financial Sanctions", 'site:consilium.europa.eu/en/press/press-releases ("sanctions" OR "restrictive measures") ("Turkey" OR "Türkiye" OR "Turkish") when:7d'),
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
            warn_source(agency_name, str(e)[:150])

    saved_ids = ["baseline_tr_v3"] + sorted(known_tr_ids)
    return updates, web_official_candidates, saved_ids


# --- GEMINI AI ANALİZ KATMANI (ŞEMA GARANTİLİ VE BÖLEREK KURTARMALI) ---
def call_gemini_with_fallback(client, prompt, schema, preferred_model=None):
    ordered_models = []
    if preferred_model:
        ordered_models.append(preferred_model)
    for m in MODEL_CANDIDATES:
        if m not in ordered_models:
            ordered_models.append(m)

    for attempt in range(2):
        for model_name in ordered_models:
            try:
                response = client.models.generate_content(
                    model=model_name,
                    contents=prompt,
                    config=types.GenerateContentConfig(
                        response_mime_type="application/json",
                        response_schema=schema,
                        temperature=0.0,
                        max_output_tokens=8192,
                    ),
                )
                if response and response.text:
                    return json.loads(response.text), model_name
            except Exception as e:
                err_str = str(e)
                print(f"Model {model_name} uyarısı (Deneme {attempt + 1}): {err_str}")
                if "429" in err_str or "RESOURCE_EXHAUSTED" in err_str or "503" in err_str:
                    time.sleep(8)
                else:
                    time.sleep(2)
        time.sleep(10)
    return None, None


def build_analysis_prompt(batch):
    lines = []
    for c in batch:
        snip_part = f" | Detay: {c['snippet']}" if c.get("snippet") else ""
        lines.append(
            f"[{c['item_code']}] Kanal: {c['channel']} | Kaynak: {c['source']} | Başlık: {c['title']}{snip_part}"
        )
    items_text = "\n".join(lines)

    return f"""
Sen bir Ödeme ve Elektronik Para Kuruluşunda (Paycell) çalışan kıdemli MASAK Uyum (Compliance) Uzmanısın.
Aşağıdaki ulusal haber, yurt dışı haber, sosyal medya ve resmi duyuru kayıtlarını incele. Amacımız müşteri kabul (KYC), yaptırım taraması ve şüpheli işlem (ŞİB) süreçlerinde risk teşkil eden; hakkında güncel adli operasyon, gözaltı, tutuklama, iddianame, soruşturma, MASAK raporu, malvarlığı dondurma, yaptırım listesine eklenme, sızdırılan suç/terör/sahte ikamet listeleri, yasa dışı bahis/POS tefeciliği/hesap kiralama şebekesi bulunan TÜRK VATANDAŞLARINI, TÜRKİYE MERKEZLİ ŞİRKETLERİ ve TÜRKİYE İÇİ SUÇ AĞLARINI tespit etmektir.

KESİN ELEME KURALLARI:
1. YABANCI ŞAHIS ENGELİ: Havalimanında yakalanan isimsiz yabancı uyruklu yolcuları/turistleri ('Bahreyn'den gelen yabancı yolcu', 'Çinli yolcu' vb.) ve Türkiye ile doğrudan Türk vatandaşı veya Türk şirketi sanık bağı olmayan yabancı ülke vatandaşlarının davalarını (ör. Azerbaycan'da sadece Türkiye aktarmalı uçakla geldiği için yargılanan yabancılar, Rus/İran vatandaşları) KESİNLİKLE ELE.
2. YURT DIŞI BASIN (channel: foreign): Yalnızca somut bir TÜRK VATANDAŞI, TÜRK ŞİRKETİ veya somut isimli bir TÜRK FİNANS KURULUŞU hakkında adli operasyon, tutuklama, yaptırım veya mali suç soruşturması varsa seç. Somut şirket/banka/şahıs ismi içermeyen genel jeopolitik yorumları ('ABD yaptırımları Türk bankalarını hedef alıyor' gibi soyut makaleleri) ve mali/organize suç boyutu olmayan bireysel adi suçları (ör. restoran önünde cinayete teşebbüs, bireysel kavga) KESİNLİKLE ELE.
3. SOSYAL MEDYA (channel: social):
   - Sadece baş harf içeren rutin GBT/karakol haberlerini ('Şüpheli B.', 'V.S. GBT sorgusu' vb.) KESİNLİKLE ELE.
   - Somut ve YENİ bir adli/idari gelişme (gözaltı, tutuklama, iddianame, soruşturma açılması, mahkeme kararı, MASAK/Resmî Gazete kararı, yaptırım) içermeyen paylaşımları KESİNLİKLE ELE: kişisel şikayet/eleştiri/çağrı tweetleri ('neden yaptırım uygulanmıyor?' gibi), eski davaları özetleyen 'X'in milyonları nereye gitti?' tarzı video/yorum içerikleri ve dedikodu niteliğindeki iddialar.
   - Açık bir şahıs, şirket, belediye, fenomen/yayıncı, yasa dışı bahis sitesi, kripto/finans platformu veya suç örgütü İSMİ içermeyen sıradan isimsiz Instagram/X ajans kopyalarını ('X ilde dolandırıcılık operasyonu: Y gözaltı' gibi zaten ulusal gazetelerde çıkan genel haber sayfası paylaşımlarını) KESİNLİKLE ELE. (Not: Ulusal Basın yani 'domestic' kanalındaki isimsiz emniyet operasyonları KALACAKTIR, bu kural sadece 'social' kanalı içindir.)
4. GENEL GÜRÜLTÜ ENGELİ: Geçmiş yıllardaki kapanmış olayların belgesellerini, aktif adli işlem içermeyen siyasi polemikleri, rutin aylık/yıllık istatistik bültenlerini, deprem/orman yangını/trafik kazası haberlerini ve bireysel tüketici/fatura/aidat şikayetlerini KESİNLİKLE ELE.
5. ÇIKTI KURALLARI:
   - "item_code": Seçtiğin kaydın başındaki KOD_XXXX değerini BİREBİR kopyala.
   - "entities": Metinde geçen şahıs, şirket, bahis sitesi veya örgüt adını yaz. İsim açıklanmamışsa (domestic operasyonlarda) hedef grubu kısaca belirtip '(İsim açıklanmadı)' ekle (ör. '19 Futbolcu ve 5 Hakem (İsim açıklanmadı)').
   - "clean_headline": Kayıt 'social' kanalındaysa uzun veya yarım kesilmiş paylaşım metnini en fazla 95 karakterlik düzgün, tam cümleli tek satır Türkçe haber başlığına dönüştür. Diğer kanallarda orijinal başlığı koru.
   - "reason": Başlıkla birebir örtüşen 1 cümlelik net Türkçe uyum riski özeti yaz.

MASAK KATEGORİLERİ:
{MASAK_CATEGORIES_TEXT}

İNCELENECEK KAYITLAR:
{items_text}
"""


def process_batch_safely(client, batch, working_model):
    prompt = build_analysis_prompt(batch)
    parsed, used_model = call_gemini_with_fallback(client, prompt, ANALYSIS_RESPONSE_SCHEMA, working_model)

    # Paket herhangi bir nedenle başarısız olursa paketi ikiye bölerek kurtar (Ulusal Basın asla kaybolmaz)
    if parsed is None:
        if len(batch) > 3:
            mid = len(batch) // 2
            print(f"Paket ikiye bölünerek kurtarılıyor ({len(batch)} -> {mid} + {len(batch) - mid})...")
            time.sleep(4)
            left_res, m1 = process_batch_safely(client, batch[:mid], working_model)
            time.sleep(4)
            right_res, m2 = process_batch_safely(client, batch[mid:], m1 or working_model)
            return left_res + right_res, (m2 or m1 or working_model)
        # Kurtarılamayan kayıtlar sessizce kaybolmasın: işaretle, ertesi gün tekrar denensin
        for c in batch:
            c["_analysis_failed"] = True
        return [], working_model

    batch_results = []
    if isinstance(parsed, list):
        code_map = {c["item_code"]: c for c in batch}
        for item in parsed:
            if not isinstance(item, dict):
                continue
            raw_code = str(item.get("item_code", "")).strip().strip("[]")
            orig = code_map.get(raw_code)
            if orig:
                item["sk_code"] = normalize_sk_code(item.get("sk_code"))
                display_title = orig["title"]
                if orig["channel"] == "social" and item.get("clean_headline"):
                    cleaned_hl = clean_title(item["clean_headline"])
                    if len(cleaned_hl) >= 15:
                        display_title = cleaned_hl

                item["channel"] = orig["channel"]
                item["source"] = orig["source"]
                item["title"] = display_title
                item["raw_title"] = orig["title"]
                item["link"] = orig["link"]
                item["extra"] = orig["extra"]
                item["is_high_priority"] = compute_high_priority(item)
                batch_results.append(item)

    return batch_results, (used_model or working_model)


def deduplicate_findings(results, past_events, client, working_model):
    if not results:
        return results

    # Önce Python seviyesinde geçmiş 15 gün kontrolü yap
    results = [r for r in results if not is_same_past_event(r, past_events)]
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
            [f"- ({ev.get('date')}) {ev.get('entities')} | {ev.get('title')}" for ev in past_events[-100:]]
        )

    prompt = f"""
Aşağıda bugünkü MASAK uyum raporuna aday kayıtlar ve SON 15 GÜNDE ZATEN RAPORLANMIŞ eski vakaların listesi yer alıyor.

GÖREVLERİN:
1. GÜNLER ARASI TEKRAR ENGELİ: Aday kayıtlardan biri SON 15 GÜNDE ZATEN RAPORLANMIŞ bir olayı (ör. günler önce gazetede çıkan bir operasyon veya tutuklama haberinin bugün sosyal medyada tekrar paylaşılması) anlatıyorsa ve yeni bir adli aşama yoksa o kaydı ÇIKAR.
2. BUGÜN İÇİ TEKİLLEŞTİRME: Aynı olayı anlatan birden fazla kayıt varsa sadece en kapsamlı 1 tanesini tut (öncelikle 'domestic' kanalını tercih et).
3. SON KALİTE KONTROLÜ:
   - Yabancı uyruklu isimsiz yolcuları ve Türkiye vatandaşı / Türkiye şirketi sanığı bulunmayan yabancı ülke haberlerini,
   - Somut kurum/şahıs adı içermeyen genel yorum yazılarını,
   - Sosyal medyada (channel: social) somut şahıs, şirket, bahis sitesi veya örgüt adı içermeyen (sadece baş harf 'V.S.', 'Şüpheli B.' veya isimsiz genel operasyon tekrarı olan) kayıtları ÇIKAR.

SON 15 GÜNDE ZATEN RAPORLANAN VAKALAR:
{past_text}

BUGÜNKÜ ADAY KAYITLAR:
{summary_lines}

Yalnızca raporda KALMASI GEREKEN kayıtların kodlarını keep_ids listesinde döndür.
"""
    time.sleep(4)
    parsed, _ = call_gemini_with_fallback(client, prompt, DEDUP_RESPONSE_SCHEMA, working_model)
    if not isinstance(parsed, dict) or "keep_ids" not in parsed:
        return results

    keep_set = {str(x).strip().strip("[]") for x in parsed.get("keep_ids", [])}
    kept = [r for r in results if r["_dedup_id"] in keep_set]
    # Yüksek öncelikli ulusal basın kaydı tekilleştirmede tamamen yok olmasın
    if results and not kept:
        kept = [r for r in results if r["channel"] == "domestic" and r.get("is_high_priority")]
    return kept


def analyze_all_items(all_items, past_events):
    if not all_items:
        return []

    for idx, item in enumerate(all_items, start=1001):
        item["item_code"] = f"KOD_{idx}"

    client = genai.Client(api_key=GEMINI_API_KEY)
    results = []
    working_model = None

    batch_size = 18
    for i in range(0, len(all_items), batch_size):
        if i > 0:
            time.sleep(5)
        batch = all_items[i:i + batch_size]
        batch_res, working_model = process_batch_safely(client, batch, working_model)
        results.extend(batch_res)

    failed = [c for c in all_items if c.get("_analysis_failed")]
    if failed:
        warn_source(
            "Gemini AI analizi",
            f"{len(failed)} / {len(all_items)} aday analiz edilemedi (kota/model hatası). "
            "Bu kayıtlar 'görüldü' olarak işaretlenmedi, sonraki çalışmada tekrar denenecek.",
        )

    results = deduplicate_findings(results, past_events, client, working_model)
    return results


# --- HTML E-POSTA RAPORU OLUŞTURMA (SABİT 1-2-3-4-5 SIRALAMALI) ---
def is_official_freeze_news(item):
    """Basında/sosyal medyada çıkan Resmî Gazete / MASAK malvarlığı dondurma kararları
    2. bölüme (Resmi Kurum & Yaptırım) taşınır; 4./5. bölümde kaybolmaz."""
    text = f"{item.get('title', '')} {item.get('reason', '')}".lower()
    freeze = re.search(r"mal\s?varlı\w*\s+(dondur|donduruldu)|dondurulması kararı|terör listesi", text)
    official = re.search(r"resm[iî] gazete|masak|cumhurbaşkanı kararı|7262|6415", text)
    return bool(freeze and official)


def build_email_html(findings, official_updates, stats):
    today_str = datetime.now(TR_TZ).strftime("%d.%m.%Y")

    domestic_high = [f for f in findings if f["channel"] == "domestic" and f["is_high_priority"]]
    domestic_norm = [f for f in findings if f["channel"] == "domestic" and not f["is_high_priority"]]
    foreign_items = [f for f in findings if f["channel"] == "foreign"]
    social_items = [f for f in findings if f["channel"] == "social"]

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

    def render_fixed_news_section(sec_no, title, color, bg_header, items, badge_color, empty_msg):
        if not items:
            return f"""
            <h3 style="color:{color}; border-bottom:2px solid {color}; padding-bottom:5px; margin-top:25px;">
                {sec_no}. {title} (0 Kayıt)
            </h3>
            <div style="background:{bg_header}; border-left:4px solid {color}; padding:10px 14px; font-size:13px; color:#333; margin-bottom:20px;">
                {empty_msg}
            </div>
            """
        return f"""
        <h3 style="color:{color}; border-bottom:2px solid {color}; padding-bottom:5px; margin-top:25px;">
            {sec_no}. {title} ({len(items)} Kayıt)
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
        """

    def render_official_section():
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
            return f"""
            <h3 style="color:#4a148c; border-bottom:2px solid #4a148c; padding-bottom:5px; margin-top:25px;">
                2. Resmi Kurum Arananlar &amp; Yaptırım Listeleri — Türk Vatandaşı / Türkiye Şirketi ({len(official_updates)} Yeni Güncelleme)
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
            """
        return """
        <h3 style="color:#4a148c; border-bottom:2px solid #4a148c; padding-bottom:5px; margin-top:25px;">
            2. Resmi Kurum Arananlar &amp; Yaptırım Listeleri — Türk Vatandaşı / Türkiye Şirketi (0 Yeni Güncelleme)
        </h3>
        <div style="background:#f3e5f5; border-left:4px solid #4a148c; padding:10px 14px; font-size:13px; color:#333; margin-bottom:20px;">
            Resmî Gazete / MASAK Malvarlığı Dondurma Kararları, T.C. İçişleri Terör Arananlar, FBI Wanted, INTERPOL (Red &amp; UN Notices), BM Güvenlik Konseyi, OFAC SDN, UK Sanctions, NCA Most Wanted, AB Mali Yaptırımlar ve Kanada Sanctions listeleri kontrol edildi (erişilemeyen kaynaklar varsa raporun başında uyarı olarak listelenir); son 24 saatte Türk vatandaşı veya Türkiye merkezli kuruluş bağlantılı <strong>yeni bir kayıt eklenmedi.</strong>
        </div>
        """

    warnings_html = ""
    if SOURCE_WARNINGS:
        li = "".join(f"<li>{html.escape(w)}</li>" for w in SOURCE_WARNINGS)
        warnings_html = f"""
        <div style="background:#fff8e1; border:1px solid #ffb300; padding:10px 14px; font-size:12px; color:#5d4037; margin-bottom:20px; border-radius:6px;">
            <strong>⚠ Tarama Uyarıları:</strong> Aşağıdaki kaynaklar bu çalışmada hata verdi veya veri döndürmedi.
            Bu nedenle ilgili bölümlerdeki "0 kayıt" ifadeleri bu kaynaklar için kesin değildir.
            <ul style="margin:6px 0 0 18px; padding:0;">{li}</ul>
        </div>
        """

    # Her gün sabit 1 -> 2 -> 3 -> 4 -> 5 sıralaması (asla kaymaz)
    body_sections = warnings_html + (
        render_fixed_news_section(
            1,
            "Yüksek Öncelikli / Kırmızı Alarm (Ulusal Basın)",
            "#c62828",
            "#fdecea",
            domestic_high,
            "#c62828",
            "Son 24 saatte ulusal basında yüksek öncelikli (yasa dışı bahis, kara para, MASAK, terör finansmanı, yüksek hacimli vurgun) yeni bir vaka tespit edilmedi.",
        )
        + render_official_section()
        + render_fixed_news_section(
            3,
            "Yurt Dışı Basın — Türk Vatandaşı / Türkiye Bağlantılı Vakalar",
            "#00695c",
            "#e0f2f1",
            foreign_items,
            "#00695c",
            "Yurt dışı haber kaynakları tarandı; son 24 saatte doğrudan Türk vatandaşı veya Türkiye merkezli şirket bağlantılı yeni bir mali/organize suç vakası tespit edilmedi.",
        )
        + render_fixed_news_section(
            4,
            "Sosyal Medya &amp; Çevrim İçi Platformlar (X, Reddit, YouTube, TikTok, Instagram, Şikayetvar, Ekşi)",
            "#e65100",
            "#fff3e0",
            social_items,
            "#e65100",
            "Sosyal medya ve çevrim içi platformlar tarandı; son 24 saatte ulusal basın harici somut isim/platform içeren yeni bir ifşa veya uyum riski tespit edilmedi.",
        )
        + render_fixed_news_section(
            5,
            "Diğer Şüphe Kategorileri (Ulusal Basın)",
            "#1565c0",
            "#e8f0fe",
            domestic_norm,
            "#1565c0",
            "Son 24 saatte diğer MASAK öncül suç kategorilerinde ek bir ulusal basın kaydı tespit edilmedi.",
        )
    )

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
            Kapsam: Ulusal Haber ve Ekonomi Basını, Yurt Dışı Basın (TR Bağlantılı), Sosyal Medya (X, Instagram, TikTok, YouTube, LinkedIn, Reddit, Şikayetvar, Ekşi Sözlük) ve Resmi Listeler — Yalnızca Türk Vatandaşı / Türkiye Şirketi Bağlantılı (Resmî Gazete/MASAK, T.C. İçişleri, FBI, INTERPOL, BM, OFAC, UK/NCA, AB, Kanada).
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
    filtered_candidates = pre_deduplicate_candidates(raw_all_candidates, past_events)

    stats = {
        "domestic": len(domestic),
        "foreign": len(foreign),
        "social": len(social),
    }

    all_findings = analyze_all_items(filtered_candidates, past_events)

    news_findings = []
    for f in all_findings:
        if f["channel"] == "official_web" or is_official_freeze_news(f):
            official_updates.append({
                "agency": f["source"],
                "status": "RESMİ DUYURU / KARAR",
                "entity": f["entities"] if "İsim açıklanmadı" not in f["entities"] else f["title"],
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

    seen_data["urls"].extend(
        [c["link"] for c in raw_all_candidates if c.get("link") and not c.get("_analysis_failed")]
    )
    seen_data["official_ids"] = updated_official_ids
    todays_events = [
        {
            "date": today_iso,
            "entities": f["entities"],
            "title": f.get("raw_title") or f["title"],
        }
        for f in news_findings
    ]
    seen_data["recent_events"] = past_events + todays_events
    save_seen(seen_data)


if __name__ == "__main__":
    main()
