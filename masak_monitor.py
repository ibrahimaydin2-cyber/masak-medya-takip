import csv
import html
import io
import json
import os
import re
import smtplib
import socket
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

# Tetikleyici türü:
#  - schedule                        -> GitHub zamanlayıcısı (yedek; yoğunlukta saatlerce gecikebilir)
#  - workflow_dispatch + zamanli=true -> dış zamanlayıcı (cron-job.org vb.), normal günlük çalışma gibi davranır
#  - workflow_dispatch (elle)        -> manuel test: son 24 saatlik haberleri baştan tarar
GITHUB_EVENT = os.environ.get("GITHUB_EVENT_NAME", "")
IS_EXTERNAL_SCHEDULED = GITHUB_EVENT == "workflow_dispatch" and os.environ.get("ZAMANLI_TETIK", "").strip().lower() == "true"
IS_MANUAL_RUN = GITHUB_EVENT == "workflow_dispatch" and not IS_EXTERNAL_SCHEDULED

SEEN_FILE = "seen_news.json"
TR_TZ = timezone(timedelta(hours=3))
RUN_STARTED = datetime.now(TR_TZ)
# Bu saatten (TSİ) sonra başlayan günlük çalışmalarda mailde "geç üretildi" notu gösterilir
LATE_RUN_HOUR = 10
# Takılan bağlantı tüm çalışmayı kilitlemesin (feedparser/urllib varsayılan olarak sonsuz bekler)
socket.setdefaulttimeout(45)
GEMINI_TIMEOUT_MS = 180_000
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
    "paturkey.com", "trt.net.tr", "gazeteduvar.com.tr", "yeniakit.com.tr",
    "star.com.tr", "aksam.com.tr",
    # Türkiye merkezli teknoloji/haber siteleri (yurt dışı basın sayılmaz)
    "shiftdelete.net", "webtekno.com", "donanimhaber.com", "chip.com.tr", "log.com.tr"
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

# Kırmızı alarm (1. bölüm) ölçek eşikleri — uyum ekibinin risk iştahına göre buradan ayarlanır
HP_MIN_PROVINCES = 5        # 5+ ilde eşzamanlı operasyon
HP_MIN_DETAINEES = 40       # 40+ gözaltı / tutuklama / şüpheli
HP_MIN_TRY_MILLION = 100    # 100 milyon TL üzeri vurgun
HP_MIN_FX_MILLION = 3       # 3 milyon USD/EUR üzeri vurgun

# Resmi kaynak sel koruması: referans (baseline) sonrası tek çalışmada bundan fazla "yeni" TR kaydı
# çıkarsa dosya formatı değişmiş sayılır, kayıtlar basılmaz, yeniden referans alınır.
UK_FLOOD_LIMIT = 15
INTERPOL_FLOOD_LIMIT = 10
UK_MIN_HEALTHY_IDS = 500    # UK dosyası en az bu kadar benzersiz kayıt içermiyorsa ayrıştırma sağlıksız sayılır

# Çalışma sırasında hata veren / veri döndürmeyen kaynaklar (e-postada uyarı olarak gösterilir)
SOURCE_WARNINGS = []
# Kaynak sağlık kaydı: bu çalışmada GERÇEKTEN başarıyla taranan kaynaklar (ad -> kısa not)
SOURCE_OK = {}
# Bu çalışmada hata veren kaynaklar (ad -> hata ayrıntısı)
SOURCE_FAILED = {}

# 2. bölümde "kontrol edildi / edilemedi" listesinde gösterilen resmi kaynaklar (mailde bu sırayla)
OFFICIAL_SOURCE_NAMES = [
    "Resmî Gazete / MASAK Kararı (duyuru araması)",
    "T.C. İçişleri Terör Arananlar (duyuru araması)",
    "FBI Wanted API",
    "INTERPOL Red/UN Notices",
    "INTERPOL Kırmızı Bülten (basın taraması — dolaylı)",
    "BM (UN) Konsolide Liste",
    "OFAC SDN",
    "UK Sanctions List (FCDO)",
    "NCA (UK) Most Wanted (duyuru araması)",
    "AB Mali Yaptırımlar (AB Konseyi basın bülteni araması)",
    "US Treasury / OFAC Basın Duyuruları (duyuru araması)",
    "Kanada Sanctions",
]

INTERPOL_MANUAL_URL = "https://www.interpol.int/How-we-work/Notices/Red-Notices/View-Red-Notices"
INTERPOL_PRESS_AGENCY = "INTERPOL Kırmızı Bülten (basın üzerinden)"
FREEZE_PRESS_AGENCY = "Resmî Gazete / Mal Varlığı Dondurma (basın üzerinden)"


def resmi_gazete_issue_url(day):
    """Resmî Gazete günlük sayı fihristi (ör. .../eskiler/2026/12/20261226.htm)."""
    return f"https://www.resmigazete.gov.tr/eskiler/{day:%Y}/{day:%m}/{day:%Y%m%d}.htm"


def warn_source(name, detail):
    msg = f"{name}: {detail}"
    print(f"KAYNAK UYARISI -> {msg}")
    SOURCE_WARNINGS.append(msg)
    SOURCE_FAILED[name] = str(detail)
    # Bir kaynak aynı çalışmada hem başarılı hem hatalı görünmesin
    SOURCE_OK.pop(name, None)


def mark_source_ok(name, note=""):
    """Kaynağı 'bugün başarıyla kontrol edildi' olarak işaretler (aynı çalışmada hata verdiyse işaretlemez)."""
    if name in SOURCE_FAILED:
        return
    SOURCE_OK[name] = note


# Google News geçici erişim sınırı (HTTP 429 veya "sorry" sayfasına 302 yönlendirme) için tekrar deneme.
# Toplam bütçe sınırlı: Google uzun süre engellerse çalışma dakikalarca uzamasın.
FEED_RETRY_WAIT_SEC = 20
FEED_RETRY_BUDGET = [8]


def is_rate_limited_feed_error(err):
    e = str(err or "")
    return "HTTP 429" in e or "HTTP 302" in e or "HTTP 503" in e


def parse_feed_checked(url):
    """parse_feed_once + Google geçici sınırında (429/302/503) bekleyip bir kez tekrar dener."""
    entries, err = parse_feed_once(url)
    if err and is_rate_limited_feed_error(err) and FEED_RETRY_BUDGET[0] > 0:
        FEED_RETRY_BUDGET[0] -= 1
        print(f"Google geçici sınır ({err[:40]}); {FEED_RETRY_WAIT_SEC} sn sonra tekrar deneniyor...")
        time.sleep(FEED_RETRY_WAIT_SEC)
        entries, err = parse_feed_once(url)
    if err and is_rate_limited_feed_error(err):
        code = re.search(r"HTTP \d+", err).group(0)
        err = f"{code} (Google geçici erişim sınırı)"
    return entries, err


def parse_feed_once(url):
    """feedparser.parse sarmalayıcısı. (girdiler, hata_metni) döndürür; hata yoksa hata_metni None.
    HTTP 200 + 0 girdi normaldir ("taradı, sonuç yok"); HTTP 4xx/5xx veya ayrıştırılamayan boş yanıt hatadır."""
    try:
        feed = feedparser.parse(url)
    except Exception as e:
        return [], f"istisna: {str(e)[:80]}"
    status = feed.get("status")
    entries = list(feed.get("entries") or [])
    if status is not None and status >= 400:
        return [], f"HTTP {status}"
    if feed.get("bozo") and not entries:
        exc = feed.get("bozo_exception")
        detail = str(exc)[:80] if exc else "ayrıştırılamayan yanıt"
        return [], (f"HTTP {status} / {detail}" if status else f"erişilemedi ({detail})")
    return entries, None


def report_channel_feed_health(label, total_queries, errors):
    """Google News sorgu hatalarını kanal bazında tek uyarıda toplar (sorgu başına uyarı = gürültü)."""
    if errors:
        reasons = sorted(set(errors))
        warn_source(
            label,
            f"{total_queries} sorgudan {len(errors)} tanesi başarısız ({', '.join(reasons)[:120]}); "
            "bu kanalın sonuçları eksik olabilir",
        )
    else:
        mark_source_ok(label, f"{total_queries} sorgu")


def tr_lower(text):
    """Türkçe uyumlu küçük harf (İ->i, I->ı)."""
    return str(text or "").replace("İ", "i").replace("I", "ı").lower()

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
            # Zorlama sınıflandırma engeli: DOGRUDAN = fiil kategorinin tanımına doğrudan giriyor, ZAYIF = benzetme
            "sk_fit": types.Schema(type=types.Type.STRING),
        },
        required=["item_code", "sk_code", "sk_name", "entities", "clean_headline", "reason", "sk_fit"],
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

# Reddit, GitHub Actions IP'lerinden gelen istekleri her gün HTTP 403 ile reddediyor (17-21.12.2026 raporları).
# Bu yüzden Reddit taraması kapalı; tekrar açmak için REDDIT_ENABLED = True yapın.
REDDIT_ENABLED = False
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


TR_COUNTRY_REGEX = re.compile(r"\b(turkey|türkiye|turkiye|turkish|türk)\b", re.IGNORECASE)


def is_tr_country_value(value):
    """Uyruk/ülke alanı Türkiye mi? 'Turkmenistan', 'Turks and Caicos' gibi değerler eşleşmez."""
    if not value:
        return False
    cleaned = tr_lower(value)
    for phrase in FALSE_TR_PHRASES:
        cleaned = cleaned.replace(phrase, " ")
    return bool(TR_COUNTRY_REGEX.search(cleaned))


def is_turkish_person(nationalities_text, pob_text="", doc_text=""):
    """Gerçek kişilerde yalnız Türk vatandaşı: uyruk alanı doluysa ve Türkiye içermiyorsa (doğum yeri
    Türkiye olsa bile) RET; uyruk Türkiye ise KABUL; uyruk boşsa doğum yeri / belge Türkiye ise KABUL."""
    nat = (nationalities_text or "").strip()
    if nat:
        return is_tr_country_value(nat)
    return is_strictly_tr_related(f"{pob_text or ''} {doc_text or ''}")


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


# Haber sitelerinin başlığa eklediği kuyruklar ("- Güncel Haberler", "| Video videosunu izle | Son Dakika Haberleri" ...)
TITLE_TAIL_RE = re.compile(
    r"(?:\s*[|\-–]\s*(?:video videosunu izle|son dakika haberleri|güncel haberler|yerel haberler|"
    r"magazin haberleri|son dakika|haberler))+\s*$"
    r"|\s+(?:İhlas Haber Ajansı|IHA)\s*$",
    re.IGNORECASE,
)


# Başlık başındaki gürültü: "SON DAKİKA... ", "SON DAKİKA | ", "Isparta Haberleri - "
TITLE_HEAD_RE = re.compile(
    r"^\s*(?:son\s+dak[iİIı]ka(?:\s+haber(?:i|leri)?)?\s*[|.…!:\-–]*\s*)+"
    r"|^\s*[A-ZÇĞİÖŞÜ][a-zçğıöşü]+\s+Haberleri\s*[-–|]\s*",
    re.IGNORECASE,
)


def strip_source_suffix(title):
    parts = title.rsplit(" - ", 1)
    out = parts[0].strip() if len(parts) == 2 and len(parts[1]) < 45 else title
    cleaned = TITLE_TAIL_RE.sub("", out).strip()
    cleaned_head = TITLE_HEAD_RE.sub("", cleaned).strip()
    if len(cleaned_head) >= 15:
        cleaned = cleaned_head
    return cleaned if len(cleaned) >= 15 else out


def display_title(title, limit=170):
    """Mailde çok uzun (alt başlıkları birleşmiş) başlıkları kelime sınırında kısaltır."""
    t = str(title or "")
    if len(t) <= limit:
        return t
    cut = t[:limit].rsplit(" ", 1)[0].rstrip(" ,;:-–")
    return cut + "…"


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


def official_sk_name(code, fallback=""):
    """SK kodunun resmi adını MASAK_CATEGORIES_TEXT tablosundan döndürür (Gemini'nin karıştırdığı adları düzeltir)."""
    for line in MASAK_CATEGORIES_TEXT.strip().splitlines():
        k, _, name = line.partition(":")
        if k.strip() == code:
            return name.strip()
    return fallback


def normalize_sk_code(code):
    """'SK-22: Yasa dışı bahis', 'SK22', ' sk-5 ' gibi değerleri 'SK-22' / 'SK-05' biçimine getirir."""
    m = re.search(r"SK\s*-?\s*(\d{1,2})", str(code or ""), re.I)
    return f"SK-{int(m.group(1)):02d}" if m else str(code or "").strip()


def parse_tr_number(num_str):
    """'1.250' -> 1250, '2,5' -> 2.5, '150' -> 150 (Türkçe binlik/ondalık ayırıcıları)."""
    s = str(num_str or "").strip()
    if re.fullmatch(r"\d{1,3}([.,]\d{3})+", s):
        return float(re.sub(r"[.,]", "", s))
    try:
        return float(s.replace(",", "."))
    except ValueError:
        return 0.0


HS_PROVINCE_RE = re.compile(r"\b(\d{1,2})\s*(il|ilde|ili)\b")
HS_DETAINEE_RE = re.compile(
    r"\b(\d{1,3}(?:[.,]\d{3})+|\d{1,4})\s*(?:kişi\w*\s+|şüpheli\w*\s+|zanlı\w*\s+)?(gözaltı|tutukla|şüpheli|zanlı)"
)
HS_AMOUNT_RE = re.compile(
    r"\b(\d{1,3}(?:[.,]\d{3})*(?:[.,]\d+)?)\s*(milyon|milyar)\s*(lira|tl|₺|dolar|usd|euro|avro|€|\$)"
)
HS_OPERATION_RE = re.compile(r"operasyon|gözaltı|tutukla|yakala")
HS_ORG_RE = re.compile(r"suç örgüt|organize suç|çete")
HS_ORG_VIOLENCE_RE = re.compile(r"haraç|silahlı|yağma|tefecilik|kasten öldürme|tehdit")


def is_high_scale_event(item):
    """Ölçülebilir ölçek kuralı (R1-R4): çok illi operasyon, kitlesel gözaltı, yüksek tutar,
    haraç/silahlı organize suç örgütü. SK kodu 'yüksek öncelikli' listede olmasa da kırmızı alarm."""
    text = tr_lower(f"{item.get('title', '')} {item.get('snippet', '')} {item.get('reason', '')}")

    # R1 Çok illi operasyon (genelge vb. operasyonsuz metinler hariç)
    if HS_OPERATION_RE.search(text):
        provinces = [int(m.group(1)) for m in HS_PROVINCE_RE.finditer(text) if 2 <= int(m.group(1)) <= 81]
        if provinces and max(provinces) >= HP_MIN_PROVINCES:
            return True

    # R2 Kitlesel gözaltı / tutuklama
    detainees = [parse_tr_number(m.group(1)) for m in HS_DETAINEE_RE.finditer(text)]
    if detainees and max(detainees) >= HP_MIN_DETAINEES:
        return True

    # R3 Yüksek tutar
    for m in HS_AMOUNT_RE.finditer(text):
        value = parse_tr_number(m.group(1))
        unit, currency = m.group(2), m.group(3)
        if unit == "milyar":
            return True
        if currency in ("lira", "tl", "₺"):
            if value >= HP_MIN_TRY_MILLION:
                return True
        elif value >= HP_MIN_FX_MILLION:
            return True

    # R4 Organize suç örgütü + haraç/silah/yağma
    if HS_ORG_RE.search(text) and HS_ORG_VIOLENCE_RE.search(text):
        return True
    return False


def compute_high_priority(item):
    if normalize_sk_code(item.get("sk_code")) in HIGH_PRIORITY_CODES:
        return True
    combined = f"{item.get('title', '')} {item.get('reason', '')} {item.get('entities', '')}".lower()
    if any(kw in combined for kw in HIGH_PRIORITY_KEYWORDS):
        return True
    # Ölçek kuralı yalnızca ulusal basında bölüm seçimi için kullanılır
    return item.get("channel") == "domestic" and is_high_scale_event(item)


_TR_MONTHS = "ocak|şubat|mart|nisan|mayıs|haziran|temmuz|ağustos|eylül|ekim|kasım|aralık"
STAT_PERIOD_RE = re.compile(
    r"\b(?:son\s+)?(?:bir|\d+)\s+(?:ay|hafta|yıl)(?:da|ta|dır|lık)\b"
    r"|\bgeçen\s+(?:ay|hafta|yıl)\b"
    r"|\bson\s+(?:ay|hafta|yıl)(?:da|larda)\b"
    rf"|\b(?:{_TR_MONTHS})\s+ay(?:ı|ında)\b"
    r"|\b(?:yıl|yılın)\s+(?:başından|içinde)\b"
    r"|\byılbaşından\s+bu\s+yana\b"
    r"|\b\d{4}\s+yılında\b"
    rf"|\b(?:{_TR_MONTHS})[- ](?:{_TR_MONTHS})\s+döneminde\b"
)
STAT_TOTAL_RE = re.compile(
    r"\b\d+\s+(?:\w+\s+){0,3}operasyon(?:u|lar|larda)?\s+(?:yapıldı|düzenlendi|gerçekleştirildi)"
    r"|\b\d+\s+operasyon(?:da|lar|larda|a)?\b"
    r"|\boperasyonlarda\s+\d+"
    r"|\bbilanço(?:su)?\b"
    r"|\b(?:toplam|toplamda)\s+\d+"
)


def is_statistics_summary(text):
    """'Sivas'ta bir ayda 18 göçmen kaçakçılığı operasyonu yapıldı' gibi dönemsel istatistik özetleri.
    Dönem ifadesi VE toplam ifadesi birlikte aranır ('Bir ayda 3 kez dolandırılan...' elenmez)."""
    low = tr_lower(text)
    return bool(STAT_PERIOD_RE.search(low) and STAT_TOTAL_RE.search(low))


YEAR_RECAP_RE = re.compile(
    r"\b\d{4}\s*['’`]?\s*(?:dan|den|tan|ten)\s+kalanlar"
    r"|\byılın\s+(?:özeti|en\s+çok\s+konuşulan|öne\s+çıkan|damgasını\s+vuran)"
    r"|\byıl(?:ın|a)?\s+damga\s+vuran"
    r"|\bgeride\s+(?:kalan|bıraktığımız)\s+(?:yıl|\d{4})"
    r"|\b\d{4}\s*['’`]?\s*(?:da|de|ta|te)\s+(?:neler\s+oldu|yaşananlar|gündeme\s+damga)"
    r"|\b\d{4}\s+yılının\s+(?:özeti|en\s+çok|öne\s+çıkan)"
    r"|\byıl\s+sonu\s+(?:özeti|değerlendirme)"
)


def is_year_end_recap(text):
    """'2026'dan kalanlar | ...', 'Yılın en çok konuşulan davaları' gibi yıl sonu derleme haberleri
    yeni olay değildir (olay zaten aylar önce raporlanmıştır)."""
    return bool(YEAR_RECAP_RE.search(tr_lower(text or "")))


NO_STAGE_ACTOR_RE = re.compile(r"\b(avukat\w*|müdafi\w*|savunma\w*)")
NO_STAGE_REQUEST_RE = re.compile(r"\b(istedi|talep etti|talebinde bulundu|itiraz etti)\b")
NEW_STAGE_RE = re.compile(
    r"gözaltı|tutukla|yakala|ele geçir|iddianame|hüküm|karar\w*\s+verdi|mahkum edildi|mahkûm edildi"
    r"|hapis cezası|el kon|kayyum|kayyım|operasyon"
)


def is_no_new_stage(text):
    """Yalnızca avukat/sanık talebi-itirazı içeren, YENİ adli işlem barındırmayan haber mi?"""
    low = tr_lower(text)
    return bool(NO_STAGE_ACTOR_RE.search(low) and NO_STAGE_REQUEST_RE.search(low) and not NEW_STAGE_RE.search(low))


def is_weak_sk_fit(item):
    """Gemini 'sk_fit=ZAYIF' dediyse (zorlama sınıflandırma) True. Alan yok/tanınmıyorsa kayıt tutulur."""
    val = str(item.get("sk_fit") or "").strip().replace("İ", "I").upper()
    return val == "ZAYIF"


def is_unnamed_social(item):
    """Sosyal kanalda isim içermeyen (boş veya '(İsim açıklanmadı)') kayıtlar."""
    ent = tr_lower(item.get("entities", "")).strip()
    return (not ent) or ("isim açıklanmadı" in ent) or ent in {"-", "yok", "bilinmiyor"}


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
        # Dönemsel istatistik özetleri (aylık/yıllık operasyon bilançoları) somut operasyon değildir
        if item.get("channel") in ("domestic", "social") and is_statistics_summary(core):
            print(f"İstatistik özeti elendi: {item['title'][:90]}")
            continue
        if item.get("channel") in ("domestic", "social") and is_year_end_recap(core):
            print(f"Yıl sonu derlemesi elendi: {item['title'][:90]}")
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
    # baseline_* işaretleri asla kırpılmaz (kırpılırsa ertesi gün tüm resmi liste "yeni" diye basılır)
    all_ids = list(dict.fromkeys(seen_data["official_ids"]))
    markers = [x for x in all_ids if str(x).startswith("baseline_")]
    others = [x for x in all_ids if not str(x).startswith("baseline_")]
    seen_data["official_ids"] = markers + others[-6000:]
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

    feed_errors = []
    for query in DOMESTIC_QUERIES:
        encoded_q = urllib.parse.quote(query)
        rss_url = f"https://news.google.com/rss/search?q={encoded_q}&hl=tr&gl=TR&ceid=TR:tr"
        entries, err = parse_feed_checked(rss_url)
        if err:
            feed_errors.append(err)

        matched_in_query = 0
        for entry in entries:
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

    report_channel_feed_health("Google News – Ulusal Basın", len(DOMESTIC_QUERIES), feed_errors)
    return candidates


# --- 2. YURT DIŞI BASIN TARAMASI ---
def fetch_foreign_news(seen_urls):
    candidates = []
    seen_in_run = set(seen_urls)

    editions = [
        ("hl=en&gl=US&ceid=US:en", FOREIGN_QUERIES),
        ("hl=en-GB&gl=GB&ceid=GB:en", FOREIGN_QUERIES[:3]),
    ]

    feed_errors = []
    total_queries = 0
    for edition_params, query_list in editions:
        for query in query_list:
            max_h = 168 if "site:" in query else 54
            encoded_q = urllib.parse.quote(query)
            rss_url = f"https://news.google.com/rss/search?q={encoded_q}&{edition_params}"
            total_queries += 1
            entries, err = parse_feed_checked(rss_url)
            if err:
                feed_errors.append(err)

            matched_in_query = 0
            for entry in entries:
                if not is_recent_entry(entry, max_hours=max_h):
                    continue
                link = entry.get("link", "")
                source_href = getattr(entry, "source", {}).get("href", "").lower()
                # Kaynak alan adı boşsa haber linkinin alan adı da kontrol edilir
                if domain_matches(source_href, EXCLUDED_FOREIGN_DOMAINS) or (
                    not source_href and domain_matches(link, EXCLUDED_FOREIGN_DOMAINS)
                ):
                    continue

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

    report_channel_feed_health("Google News – Yurt Dışı Basın", total_queries, feed_errors)
    return candidates


# --- 3. SOSYAL MEDYA & ÇEVRİM İÇİ PLATFORMLAR ---
def fetch_social_media(seen_urls):
    candidates = []
    seen_in_run = set(seen_urls)

    feed_errors = []
    for platform_label, query in SOCIAL_GOOGLE_QUERIES:
        encoded_q = urllib.parse.quote(query)
        rss_url = f"https://news.google.com/rss/search?q={encoded_q}&hl=tr&gl=TR&ceid=TR:tr"
        entries, err = parse_feed_checked(rss_url)
        if err:
            feed_errors.append(err)

        for entry in entries[:12]:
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
                "platform": platform_label,
                "source": source_title,
                "title": title,
                "snippet": snippet,
                "link": link,
                "extra": ""
            })
        time.sleep(0.7)
    report_channel_feed_health("Google News – Sosyal Medya Aramaları", len(SOCIAL_GOOGLE_QUERIES), feed_errors)

    reddit_errors = []
    if not REDDIT_ENABLED:
        return candidates
    for term in REDDIT_SEARCH_TERMS:
        try:
            q = urllib.parse.quote(term)
            url = f"https://www.reddit.com/search.json?q={q}&sort=top&t=day&limit=8"
            resp = requests.get(url, headers=HTTP_HEADERS, timeout=12)
            if resp.status_code != 200:
                reddit_errors.append(f"HTTP {resp.status_code}")
            else:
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
                        "platform": "Reddit",
                        "source": f"Reddit ({subreddit})",
                        "title": title,
                        "snippet": selftext,
                        "link": permalink,
                        "extra": f"Etkileşim: {score} beğeni, {comments} yorum"
                    })
            time.sleep(1)
        except Exception as e:
            print(f"Reddit tarama uyarısı ({term}): {e}")
            reddit_errors.append(f"istisna: {str(e)[:60]}")

    if reddit_errors:
        warn_source(
            "Reddit",
            f"{len(REDDIT_SEARCH_TERMS)} aramadan {len(reddit_errors)} tanesi başarısız ({', '.join(sorted(set(reddit_errors)))[:120]})",
        )
    else:
        mark_source_ok("Reddit", f"{len(REDDIT_SEARCH_TERMS)} arama")
    return candidates


# --- RESMİ KAYNAK YARDIMCILARI (sel koruması, INTERPOL, UK FCDO) ---
def apply_flood_guard(source_name, new_updates, limit):
    """Referans sonrası tek çalışmada olağandışı sayıda 'yeni' kayıt çıkarsa (format/ID şeması değişmiş
    olabilir) hiçbirini basmaz; ID'ler zaten bilinenlere eklendiği için yeniden referans alınmış olur."""
    if len(new_updates) > limit:
        warn_source(
            source_name,
            f"olağandışı sayıda ({len(new_updates)}) yeni kayıt — dosya formatı değişmiş olabilir, "
            "yeniden referans alındı; manuel kontrol önerilir",
        )
        return []
    return new_updates


INTERPOL_SOURCE_NAME = "INTERPOL Red/UN Notices"
INTERPOL_BASELINE_MARKER = "baseline_interpol_v1"


def fetch_interpol_notices(known_tr_ids):
    """INTERPOL Red & UN bültenleri (yalnız TR uyruklu). Kaynak-özel referans (baseline) işareti yoksa
    ilk başarılı çalışmada hiçbir şey basılmaz; böylece tüm mevcut bültenler bir gün 'YENİ' diye düşmez."""
    headers = {
        **HTTP_HEADERS,
        "Accept": "application/json",
        "Referer": "https://www.interpol.int/",
        "Origin": "https://www.interpol.int",
    }
    endpoints = [
        ("INTERPOL Red Notice (Türk Vatandaşı)", "https://ws-public.interpol.int/notices/v1/red?nationality=TR&resultPerPage=40"),
        ("INTERPOL-UN Special Notice (Türk Vatandaşı)", "https://ws-public.interpol.int/notices/v1/un?nationality=TR&resultPerPage=40"),
    ]
    has_baseline = INTERPOL_BASELINE_MARKER in known_tr_ids
    new_updates = []
    errors = []
    statuses = []
    tr_count = 0

    for label, start_url in endpoints:
        page_url = start_url
        pages_ok = 0
        err = None
        visited = set()
        while page_url and pages_ok < 5 and page_url not in visited:
            visited.add(page_url)
            try:
                r = requests.get(page_url, headers=headers, timeout=15)  # tek deneme; 403'te tekrar yok
            except Exception as e:
                err = f"bağlantı hatası: {str(e)[:80]}"
                break
            if r.status_code != 200:
                statuses.append(r.status_code)
                err = f"HTTP {r.status_code}"
                break
            try:
                data = r.json()
                notices = (data.get("_embedded") or {}).get("notices") or []
            except Exception:
                err = "JSON ayrıştırılamadı"
                break
            pages_ok += 1
            for n in notices:
                nats = n.get("nationalities") or []
                if "TR" not in nats:
                    continue
                name = f"{n.get('forename') or ''} {n.get('name') or ''}".strip()
                if not name:
                    continue
                tr_count += 1
                eid = f"trv3_interpol_{n.get('entity_id', '')}"
                if eid in known_tr_ids:
                    continue
                known_tr_ids.add(eid)
                if has_baseline:
                    new_updates.append({
                        "agency": label,
                        "status": "YENİ BÜLTEN",
                        "entity": name,
                        "detail": f"Uyruk: {', '.join(nats)} | Doğum: {n.get('date_of_birth') or '-'}",
                        "link": INTERPOL_MANUAL_URL,
                    })
            next_href = (((data.get("_links") or {}).get("next")) or {}).get("href")
            page_url = next_href or None
        if pages_ok == 0:
            errors.append(f"{label.split(' (')[0]}: {err}")
        elif err:
            print(f"INTERPOL sayfalama uyarısı ({label}): {err} — {pages_ok} sayfa okundu")

    if errors:
        if 403 in statuses:
            detail = (
                "HTTP 403 — INTERPOL, GitHub sunucularının IP adreslerini engelliyor; bu kaynak otomatik "
                "taranamıyor. Kısmi telafi: Kırmızı Bülten basın taraması (2. bölüm). "
                f"Manuel kontrol: {INTERPOL_MANUAL_URL} (Uyruk: Türkiye filtresi)."
            )
        else:
            detail = f"{'; '.join(errors)} — Manuel kontrol: {INTERPOL_MANUAL_URL} (Uyruk: Türkiye filtresi)."
        warn_source(INTERPOL_SOURCE_NAME, detail)

    if not has_baseline:
        # İki uç nokta da başarılıysa referans tamamlanır; aksi hâlde ID'ler sessizce birikir, hiçbir şey basılmaz
        if not errors:
            known_tr_ids.add(INTERPOL_BASELINE_MARKER)
            mark_source_ok(INTERPOL_SOURCE_NAME, f"ilk referans alındı: {tr_count} TR bülteni")
        return []

    new_updates = apply_flood_guard(INTERPOL_SOURCE_NAME, new_updates, INTERPOL_FLOOD_LIMIT)
    if not errors:
        mark_source_ok(INTERPOL_SOURCE_NAME, f"{tr_count} TR bülteni tarandı")
    return new_updates


UK_SOURCE_NAME = "UK Sanctions List (FCDO)"
UK_BASELINE_MARKER = "baseline_uk_fcdo_v1"
UK_CSV_URLS = [
    "https://sanctionslist.fcdo.gov.uk/docs/UK-Sanctions-List.csv",
    "https://docs.fcdo.gov.uk/docs/UK-Sanctions-List.csv",
]
UK_LIST_PAGE = "https://www.gov.uk/government/publications/the-uk-sanctions-list"


def _norm_header(value):
    return re.sub(r"\s+", " ", str(value or "").replace("﻿", "")).strip().lower()


def find_col(headers, *keys, exclude=()):
    """Normalize edilmiş başlıklarda anahtar parçayı içeren ilk sütunun indeksi (sütun sırasına dayanıklı)."""
    for key in keys:
        for i, h in enumerate(headers):
            if key in h and not any(x in h for x in exclude):
                return i
    return None


def parse_uk_sanctions_csv(text):
    """FCDO UK Sanctions List CSV'sini Unique ID bazında gruplar. (kayıtlar, hata) döndürür."""
    if not text or text.lstrip()[:1] == "<":
        return {}, "CSV yerine HTML/boş yanıt döndü"
    rows = list(csv.reader(io.StringIO(text)))
    header_idx = None
    for i, row in enumerate(rows[:10]):
        if any("unique id" in _norm_header(c) for c in row):
            header_idx = i
            break
    if header_idx is None:
        return {}, "başlık satırı ('Unique ID') bulunamadı"
    headers = [_norm_header(h) for h in rows[header_idx]]

    col_id = find_col(headers, "unique id")
    name_cols = [find_col(headers, f"name {n}") for n in range(1, 6)]
    col_name6 = find_col(headers, "name 6")
    if col_name6 is None and not any(c is not None for c in name_cols):
        col_name6 = next(
            (i for i, h in enumerate(headers)
             if h.startswith("name") and not any(x in h for x in ("type", "script", "language", "strength"))),
            None,
        )
    missing = []
    if col_id is None:
        missing.append("Unique ID")
    if col_name6 is None and not any(c is not None for c in name_cols):
        missing.append("Name")
    if missing:
        return {}, f"sütun yapısı değişti: bulunamayan={', '.join(missing)}"

    col_name_type = find_col(headers, "name type")
    col_dtype = find_col(headers, "designation type", "individual, entity", "entity type")
    if col_dtype is None:
        col_dtype = find_col(headers, "type", exclude=("name type", "script", "alias", "id type", "identifier"))
    col_nat = find_col(headers, "nationalit")
    col_cob = find_col(headers, "country of birth")
    col_tob = find_col(headers, "town of birth")
    col_addr_country = find_col(headers, "address country")
    col_regime = find_col(headers, "regime")
    col_date = find_col(headers, "date designated")
    col_passport = find_col(headers, "passport")
    addr_cols = [i for i, h in enumerate(headers) if h.startswith("address line")]

    def val(row, idx):
        return row[idx].strip() if idx is not None and idx < len(row) and row[idx] else ""

    records = {}
    for row in rows[header_idx + 1:]:
        uid = val(row, col_id)
        if not uid:
            continue
        first_parts = [val(row, c) for c in name_cols]
        name = " ".join(x for x in first_parts + [val(row, col_name6)] if x).strip()
        rec = records.setdefault(uid, {
            "uid": uid, "name": "", "primary": False, "type": "", "nat": [], "cob": [],
            "tob": [], "addr_country": [], "addr": [], "regime": "", "date": "", "passport": [],
        })
        is_primary = "primary" in val(row, col_name_type).lower()
        if name and (not rec["name"] or (is_primary and not rec["primary"])):
            rec["name"] = name
            rec["primary"] = rec["primary"] or is_primary
        for key, idx in (("nat", col_nat), ("cob", col_cob), ("tob", col_tob),
                         ("addr_country", col_addr_country), ("passport", col_passport)):
            v = val(row, idx)
            if v and v not in rec[key]:
                rec[key].append(v)
        addr = " ".join(val(row, c) for c in addr_cols if val(row, c))
        if addr and addr not in rec["addr"]:
            rec["addr"].append(addr)
        rec["type"] = rec["type"] or val(row, col_dtype)
        rec["regime"] = rec["regime"] or val(row, col_regime)
        rec["date"] = rec["date"] or val(row, col_date)
    return records, None


def is_uk_tr_record(rec):
    """UK kaydı Türk vatandaşı (gerçek kişi) veya Türkiye merkezli/bağlantılı kuruluş mu?"""
    nat = "; ".join(rec.get("nat") or [])
    rtype = (rec.get("type") or "").lower()
    if "individual" in rtype or (not rtype and nat):
        pob = " ".join((rec.get("cob") or []) + (rec.get("tob") or []))
        return is_turkish_person(nat, pob, " ".join(rec.get("passport") or []))
    if any(is_tr_country_value(c) for c in rec.get("addr_country") or []):
        return True
    return is_strictly_tr_related(f"{rec.get('name', '')} {' '.join(rec.get('addr') or [])}")


def fetch_uk_sanctions(known_tr_ids):
    """UK Sanctions List — FCDO resmi CSV dosyası (isim + uyruk içerir). Atom akışı isim içermediği için
    kullanılmaz. Kaynak-özel referans: ilk başarılı çalışmada hiçbir kayıt 'YENİ' diye basılmaz."""
    records = None
    errors = []
    for url in UK_CSV_URLS:
        host = urllib.parse.urlparse(url).netloc
        try:
            r = requests.get(url, headers=HTTP_HEADERS, timeout=40)
        except Exception as e:
            errors.append(f"{host}: bağlantı hatası {str(e)[:60]}")
            continue
        if r.status_code != 200:
            errors.append(f"{host}: HTTP {r.status_code}")
            continue
        recs, err = parse_uk_sanctions_csv(r.content.decode("utf-8-sig", errors="replace"))
        if err:
            errors.append(f"{host}: {err}")
            continue
        if len(recs) < UK_MIN_HEALTHY_IDS:
            errors.append(f"{host}: yalnızca {len(recs)} kayıt ayrıştırıldı (beklenen ≥ {UK_MIN_HEALTHY_IDS})")
            continue
        records = recs
        break

    if records is None:
        warn_source(
            UK_SOURCE_NAME,
            f"Resmi CSV indirilemedi/ayrıştırılamadı — {'; '.join(errors)}. Manuel kontrol: {UK_LIST_PAGE}",
        )
        return []

    tr_records = [rec for rec in records.values() if is_uk_tr_record(rec)]
    has_baseline = UK_BASELINE_MARKER in known_tr_ids
    new_updates = []
    for rec in tr_records:
        kid = f"trv3_ukfcdo_{rec['uid']}"
        if kid in known_tr_ids:
            continue
        known_tr_ids.add(kid)
        if has_baseline:
            new_updates.append({
                "agency": "UK Sanctions List (TR)",
                "status": "YENİ EKLENDİ",
                "entity": rec["name"] or rec["uid"],
                "detail": (
                    f"Tür: {rec['type'] or '-'} | Rejim: {rec['regime'] or '-'} | "
                    f"Uyruk: {', '.join(rec['nat']) or '-'} | Listeleme: {rec['date'] or '-'}"
                ),
                "link": UK_LIST_PAGE,
            })

    if not has_baseline:
        known_tr_ids.add(UK_BASELINE_MARKER)
        mark_source_ok(UK_SOURCE_NAME, f"ilk referans alındı: {len(tr_records)} TR kaydı")
        if not tr_records:
            warn_source(f"{UK_SOURCE_NAME} veri kontrolü", "TR kaydı bulunamadı — ülke yazımı kontrol edilmeli")
        return []

    new_updates = apply_flood_guard(UK_SOURCE_NAME, new_updates, UK_FLOOD_LIMIT)
    mark_source_ok(UK_SOURCE_NAME, f"{len(records)} kayıt, {len(tr_records)} TR")
    return new_updates


# --- 4. RESMİ LİSTELER (GERÇEK KİŞİLERDE SADECE TÜRK VATANDAŞI, KURUMLARDA TÜRKİYE ŞİRKETİ) ---
def fetch_official_lists(seen_official_ids, seen_urls, manual_run=False):
    has_v3_baseline = "baseline_tr_v3" in seen_official_ids
    # Kaynak-özel referans işaretleri (baseline_uk_fcdo_v1, baseline_interpol_v1) de taşınır
    known_tr_ids = {
        x for x in seen_official_ids if x.startswith("trv3_") or x.startswith("baseline_")
    } if has_v3_baseline else set()
    known_tr_ids.discard("baseline_tr_v3")

    updates = []
    web_official_candidates = []

    # 1) FBI Wanted API (Sadece Uyruğu Turkish veya Doğum Yeri Türkiye olanlar)
    try:
        fbi_pages_ok = 0
        for page in [1, 2]:
            r = requests.get(
                f"https://api.fbi.gov/wanted/v1/list?pageSize=50&page={page}",
                headers=HTTP_HEADERS,
                timeout=15,
            )
            if r.status_code != 200:
                warn_source("FBI Wanted API", f"HTTP {r.status_code}")
                break
            fbi_items = r.json().get("items", [])
            fbi_pages_ok += 1
            for item in fbi_items:
                title = (item.get("title") or "").strip()
                if not title:
                    continue
                nats = [str(n) for n in (item.get("nationalities") or []) if n]
                pob = item.get("place_of_birth") or ""

                # Uyruk doluysa ve Türk değilse (doğum yeri Türkiye olsa bile) ELE
                if not is_turkish_person(", ".join(nats), pob):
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
        if fbi_pages_ok:
            mark_source_ok("FBI Wanted API", f"{fbi_pages_ok} sayfa")
    except Exception as e:
        warn_source("FBI Wanted API", str(e)[:150])

    # 2) INTERPOL Red Notices & UN Special Notices (Sadece TR Uyruklu Vatandaşlar; kaynak-özel referanslı)
    try:
        updates.extend(fetch_interpol_notices(known_tr_ids))
    except Exception as e:
        warn_source(INTERPOL_SOURCE_NAME, str(e)[:150])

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
                        # Uyruk alanı doluysa ve Türkiye içermiyorsa (doğum yeri Türkiye olsa bile) ELE
                        if not is_turkish_person(nat_text, pob_text, doc_text):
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
            mark_source_ok("BM (UN) Konsolide Liste")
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
                            "detail": f"Tür: {'Gerçek kişi' if sdn_type.lower() == 'individual' else ('Kuruluş' if sdn_type in ('', '-0-') else sdn_type)} | Program: {program}{addr_note} — {remarks[:180]}",
                            "link": "https://sanctionssearch.ofac.treas.gov/",
                        })
            mark_source_ok("OFAC SDN")
    except Exception as e:
        warn_source("OFAC SDN", str(e)[:150])

    # 5) UK Sanctions List — FCDO resmi CSV (isimli; kaynak-özel referanslı, sel korumalı)
    try:
        updates.extend(fetch_uk_sanctions(known_tr_ids))
    except Exception as e:
        warn_source(UK_SOURCE_NAME, str(e)[:150])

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
            mark_source_ok("Kanada Sanctions")
    except Exception as e:
        warn_source("Kanada Sanctions", str(e)[:150])

    # 7) Resmi duyuru aramaları (Google News üzerinden; liste taraması DEĞİL, duyuru/haber araması).
    # (durum adı, rapordaki kurum etiketi, sorgu, dil parametreleri, azami yaş saat)
    tr_params = "hl=tr&gl=TR&ceid=TR:tr"
    en_params = "hl=en&gl=US&ceid=US:en"
    official_web_queries = [
        # 7A) Yurt İçi (Resmî Gazete / MASAK & T.C. İçişleri)
        ("Resmî Gazete / MASAK Kararı (duyuru araması)", "Resmî Gazete / MASAK Kararı",
         '(site:resmigazete.gov.tr OR site:masak.hazine.gov.tr) ("malvarlığının dondurulması" OR "mal varlığının dondurulması" OR "6415" OR "7262") when:7d',
         tr_params, 168),
        ("T.C. İçişleri Terör Arananlar (duyuru araması)", "T.C. İçişleri Terör Arananlar",
         '(site:terorarananlar.pol.tr OR site:icisleri.gov.tr) ("terör arananlar" OR "kırmızı kategori" OR "turuncu kategori" OR "gri kategori" OR "malvarlığı dondurma") when:3d',
         tr_params, 168),
        # INTERPOL listesi GitHub IP'lerine kapalı: kısmi telafi olarak Türk basınında kırmızı bülten haberleri
        ("INTERPOL Kırmızı Bülten (basın taraması — dolaylı)", INTERPOL_PRESS_AGENCY,
         '("kırmızı bülten" OR "kırmızı bültenle aranan" OR "Interpol" OR "INTERPOL") ("yakalandı" OR "iade edildi" OR "Türkiye\'ye getirildi" OR "teslim edildi" OR "çıkarıldı") when:2d',
         tr_params, 60),
        # 7B) Yurt Dışı (NCA, AB Konseyi, ABD Hazine)
        ("NCA (UK) Most Wanted (duyuru araması)", "NCA (UK) Most Wanted",
         'site:nationalcrimeagency.gov.uk ("Turkish citizen" OR "Turkish national" OR "Turkey") ("most wanted" OR "arrested" OR "extradited" OR "smuggling" OR "fraud") when:7d',
         en_params, 192),
        ("AB Mali Yaptırımlar (AB Konseyi basın bülteni araması)", "EU Financial Sanctions",
         'site:consilium.europa.eu/en/press/press-releases ("sanctions" OR "restrictive measures") ("Turkey" OR "Türkiye" OR "Turkish") when:7d',
         en_params, 192),
        ("US Treasury / OFAC Basın Duyuruları (duyuru araması)", "US Treasury (OFAC Press)",
         'site:home.treasury.gov ("Turkey" OR "Türkiye" OR "Turkish" OR "Istanbul") ("sanctions" OR "OFAC") when:7d',
         en_params, 192),
    ]
    for status_name, agency_name, oq, lang_params, max_h in official_web_queries:
        try:
            encoded_q = urllib.parse.quote(oq)
            entries, err = parse_feed_checked(f"https://news.google.com/rss/search?q={encoded_q}&{lang_params}")
            if err:
                warn_source(status_name, err)
                continue
            for entry in entries[:6]:
                if not is_recent_entry(entry, max_hours=max_h):
                    continue
                link = entry.get("link", "")
                title = strip_source_suffix(clean_title(entry.get("title", "")))
                oid = f"trv3_weboff_{link}"
                # Manuel yeniden gönderimde (seen_urls boş) duyuru kilidi atlanır: o günün duyuruları tekrar gelir
                already_known = (oid in known_tr_ids) and not manual_run
                if not already_known and link not in seen_urls and title:
                    known_tr_ids.add(oid)
                    web_official_candidates.append({
                        "channel": "official_web",
                        "source": agency_name,
                        "title": title,
                        "snippet": extract_snippet(entry, title),
                        "link": link,
                        "extra": "",
                        "_official_id": oid,
                    })
            mark_source_ok(status_name, f"{len(entries)} sonuç")
        except Exception as e:
            warn_source(status_name, str(e)[:150])

    saved_ids = ["baseline_tr_v3"] + sorted(known_tr_ids - {"baseline_tr_v3"})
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


def make_gemini_client():
    """İstek başına zaman aşımlı Gemini istemcisi (takılan istek çalışmayı saatlerce kilitlemesin).
    Kütüphane sürümü http_options/timeout desteklemiyorsa düz istemciye düşer."""
    try:
        return genai.Client(api_key=GEMINI_API_KEY, http_options=types.HttpOptions(timeout=GEMINI_TIMEOUT_MS))
    except Exception as e:
        print(f"Gemini zaman aşımı ayarı uygulanamadı, varsayılan istemci kullanılıyor: {str(e)[:80]}")
        return genai.Client(api_key=GEMINI_API_KEY)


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
1. YABANCI ŞAHIS ENGELİ: Havalimanında yakalanan isimsiz yabancı uyruklu yolcuları/turistleri ('Bahreyn'den gelen yabancı yolcu', 'Çinli yolcu' vb.) ve Türkiye ile doğrudan Türk vatandaşı veya Türk şirketi sanık bağı olmayan yabancı ülke vatandaşlarının davalarını (ör. Azerbaycan'da sadece Türkiye aktarmalı uçakla geldiği için yargılanan yabancılar, Rus/İran vatandaşları) KESİNLİKLE ELE. Ulusal basında çıkan ama olayı TAMAMEN YURT DIŞINDA geçen ve Türk vatandaşı/Türk şirketi içermeyen haberleri (ör. başka ülkelerde kaçak sigara balonları, yabancı ülke operasyonları) da ELE.
2. YURT DIŞI BASIN (channel: foreign): Yalnızca somut bir TÜRK VATANDAŞI, TÜRK ŞİRKETİ veya somut isimli bir TÜRK FİNANS KURULUŞU hakkında adli operasyon, tutuklama, yaptırım veya mali suç soruşturması varsa seç. Somut şirket/banka/şahıs ismi içermeyen genel jeopolitik yorumları ('ABD yaptırımları Türk bankalarını hedef alıyor' gibi soyut makaleleri) ve mali/organize suç boyutu olmayan bireysel adi suçları (ör. restoran önünde cinayete teşebbüs, bireysel kavga) KESİNLİKLE ELE.
3. SOSYAL MEDYA (channel: social):
   - Bir paylaşımı SEÇ, eğer (a) açık bir İSİM (şahıs, şirket, bahis sitesi/alan adı, fenomen/yayıncı, kripto/ödeme platformu, banka/ödeme kuruluşu, suç örgütü) içeriyorsa VE (b) şu somut risk türlerinden en az birini taşıyorsa:
     (1) yeni adli/idari gelişme (gözaltı, tutuklama, iddianame, karar, yaptırım);
     (2) isimli bir kişi/platform hakkında MASAK raporu, hesap blokesi veya el koyma İDDİASI;
     (3) IBAN/hesap kiralama, POS tefeciliği veya yasa dışı bahis için aracı/hesap toplama İLANI ya da ağı ifşası;
     (4) sızdırılan suç/terör/sahte ikamet LİSTESİ;
     (5) isimli yasa dışı bahis sitesi reklamı/tanıtımı.
   - İddia niteliğindeki (2)-(5) kayıtlarda "reason" alanı 'İDDİA:' ile başlasın (doğrulanmamış bilgi ayırt edilsin).
   - ELE: bireysel tüketici şikayetleri; yalnızca görüş/eleştiri/çağrı içeren paylaşımlar (ör. 'Yasa dışı bahis reklamı ve karaborsa üzerinden kazanç sağlamak, Gs'ye serbest mi? Neden hiçbir yaptırım uygulanmıyor?' → ELE); eski davaların özet videoları ('X'in milyonları nereye gitti?'); dedikodu.
   - Sadece baş harf içeren rutin GBT/karakol haberlerini ('Şüpheli B.', 'V.S. GBT sorgusu' vb.) KESİNLİKLE ELE.
   - Açık bir şahıs, şirket, belediye, fenomen/yayıncı, yasa dışı bahis sitesi, kripto/finans platformu veya suç örgütü İSMİ içermeyen sıradan isimsiz Instagram/X ajans kopyalarını ('X ilde dolandırıcılık operasyonu: Y gözaltı' gibi zaten ulusal gazetelerde çıkan genel haber sayfası paylaşımlarını) KESİNLİKLE ELE. (Not: Ulusal Basın yani 'domestic' kanalındaki isimsiz emniyet operasyonları KALACAKTIR, bu kural sadece 'social' kanalı içindir.)
4. GENEL GÜRÜLTÜ ENGELİ: Geçmiş yıllardaki kapanmış olayların belgesellerini, aktif adli işlem içermeyen siyasi polemikleri, rutin aylık/yıllık istatistik bültenlerini ve il/ilçe bazlı dönem özetlerini ('X ilinde bir ayda 18 operasyon yapıldı: 27 tutuklama', 'kasım ayında 312 operasyon' gibi), deprem/orman yangını/trafik kazası haberlerini (deprem sonrası bina yıkılması / müteahhit 'taksirle öldürme' davaları dahil), yıl sonu derleme/özet haberlerini ('2026'dan kalanlar', 'yılın en çok konuşulan davaları' gibi) ve bireysel tüketici/fatura/aidat şikayetlerini KESİNLİKLE ELE.
4b. ULUSAL BASIN (channel: domestic): Haber yalnızca sanık/avukat beyanı, savunma, talep, itiraz dilekçesi, duruşma erteleme, tahliye talebi, köşe yazısı/yorum içeriyorsa ve YENİ bir adli/idari işlem (gözaltı, tutuklama, yakalama, ele geçirme, iddianame, dava açılması, mahkeme kararı/hüküm, MASAK/Resmî Gazete kararı, el koyma, kayyım) içermiyorsa ELE. Mahkemenin verdiği HÜKÜM veya iddianamenin kabulü YENİ işlemdir, KALIR. Küçük ölçekli uyuşturucu/kaçakçılık yakalamaları da somut adli operasyondur, KALIR.
4c. RESMİ DUYURU (channel: official_web): Kaynağı 'INTERPOL Kırmızı Bülten (basın üzerinden)' olan kayıt yalnızca TÜRK VATANDAŞI bir şahıs hakkında somut kırmızı bülten / yakalama / iade gelişmesi varsa seçilir; yabancı uyruklu kişilerin Türkiye'de yakalanması ELE.
5. ÇIKTI KURALLARI:
   - "item_code": Seçtiğin kaydın başındaki KOD_XXXX değerini BİREBİR kopyala.
   - "entities": Metinde geçen şahıs, şirket, bahis sitesi veya örgüt adını yaz. İsim açıklanmamışsa (domestic operasyonlarda) hedef grubu kısaca belirtip '(İsim açıklanmadı)' ekle (ör. '19 Futbolcu ve 5 Hakem (İsim açıklanmadı)').
   - "clean_headline": Kayıt 'social' kanalındaysa uzun veya yarım kesilmiş paylaşım metnini en fazla 95 karakterlik düzgün, tam cümleli tek satır Türkçe haber başlığına dönüştür. Diğer kanallarda orijinal başlığı koru.
   - "reason": Başlıkla birebir örtüşen 1 cümlelik net Türkçe uyum riski özeti yaz. Yabancı dildeki kayıtlarda özet Türkçe olsun.
   - "sk_fit": Haberdeki fiil 38 kategoriden birinin tanımına DOĞRUDAN giriyorsa 'DOGRUDAN' yaz. Girmiyorsa (yasa dışı tıbbi işlem, adi cinayet, bireysel kavga, iş kazası, trafik, bina yıkılması/taksirle öldürme vb.) veya haberde suç türü hiç belirtilmiyorsa (yalnızca 'firari yakalandı/iade edildi' gibi) 'ZAYIF' yaz; benzetmeyle kategori uydurma.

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
                item["sk_name"] = official_sk_name(item["sk_code"], item.get("sk_name", ""))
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
                # Ölçek kuralı (İP-5) için snippet taşınır; mailde gösterilmez
                item["snippet"] = orig.get("snippet", "")
                if orig.get("platform"):
                    item["platform"] = orig["platform"]
                if orig.get("_official_id"):
                    item["_official_id"] = orig["_official_id"]
                item["is_high_priority"] = compute_high_priority(item)
                batch_results.append(item)

    return batch_results, (used_model or working_model)


def deduplicate_findings(results, past_events, client, working_model, drops=None):
    if not results:
        return results

    # Önce Python seviyesinde geçmiş 15 gün kontrolü yap
    before = len(results)
    results = [r for r in results if not is_same_past_event(r, past_events)]
    for _ in range(before - len(results)):
        count_drop(drops, "son 15 günde raporlanmış")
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
   DİKKAT: Yalnızca suç türü ve il aynı diye ('Mersin'de uyuşturucu operasyonu', 'X'te yasa dışı bahis operasyonu' gibi kalıp başlıklar) eski vakayla EŞLEŞTİRME. Şahıs/kurum/örgüt adı veya gözaltı/tutuklama sayıları eski vakayla örtüşmüyorsa bu YENİ bir operasyondur, KORU.
2. BUGÜN İÇİ TEKİLLEŞTİRME: Aynı olayı anlatan birden fazla kayıt varsa sadece en kapsamlı 1 tanesini tut (öncelikle 'domestic' kanalını tercih et). Aynı dava/soruşturma/duyurunun aynı gün farklı ayrıntılarla verilen haberleri de AYNI olaydır (ör. aynı mütalaanın farklı bölümlerini anlatan iki haber; aynı İçişleri duyurusunun birinde gözaltı, diğerinde tutuklama sayısının verilmesi).
3. SON KALİTE KONTROLÜ:
   - Yabancı uyruklu isimsiz yolcuları ve Türkiye vatandaşı / Türkiye şirketi sanığı bulunmayan yabancı ülke haberlerini,
   - Somut kurum/şahıs adı içermeyen genel yorum yazılarını,
   - Sosyal medyada (channel: social) somut şahıs, şirket, bahis sitesi veya örgüt adı içermeyen (sadece baş harf 'V.S.', 'Şüpheli B.' veya isimsiz genel operasyon tekrarı olan) kayıtları ÇIKAR.
   (Not: Bu adım içerik süzgeci değildir. Özeti 'İDDİA:' ile başlayan isimli sosyal medya kayıtlarını sırf iddia oldukları için ÇIKARMA.)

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
    kept_ids = {id(r) for r in kept}
    for r in results:
        if id(r) not in kept_ids:
            print(f"AI tekilleştirmede elendi: {str(r.get('title', ''))[:90]}")
            count_drop(drops, "aynı olay / tekrar (AI)")
    return kept


def count_drop(drops, reason):
    if drops is not None:
        drops[reason] = drops.get(reason, 0) + 1


def apply_post_analysis_filters(results, drops=None):
    """Gemini sonrası Python güvenlik ağı (deterministik kurallar). Atılan kayıtlar loglanır, maile basılmaz;
    analiz başarılı olduğu için URL'leri 'görüldü' sayılır."""
    kept = []
    for r in results:
        ch = r.get("channel")
        titles = [r.get("title", ""), r.get("raw_title", "")]
        drop_reason = None
        if is_weak_sk_fit(r):
            drop_reason = "zorlama SK sınıflandırması (sk_fit=ZAYIF)"
        elif ch in ("domestic", "social") and any(is_statistics_summary(t) for t in titles):
            drop_reason = "dönemsel istatistik özeti"
        elif ch in ("domestic", "social") and any(is_year_end_recap(t) for t in titles):
            drop_reason = "yıl sonu özet/derleme haberi"
        elif ch == "domestic" and not r.get("is_high_priority") and any(is_no_new_stage(t) for t in titles):
            drop_reason = "yeni adli aşama yok (yalnız avukat/sanık talebi)"
        elif ch == "social" and is_unnamed_social(r):
            drop_reason = "sosyal medyada isim yok"
        if drop_reason:
            print(f"Analiz sonrası elendi ({drop_reason}): {str(r.get('title', ''))[:90]}")
            count_drop(drops, DROP_LABELS.get(drop_reason, drop_reason))
            continue
        kept.append(r)
    return kept


# Mailde gösterilen kısa elenme nedeni etiketleri
DROP_LABELS = {
    "zorlama SK sınıflandırması (sk_fit=ZAYIF)": "MASAK kategorisine uymuyor",
    "dönemsel istatistik özeti": "istatistik özeti",
    "yıl sonu özet/derleme haberi": "yıl sonu derlemesi",
    "yeni adli aşama yok (yalnız avukat/sanık talebi)": "yeni adli aşama yok",
    "sosyal medyada isim yok": "sosyal medyada isim yok",
}


def count_by_channel(items):
    counts = {}
    for it in items:
        counts[it.get("channel", "?")] = counts.get(it.get("channel", "?"), 0) + 1
    return counts


def analyze_all_items(all_items, past_events, funnel=None):
    if not all_items:
        return []

    for idx, item in enumerate(all_items, start=1001):
        item["item_code"] = f"KOD_{idx}"

    client = make_gemini_client()
    results = []
    working_model = None

    batch_size = 18
    for i in range(0, len(all_items), batch_size):
        if i > 0:
            time.sleep(5)
        batch = all_items[i:i + batch_size]
        batch_res, working_model = process_batch_safely(client, batch, working_model)
        results.extend(batch_res)

    if funnel is not None:
        funnel["ai"] = count_by_channel(results)
        social_ai = {}
        for r in results:
            if r.get("channel") == "social":
                social_ai[r.get("platform", "Diğer")] = social_ai.get(r.get("platform", "Diğer"), 0) + 1
        print(f"Sosyal medya AI seçimi (platform bazında): {social_ai}")

    drops = funnel.setdefault("drops", {}) if funnel is not None else None
    results = apply_post_analysis_filters(results, drops)

    failed = [c for c in all_items if c.get("_analysis_failed")]
    if failed:
        warn_source(
            "Gemini AI analizi",
            f"{len(failed)} / {len(all_items)} aday analiz edilemedi (kota/model hatası). "
            "Bu kayıtlar 'görüldü' olarak işaretlenmedi, sonraki çalışmada tekrar denenecek.",
        )

    results = deduplicate_findings(results, past_events, client, working_model, drops)
    return results


# --- HTML E-POSTA RAPORU OLUŞTURMA (SABİT 1-2-3-4-5 SIRALAMALI) ---
def is_official_freeze_news(item):
    """Basında/sosyal medyada çıkan Resmî Gazete / MASAK malvarlığı dondurma kararları
    2. bölüme (Resmi Kurum & Yaptırım) taşınır; 4./5. bölümde kaybolmaz."""
    text = f"{item.get('title', '')} {item.get('reason', '')}".lower()
    freeze = re.search(r"mal\s?varlı\w*\s+(dondur|donduruldu)|dondurulması kararı|terör listesi", text)
    official = re.search(r"resm[iî] gazete|masak|cumhurbaşkanı kararı|7262|6415", text)
    return bool(freeze and official)


def is_interpol_news(item):
    """Basında çıkan 'kırmızı bültenle aranan ... yakalandı / iade edildi' haberleri 2. bölüme taşınır."""
    text = tr_lower(f"{item.get('title', '')} {item.get('reason', '')}")
    notice = re.search(r"kırmızı bülten|interpol", text)
    action = re.search(r"yakalan|iade edil|getirildi|teslim edildi", text)
    return bool(notice and action)


def esc(value):
    """HTML hücre/öznitelik kaçışı (başlık/özet kayması ve bozuk href'i önler)."""
    return html.escape(str(value if value is not None else ""), quote=True)


def short_failure(detail):
    """Uyarı ayrıntısının 2. bölümde gösterilecek kısa hâli (ör. 'HTTP 403')."""
    d = str(detail or "")
    d = d.split(" — ")[0].split(". ")[0]
    return d[:70] + ("…" if len(d) > 70 else "")


def official_source_status_html():
    """2. bölüm için dürüst kaynak durumu: yalnız bu çalışmada GERÇEKTEN başarılı olanlar 'kontrol edildi' sayılır."""
    ok = [n for n in OFFICIAL_SOURCE_NAMES if n in SOURCE_OK]
    failed = [n for n in OFFICIAL_SOURCE_NAMES if n in SOURCE_FAILED]
    unknown = [n for n in OFFICIAL_SOURCE_NAMES if n not in SOURCE_OK and n not in SOURCE_FAILED]
    parts = []
    if ok:
        parts.append("<strong>Bugün başarıyla kontrol edilen kaynaklar:</strong> " + esc(", ".join(ok)) + ".")
    else:
        parts.append("<strong>Bugün başarıyla kontrol edilebilen resmi kaynak yok.</strong>")
    if failed or unknown:
        items = [f"{n} ({short_failure(SOURCE_FAILED[n])})" for n in failed] + [f"{n} (durumu belirsiz)" for n in unknown]
        parts.append(
            "<strong>Kontrol EDİLEMEYEN kaynaklar:</strong> " + esc(", ".join(items))
            + " — ayrıntı raporun başındaki uyarı kutusunda."
        )
    return parts


def build_email_html(findings, official_updates, stats):
    today_str = datetime.now(TR_TZ).strftime("%d.%m.%Y")

    domestic_high = [f for f in findings if f["channel"] == "domestic" and f["is_high_priority"]]
    domestic_norm = [f for f in findings if f["channel"] == "domestic" and not f["is_high_priority"]]
    foreign_items = [f for f in findings if f["channel"] == "foreign"]
    social_items = [f for f in findings if f["channel"] == "social"]

    def make_news_rows(items, badge_color):
        rows = ""
        for item in items:
            extra_html = f"<br><small style='color:#00695c; font-weight:bold;'>{esc(item['extra'])}</small>" if item.get("extra") else ""
            rows += f"""
            <tr>
                <td style="padding:10px; border:1px solid #ddd; white-space:nowrap; vertical-align:top;">
                    <span style="background:{badge_color}; color:#fff; padding:3px 7px; border-radius:4px; font-weight:bold; font-size:12px;">
                        {esc(item.get('sk_code'))}
                    </span><br>
                    <small style="color:#555;">{esc(item.get('sk_name'))}</small>
                </td>
                <td style="padding:10px; border:1px solid #ddd; vertical-align:top;">
                    <strong>{esc(item.get('entities'))}</strong>
                </td>
                <td style="padding:10px; border:1px solid #ddd; vertical-align:top;">
                    <a href="{esc(item.get('link'))}" style="color:#0056b3; text-decoration:none; font-weight:bold;">{esc(display_title(item.get('title')))}</a><br>
                    <small style="color:#555;">Kaynak: {esc(item.get('source'))} — {esc(item.get('reason'))}</small>{extra_html}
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
        status_parts = official_source_status_html()
        if official_updates:
            off_rows = ""
            for u in official_updates:
                off_rows += f"""
                <tr>
                    <td style="padding:10px; border:1px solid #ddd; white-space:nowrap; vertical-align:top;">
                        <span style="background:#4a148c; color:#fff; padding:3px 7px; border-radius:4px; font-weight:bold; font-size:11px;">
                            {esc(u.get('agency'))}
                        </span><br>
                        <small style="color:#6a1b9a; font-weight:bold;">{esc(u.get('status'))}</small>
                    </td>
                    <td style="padding:10px; border:1px solid #ddd; vertical-align:top;">
                        <strong>{esc(u.get('entity'))}</strong>
                    </td>
                    <td style="padding:10px; border:1px solid #ddd; vertical-align:top;">
                        <a href="{esc(u.get('link'))}" style="color:#0056b3; text-decoration:none; font-weight:bold;">{esc(u.get('link_label') or 'Resmi Kayıt / Duyuru Bağlantısı')}</a>{f' · <a href="{esc(u["extra_link"])}" style="color:#0056b3; text-decoration:none;">{esc(u.get("extra_link_label") or "Resmi kaynak")}</a>' if u.get('extra_link') else ''}<br>
                        <small style="color:#555;">{esc(u.get('detail'))}</small>
                    </td>
                </tr>
                """
            return f"""
            <h3 style="color:#4a148c; border-bottom:2px solid #4a148c; padding-bottom:5px; margin-top:25px;">
                2. Resmi Kurum Arananlar &amp; Yaptırım Listeleri — Türk Vatandaşı / Türkiye Şirketi ({len(official_updates)} Kayıt)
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
            <div style="font-size:11px; color:#555; margin:-12px 0 20px 0;">{"<br>".join(status_parts)}</div>
            """
        return f"""
        <h3 style="color:#4a148c; border-bottom:2px solid #4a148c; padding-bottom:5px; margin-top:25px;">
            2. Resmi Kurum Arananlar &amp; Yaptırım Listeleri — Türk Vatandaşı / Türkiye Şirketi (0 Kayıt)
        </h3>
        <div style="background:#f3e5f5; border-left:4px solid #4a148c; padding:10px 14px; font-size:13px; color:#333; margin-bottom:20px;">
            {status_parts[0]} Son 24 saatte Türk vatandaşı veya Türkiye merkezli kuruluş bağlantılı <strong>yeni bir kayıt tespit edilmedi.</strong>
            {"<br>" + "<br>".join(status_parts[1:]) if len(status_parts) > 1 else ""}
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
            f"Ulusal basın tarandı; son 24 saatte yüksek öncelikli (yasa dışı bahis, kara para, MASAK, terör finansmanı, {HP_MIN_PROVINCES}+ ilde eşzamanlı operasyon, {HP_MIN_DETAINEES}+ gözaltı, {HP_MIN_TRY_MILLION} milyon TL üzeri vurgun veya haraç/silahlı organize suç örgütü) yeni bir vaka tespit edilmedi.",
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
            "Sosyal Medya &amp; Çevrim İçi Platformlar (X, YouTube, TikTok, Instagram, Şikayetvar, Ekşi)",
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
            {f'<br><span style="font-size:12px; color:#555;">Huni (aday → ön-eleme sonrası → AI seçimi → rapor): {esc(stats["funnel_text"])}</span>' if stats.get("funnel_text") else ""}
            {f'<br><span style="font-size:12px; color:#555;">AI seçimi sonrası elenenler: {esc(stats["drops_text"])}</span>' if stats.get("drops_text") else ""}
            {f'<br><span style="font-size:12px; color:#b71c1c;">⏱ Bu rapor planlanan saatten geç üretildi ({RUN_STARTED.strftime("%H:%M")} TSİ). Olası sebep GitHub zamanlayıcı gecikmesidir; haber kapsamı etkilenmez (son 36 saat taranır).</span>' if stats.get("late_run") else ""}
        </div>
        {body_sections}
        <hr style="margin-top:30px; border:none; border-top:1px solid #eee;">
        <p style="font-size:11px; color:#888;">
            Kapsam: Ulusal Haber ve Ekonomi Basını, Yurt Dışı Basın (TR Bağlantılı), Sosyal Medya (X, Instagram, TikTok, YouTube, LinkedIn, Şikayetvar, Ekşi Sözlük) ve Resmi Listeler — Yalnızca Türk Vatandaşı / Türkiye Şirketi Bağlantılı (Resmî Gazete/MASAK, T.C. İçişleri, FBI, INTERPOL, BM, OFAC, UK/NCA, AB, Kanada).
            {f'<br>{esc(stats["timing_text"])}' if stats.get("timing_text") else ""}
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


def merge_official_today(seen_data, today_iso, structural_updates):
    """Manuel yeniden gönderim desteği: o gün raporlanan yapısal resmi liste kayıtları (OFAC/BM/FBI/UK/
    INTERPOL/Kanada) hafızada tutulur; aynı gün manuel çalışmada tekrar basılır. Ertesi gün sıfırlanır."""
    stored = seen_data.get("official_today") or {}
    stored_updates = stored.get("updates", []) if stored.get("date") == today_iso else []
    merged = []
    seen_keys = set()
    for u in stored_updates + structural_updates:
        key = (u.get("agency"), u.get("entity"))
        if key in seen_keys:
            continue
        seen_keys.add(key)
        merged.append(u)
    seen_data["official_today"] = {"date": today_iso, "updates": merged}
    if IS_MANUAL_RUN:
        return merged
    return structural_updates


def trigger_label():
    if IS_EXTERNAL_SCHEDULED:
        return "dış zamanlayıcı"
    if IS_MANUAL_RUN:
        return "elle çalıştırma"
    if GITHUB_EVENT == "schedule":
        return "GitHub zamanlayıcısı (yedek)"
    return GITHUB_EVENT or "yerel çalıştırma"


def run_timing_text():
    """Mail altbilgisi: taramanın ne zaman başladığı, ne kadar sürdüğü, neyle tetiklendiği."""
    minutes = max(1, round((datetime.now(TR_TZ) - RUN_STARTED).total_seconds() / 60))
    return f"Tarama zamanı: {RUN_STARTED.strftime('%d.%m.%Y %H:%M')} TSİ başladı, ~{minutes} dk sürdü · Tetikleyici: {trigger_label()}"


def is_late_run():
    return (not IS_MANUAL_RUN) and RUN_STARTED.hour >= LATE_RUN_HOUR


def main():
    seen_data = load_seen()
    today_iso = datetime.now(TR_TZ).strftime("%Y-%m-%d")

    # Aynı gün çift mail koruması: dış zamanlayıcı + GitHub yedek tetikleyicileri aynı gün birden çok kez
    # çalışabilir; günün raporu bir kez gönderildiyse sonraki zamanlanmış çalışmalar mail atmadan çıkar.
    # (Elle "Run workflow" bu korumaya takılmaz.)
    if not IS_MANUAL_RUN and seen_data.get("last_report_date") == today_iso:
        print(
            f"Bugünün ({today_iso}) raporu zaten gönderildi (son çalışma: {seen_data.get('last_run')}); "
            f"bu tetikleme ({trigger_label()}) mail göndermeden sonlandırılıyor."
        )
        return
    # Önceki günün GitHub tetiklemesi 20+ saat gecikip gece yarısından sonra başlarsa gece mail atmasın;
    # günün raporunu sabah tetikleyicisi gönderir.
    if GITHUB_EVENT == "schedule" and RUN_STARTED.hour < 6:
        print(f"Gece {RUN_STARTED.strftime('%H:%M')} TSİ'de başlayan gecikmiş zamanlanmış tetikleme atlandı.")
        return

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
    structural_updates, web_official_candidates, updated_official_ids = fetch_official_lists(
        seen_data["official_ids"], seen_urls, manual_run=IS_MANUAL_RUN
    )
    official_updates = list(merge_official_today(seen_data, today_iso, structural_updates))

    raw_all_candidates = domestic + foreign + social + web_official_candidates
    filtered_candidates = pre_deduplicate_candidates(raw_all_candidates, past_events)

    stats = {
        "domestic": len(domestic),
        "foreign": len(foreign),
        "social": len(social),
    }

    funnel = {}
    all_findings = analyze_all_items(filtered_candidates, past_events, funnel)

    news_findings = []
    moved_findings = []
    reported_by_channel = {}
    for f in all_findings:
        reported_by_channel[f["channel"]] = reported_by_channel.get(f["channel"], 0) + 1
        moved_agency = None
        if f["channel"] == "official_web" and f["source"] == INTERPOL_PRESS_AGENCY and not is_interpol_news(
            {"title": f.get("raw_title") or f.get("title", "")}
        ):
            # Kırmızı bülten aramasından gelen ama başlığında kırmızı bülten/INTERPOL geçmeyen haber
            # (ör. 23.12 'DHKP/C operasyonu') 2. bölüme değil, normal ulusal basın akışına girer.
            f["channel"] = "domestic"
            f["is_high_priority"] = compute_high_priority(f)
        extra_link = None
        if f["channel"] == "official_web":
            moved_agency = f["source"]
        elif is_official_freeze_news(f):
            # Kurum sütununda gazete adı değil kararın kendisi görünsün; isim listesi Resmî Gazete'de
            moved_agency = FREEZE_PRESS_AGENCY
            extra_link = (resmi_gazete_issue_url(RUN_STARTED), "Resmî Gazete (bugünkü sayı — isim listesi)")
        elif is_interpol_news(f):
            moved_agency = INTERPOL_PRESS_AGENCY
        if moved_agency:
            detail = f["reason"]
            if f["channel"] != "official_web" or moved_agency == INTERPOL_PRESS_AGENCY:
                detail = f"{f['reason']} (Kaynak: {f['source']})"
            update = {
                "agency": moved_agency,
                "status": "RESMİ DUYURU / KARAR",
                "entity": f["entities"] if "İsim açıklanmadı" not in f["entities"] else f["title"],
                "detail": detail,
                "link": f["link"],
            }
            if f["channel"] != "official_web":
                update["link_label"] = "Haber Bağlantısı"
            if extra_link:
                update["extra_link"], update["extra_link_label"] = extra_link
            official_updates.append(update)
            moved_findings.append(f)
        else:
            news_findings.append(f)

    # Kanal bazında huni: aday -> ön-eleme sonrası -> AI seçimi -> rapor (kuralın sertliği her gün görünür)
    raw_counts = count_by_channel(raw_all_candidates)
    pre_counts = count_by_channel(filtered_candidates)
    ai_counts = funnel.get("ai", {})
    funnel_parts = []
    for ch, label in (("domestic", "Ulusal"), ("foreign", "Yurt Dışı"), ("social", "Sosyal"), ("official_web", "Resmi Duyuru")):
        funnel_parts.append(
            f"{label}: {raw_counts.get(ch, 0)} → {pre_counts.get(ch, 0)} → {ai_counts.get(ch, 0)} → {reported_by_channel.get(ch, 0)}"
        )
    stats["funnel_text"] = " | ".join(funnel_parts)
    print(f"Huni -> {stats['funnel_text']}")
    drops = funnel.get("drops") or {}
    if drops:
        stats["drops_text"] = " · ".join(f"{k}: {v}" for k, v in sorted(drops.items(), key=lambda kv: -kv[1]))
        print(f"Elenme nedenleri -> {stats['drops_text']}")
    social_platforms = {}
    for c in raw_all_candidates:
        if c.get("channel") == "social":
            social_platforms[c.get("platform", "Diğer")] = social_platforms.get(c.get("platform", "Diğer"), 0) + 1
    print(f"Sosyal medya adayları (platform bazında): {social_platforms}")

    total_reported = len(news_findings) + len(official_updates)
    print(
        f"Rapor özeti -> Ham Aday: {len(raw_all_candidates)}, Tekil Aday: {len(filtered_candidates)}, Raporlanan: {total_reported}"
    )

    stats["timing_text"] = run_timing_text()
    stats["late_run"] = is_late_run()
    html_out = build_email_html(news_findings, official_updates, stats)
    send_email(html_out, total_reported)
    if not IS_MANUAL_RUN:
        seen_data["last_report_date"] = today_iso
    seen_data["last_run_info"] = {
        "started": RUN_STARTED.strftime("%Y-%m-%d %H:%M:%S"),
        "trigger": trigger_label(),
    }

    seen_data["urls"].extend(
        [c["link"] for c in raw_all_candidates if c.get("link") and not c.get("_analysis_failed")]
    )
    # Analiz edilemeyen resmi duyurular kalıcı olarak kaybolmasın: ID'leri kaydedilmez, ertesi gün tekrar denenir
    failed_official_ids = {
        c.get("_official_id") for c in web_official_candidates if c.get("_analysis_failed") and c.get("_official_id")
    }
    seen_data["official_ids"] = [x for x in updated_official_ids if x not in failed_official_ids]
    todays_events = [
        {
            "date": today_iso,
            "entities": f["entities"],
            "title": f.get("raw_title") or f["title"],
        }
        for f in news_findings + moved_findings
    ]
    seen_data["recent_events"] = past_events + todays_events
    save_seen(seen_data)


if __name__ == "__main__":
    main()
