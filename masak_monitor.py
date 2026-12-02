import csv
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

SEEN_FILE = "seen_news.json"
TR_TZ = timezone(timedelta(hours=3))
HTTP_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) MASAK-Compliance-Monitor/3.0"
}

MODEL_CANDIDATES = [
    "gemini-2.5-flash",
    "gemini-2.5-flash-lite",
    "gemini-flash-latest",
    "gemini-2.0-flash",
]

# Ulusal En Çok Okunan 20 Haber Sitesi
TARGET_DOMAINS = [
    "aa.com.tr", "dha.com.tr", "iha.com.tr", "hurriyet.com.tr", "sozcu.com.tr",
    "milliyet.com.tr", "sabah.com.tr", "haberturk.com", "ntv.com.tr", "cnnturk.com",
    "trthaber.com", "t24.com.tr", "cumhuriyet.com.tr", "ensonhaber.com", "mynet.com",
    "haberler.com", "ekonomim.com", "bloomberght.com", "odatv.com", "halktv.com.tr"
]

# Yurt dışı taramasında hariç tutulacak yerli İngilizce yayınlar
EXCLUDED_FOREIGN_DOMAINS = TARGET_DOMAINS + [
    "dailysabah.com", "trtworld.com", "hurriyetdailynews.com",
    "anews.com.tr", "yenisafak.com", "turkiyetoday.com", "ssbulten.com.tr"
]

HIGH_PRIORITY_CODES = {"SK-02", "SK-22", "SK-23", "SK-28", "SK-29", "SK-30", "SK-35", "SK-37"}

# Sosyal medyada daha AI'ya gitmeden elenecek alakasız kalıplar
JUNK_PATTERNS = [
    "kredi kartı aidat", "otomatik paket", "kaba tutum", "numara kime ait",
    "şikayetleri -", "reel by ", "dask poliçe", "tv+ ve superonline",
    "kronor, i ", "rancid turkey", "turkey hill", "roast turkey", "wild turkey"
]

# 1. ULUSAL BASIN SORGULARI (38 MASAK Kategorisi)
DOMESTIC_QUERIES = [
    '("pos tefeciliği" OR "tefeci operasyonu" OR "lisanssız ödeme" OR "hesap kiralama" OR "IBAN kiralama" OR "yasa dışı fatura ödeme" OR "hawala") when:1d',
    '("yasa dışı bahis" OR "yasadışı bahis" OR "sanal bahis" OR "bahis operasyonu" OR "7258 sayılı kanun") when:1d',
    '("terörizmin finansmanı" OR "terörün finansmanı" OR "mal varlığı donduruldu" OR "malvarlığı dondurma" OR "kitle imha silahı" OR "7262 sayılı kanun") when:1d',
    '("MASAK" OR "kara para aklama" OR "suç gelirlerini aklama" OR "naylon fatura" OR "borsa manipülasyonu" OR "SPK suç duyurusu" OR "hileli iflas") when:1d',
    '("nitelikli dolandırıcılık" OR "siber operasyon" OR "sibergöz" OR "sazan sarmalı" OR "saadet zinciri" OR "ponzi" OR "kripto para vurgunu") when:1d',
    '("rüşvet operasyonu" OR "zimmet" OR "ihaleye fesat" OR "evrakta sahtecilik" OR "sahte para operasyonu" OR "sigorta dolandırıcılığı" OR "SGK dolandırıcılığı") when:1d',
    '("uyuşturucu operasyonu" OR "göçmen kaçakçılığı" OR "insan ticareti" OR "fuhuş operasyonu" OR "organ ticareti" OR "çocuk müstehcenliği" OR "TCK 226") when:1d',
    '("silah kaçakçılığı" OR "tarihi eser kaçakçılığı" OR "gümrük kaçakçılığı" OR "hayali ihracat" OR "altın kaçakçılığı" OR "akaryakıt kaçakçılığı" OR "kaçak sigara") when:1d',
    '("organize suç örgütü" OR "şantaj çetesi" OR "yağma çetesi" OR "dernek yolsuzluğu" OR "izinsiz yardım toplama" OR "sahte bağış") when:1d',
]

# 2. YURT DIŞI BASIN SORGULARI (Siyasi F-35/S-400 ve kelime benzerliklerinden arındırılmış)
FOREIGN_QUERIES = [
    '("Türkiye" OR "Turkish" OR "Istanbul" OR "Turkey") AND ("illegal betting" OR "Curacao" OR "money laundering" OR "terrorist financing" OR "sanctions evasion") -F-35 -S-400 -"Turkey Hill" -thanksgiving when:1d',
    '("Turkish citizen" OR "Turkish national" OR "Turkish man" OR "Turkish woman" OR "extradited from Turkey" OR "detained in Istanbul") AND ("FBI" OR "indicted" OR "fraud" OR "sanctions" OR "arrested" OR "Interpol" OR "drug") -F-35 -S-400 -"Turkey Hill" when:1d',
    '("Turkish businessman" OR "Turkish company" OR "Turkey-based") AND ("scam" OR "ponzi" OR "smuggling" OR "drug trafficking" OR "frozen assets" OR "OFAC") -F-35 -S-400 when:1d',
]

# 3. SOSYAL MEDYA SORGULARI (Sadece MASAK / Finansal Suç Odaklı)
SOCIAL_GOOGLE_QUERIES = [
    '(site:x.com OR site:twitter.com OR site:instagram.com OR site:tiktok.com) ("yasa dışı bahis" OR "IBAN kiralama" OR "hesap kiralama" OR "POS tefeciliği" OR "sazan sarmalı" OR "ponzi" OR "kara para operasyonu") when:1d',
    '(site:x.com OR site:twitter.com OR site:instagram.com OR site:tiktok.com) ("IŞİD listesi" OR "terör listesi" OR "haksız oturum" OR "sahte ikamet" OR "kaçak göçmen listesi" OR "kırmızı bülten") when:1d',
    '(site:youtube.com OR site:linkedin.com) ("MASAK raporu" OR "kara para soruşturması" OR "yasa dışı bahis operasyonu" OR "kripto vurgunu" OR "saadet zinciri") when:1d',
    '(site:sikayetvar.com OR site:eksisozluk.com) ("yasa dışı bahis" OR "yasadışı bahis" OR "hesap kiralama" OR "IBAN kiralama" OR "hesabım kiralandı" OR "POS tefeciliği" OR "MASAK bloke" OR "saadet zinciri") when:1d',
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


def clean_title(text):
    if not text:
        return ""
    text = re.sub(r"https?://\S+", "", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def strip_source_suffix(title):
    parts = title.rsplit(" - ", 1)
    return parts[0].strip() if len(parts) == 2 and len(parts[1]) < 40 else title


def domain_matches(url_str, domain_list):
    if not url_str:
        return False
    host = urllib.parse.urlparse(url_str).netloc.lower()
    if not host:
        host = url_str.lower()
    return any(host == d or host.endswith("." + d) for d in domain_list)


def pre_deduplicate_candidates(items):
    """Aynı haberi paylaşan onlarca hesabı ve bariz çöp başlıkları AI öncesi temizler."""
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
            if overlap >= 0.70:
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
            data["official_ids"] = [
                x for x in data.get("official_ids", []) if not x.startswith("ca__")
            ]
            return data
    return {"urls": [], "official_ids": [], "last_run": ""}


def save_seen(seen_data):
    seen_data["urls"] = list(dict.fromkeys(seen_data["urls"]))[-3500:]
    seen_data["official_ids"] = list(dict.fromkeys(seen_data["official_ids"]))[-60000:]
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

        for entry in feed.entries[:30]:
            source_href = getattr(entry, "source", {}).get("href", "").lower()
            source_title = clean_title(getattr(entry, "source", {}).get("title", "Ulusal Basın"))
            link = entry.get("link", "")
            title = clean_title(entry.get("title", ""))

            if not domain_matches(source_href, TARGET_DOMAINS):
                continue
            if link in seen_in_run or not title:
                continue

            seen_in_run.add(link)
            candidates.append({
                "channel": "domestic",
                "source": source_title,
                "title": title,
                "link": link,
                "extra": ""
            })
        time.sleep(0.8)

    return candidates


# --- 2. YURT DIŞI BASIN TARAMASI ---
def fetch_foreign_news(seen_urls):
    candidates = []
    seen_in_run = set(seen_urls)

    for query in FOREIGN_QUERIES:
        encoded_q = urllib.parse.quote(query)
        rss_url = f"https://news.google.com/rss/search?q={encoded_q}&hl=en&gl=US&ceid=US:en"
        feed = feedparser.parse(rss_url)

        for entry in feed.entries[:20]:
            source_href = getattr(entry, "source", {}).get("href", "").lower()
            source_title = clean_title(getattr(entry, "source", {}).get("title", "Foreign Media"))
            link = entry.get("link", "")
            title = clean_title(entry.get("title", ""))

            if domain_matches(source_href, EXCLUDED_FOREIGN_DOMAINS):
                continue
            if link in seen_in_run or not title:
                continue

            seen_in_run.add(link)
            candidates.append({
                "channel": "foreign",
                "source": f"{source_title} (Yurt Dışı)",
                "title": title,
                "link": link,
                "extra": "Yurt dışı kaynak"
            })
        time.sleep(0.8)

    return candidates


# --- 3. SOSYAL MEDYA & ÇEVRİM İÇİ PLATFORMLAR ---
def fetch_social_media(seen_urls):
    candidates = []
    seen_in_run = set(seen_urls)

    for query in SOCIAL_GOOGLE_QUERIES:
        encoded_q = urllib.parse.quote(query)
        rss_url = f"https://news.google.com/rss/search?q={encoded_q}&hl=tr&gl=TR&ceid=TR:tr"
        feed = feedparser.parse(rss_url)

        for entry in feed.entries[:20]:
            source_title = clean_title(getattr(entry, "source", {}).get("title", "Sosyal Medya"))
            link = entry.get("link", "")
            title = clean_title(entry.get("title", ""))

            if link in seen_in_run or not title:
                continue

            seen_in_run.add(link)
            candidates.append({
                "channel": "social",
                "source": source_title,
                "title": title,
                "link": link,
                "extra": "Son 24s Öne Çıkan"
            })
        time.sleep(0.8)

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
                    score = d.get("score", 0)
                    comments = d.get("num_comments", 0)
                    subreddit = d.get("subreddit_name_prefixed", "r/reddit")
                    seen_in_run.add(permalink)
                    candidates.append({
                        "channel": "social",
                        "source": f"Reddit ({subreddit})",
                        "title": title,
                        "link": permalink,
                        "extra": f"Etkileşim: {score} beğeni, {comments} yorum"
                    })
            time.sleep(1)
        except Exception as e:
            print(f"Reddit tarama uyarısı ({term}): {e}")

    return candidates


# --- 4. RESMİ KURUM ARANANLAR & YAPTIRIM LİSTELERİ ---
def fetch_official_lists(seen_official_ids, seen_urls):
    is_baseline_run = len(seen_official_ids) == 0
    known_ids = set(seen_official_ids)
    has_ca_v2 = any(x.startswith("cav2_") for x in known_ids)
    updates = []
    web_official_candidates = []

    def is_tr_related(text):
        t = text.lower()
        return any(k in t for k in ["turkey", "turkiye", "türkiye", "turkish", "istanbul", "ankara", "isis", "daesh", "pkk", "feto"])

    # 1) FBI Wanted API
    try:
        for fbi_url in [
            "https://api.fbi.gov/wanted/v1/list?pageSize=40",
            "https://api.fbi.gov/wanted/v1/list?title=turk",
        ]:
            r = requests.get(fbi_url, headers=HTTP_HEADERS, timeout=15)
            if r.status_code == 200:
                for item in r.json().get("items", []):
                    uid = f"fbi_{item.get('uid', '')}"
                    title = (item.get("title") or "").strip()
                    if not title:
                        continue
                    if uid not in known_ids:
                        known_ids.add(uid)
                        subjects = ", ".join(item.get("subjects") or ["Aranan Şahıs"])
                        desc = (item.get("description") or "")[:180]
                        if not is_baseline_run or is_tr_related(f"{title} {desc} {subjects}"):
                            updates.append({
                                "agency": "FBI Wanted",
                                "status": "YENİ KAYIT" if not is_baseline_run else "AKTİF TR BAĞLANTILI",
                                "entity": title,
                                "detail": f"Kategori: {subjects} — {desc}",
                                "link": item.get("url", "https://www.fbi.gov/wanted"),
                            })
    except Exception as e:
        print(f"FBI API uyarısı: {e}")

    # 2) INTERPOL Red Notices (TR) & UN Special Notices
    try:
        interpol_endpoints = [
            ("INTERPOL Red Notice (TR)", "https://ws-public.interpol.int/notices/v1/red?nationality=TR&resultPerPage=40"),
            ("INTERPOL Red Notice (TR Talebi)", "https://ws-public.interpol.int/notices/v1/red?arrestWarrantCountryId=TR&resultPerPage=40"),
            ("INTERPOL-UN Special Notice", "https://ws-public.interpol.int/notices/v1/un?resultPerPage=40"),
        ]
        for label, i_url in interpol_endpoints:
            r = requests.get(i_url, headers=HTTP_HEADERS, timeout=15)
            if r.status_code == 200:
                notices = r.json().get("_embedded", {}).get("notices", [])
                for n in notices:
                    eid = f"interpol_{n.get('entity_id', '')}"
                    name = f"{n.get('forename') or ''} {n.get('name') or ''}".strip()
                    if not name:
                        continue
                    if eid not in known_ids:
                        known_ids.add(eid)
                        dob = n.get("date_of_birth", "")
                        nat = ", ".join(n.get("nationalities") or [])
                        notice_link = n.get("_links", {}).get("self", {}).get("href", "https://www.interpol.int/How-we-work/Notices/Red-Notices/View-Red-Notices")
                        if not is_baseline_run or "TR" in nat or is_tr_related(label):
                            updates.append({
                                "agency": label,
                                "status": "YENİ BÜLTEN" if not is_baseline_run else "AKTİF KAYIT",
                                "entity": name,
                                "detail": f"Uyruk: {nat} | Doğum: {dob}",
                                "link": notice_link,
                            })
    except Exception as e:
        print(f"INTERPOL API uyarısı: {e}")

    # 3) UN Security Council Consolidated Sanctions XML
    try:
        r = requests.get("https://scsanctions.un.org/resources/xml/en/consolidated.xml", headers=HTTP_HEADERS, timeout=20)
        if r.status_code == 200:
            root = ET.fromstring(r.content)
            for tag in ["INDIVIDUAL", "ENTITY"]:
                for node in root.findall(f".//{tag}"):
                    dataid = (node.findtext("DATAID") or "").strip()
                    last_upd = (node.findtext("LAST_DAY_UPDATED") or "").strip()
                    uid = f"un_{dataid}_{last_upd}"
                    first = (node.findtext("FIRST_NAME") or "").strip()
                    second = (node.findtext("SECOND_NAME") or "").strip()
                    third = (node.findtext("THIRD_NAME") or "").strip()
                    full_name = " ".join(x for x in [first, second, third] if x).strip()
                    if not full_name:
                        continue
                    if uid not in known_ids:
                        known_ids.add(uid)
                        list_type = (node.findtext("UN_LIST_TYPE") or "BM Yaptırım Listesi").strip()
                        comments = (node.findtext("COMMENTS1") or "").strip()[:180]
                        if not is_baseline_run or is_tr_related(f"{full_name} {comments}"):
                            updates.append({
                                "agency": "BM (UN) Yaptırım Listesi",
                                "status": "YENİ / GÜNCELLENDİ" if not is_baseline_run else "AKTİF TR BAĞLANTILI",
                                "entity": full_name,
                                "detail": f"Liste: {list_type} — {comments}",
                                "link": "https://main.un.org/securitycouncil/en/content/un-sc-consolidated-list",
                            })
    except Exception as e:
        print(f"UN XML uyarısı: {e}")

    # 4) OFAC SDN Listesi (CSV)
    try:
        r = requests.get("https://www.treasury.gov/ofac/downloads/sdn.csv", headers=HTTP_HEADERS, timeout=20)
        if r.status_code == 200:
            reader = csv.reader(io.StringIO(r.text))
            ofac_new = []
            for row in reader:
                if len(row) < 4:
                    continue
                ent_num = row[0].strip()
                sdn_name = row[1].strip()
                if not ent_num.isdigit() or not sdn_name:
                    continue
                uid = f"ofac_{ent_num}"
                if uid not in known_ids:
                    known_ids.add(uid)
                    sdn_type = row[2].strip()
                    program = row[3].strip()
                    remarks = row[11].strip()[:180] if len(row) > 11 else ""
                    if not is_baseline_run or is_tr_related(f"{sdn_name} {program} {remarks}"):
                        ofac_new.append({
                            "agency": "OFAC SDN Yaptırım Listesi",
                            "status": "YENİ EKLENDİ" if not is_baseline_run else "AKTİF TR BAĞLANTILI",
                            "entity": sdn_name,
                            "detail": f"Tür: {sdn_type} | Program: {program} — {remarks}",
                            "link": "https://sanctionssearch.ofac.treas.gov/",
                        })
            updates.extend(ofac_new[:20])
    except Exception as e:
        print(f"OFAC CSV uyarısı: {e}")

    # 5) UK Sanctions List Resmi Atom Akışı (GOV.UK)
    try:
        feed = feedparser.parse("https://www.gov.uk/government/publications/the-uk-sanctions-list.atom")
        for entry in feed.entries[:25]:
            eid = f"uk_{entry.get('id', entry.get('link', ''))}"
            title = clean_title(entry.get("title", ""))
            if not title:
                continue
            if eid not in known_ids:
                known_ids.add(eid)
                updates.append({
                    "agency": "UK Sanctions List (GOV.UK)",
                    "status": "LİSTE GÜNCELLEMESİ",
                    "entity": title,
                    "detail": clean_title(entry.get("summary", ""))[:180],
                    "link": entry.get("link", "https://www.gov.uk/government/publications/the-uk-sanctions-list"),
                })
    except Exception as e:
        print(f"UK Sanctions uyarısı: {e}")

    # 6) Kanada Sanctions Listesi (SEMA XML — Düzeltilmiş Etiket Okuyucu)
    try:
        r = requests.get(
            "https://www.international.gc.ca/world-monde/assets/office_docs/international_relations-relations_internationales/sanctions/sema-lmes.xml",
            headers=HTTP_HEADERS,
            timeout=20,
        )
        if r.status_code == 200:
            root = ET.fromstring(r.content)
            ca_new = []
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
                if not full_name:
                    continue
                schedule = child_map.get("schedule", "")
                item_no = child_map.get("item", "")
                uid = f"cav2_{country}_{schedule}_{item_no}_{full_name[:40]}"
                if uid not in known_ids:
                    known_ids.add(uid)
                    if has_ca_v2 or is_tr_related(f"{country} {full_name}"):
                        ca_new.append({
                            "agency": "Canada Sanctions List",
                            "status": "YENİ EKLENDİ" if has_ca_v2 else "AKTİF TR BAĞLANTILI",
                            "entity": full_name,
                            "detail": f"Ülke/Rejim: {country or 'Belirtilmemiş'} | Program: {schedule or '-'}",
                            "link": "https://www.international.gc.ca/world-monde/international_relations-relations_internationales/sanctions/consolidated-consolide.aspx",
                        })
            updates.extend(ca_new[:15])
    except Exception as e:
        print(f"Canada XML uyarısı: {e}")

    # 7) T.C. İçişleri, NCA ve AB Yaptırım Basın Duyuruları (AI Doğrulamasına Gidecek)
    official_web_queries = [
        ("T.C. İçişleri Terör Arananlar", '(site:terorarananlar.pol.tr OR site:icisleri.gov.tr) ("terör arananlar" OR "kırmızı kategori" OR "gri kategori" OR "turuncu kategori" OR "malvarlığı dondurma") when:7d'),
        ("NCA (UK) Most Wanted", 'site:nationalcrimeagency.gov.uk ("most wanted" OR "arrested" OR "extradited" OR "Turkey") when:7d'),
        ("EU Financial Sanctions", 'site:consilium.europa.eu/en/press/press-releases ("sanctions" OR "restrictive measures") ("listings" OR "individuals" OR "entities") when:7d'),
    ]
    for agency_name, oq in official_web_queries:
        try:
            encoded_q = urllib.parse.quote(oq)
            feed = feedparser.parse(f"https://news.google.com/rss/search?q={encoded_q}&hl=en&gl=US&ceid=US:en")
            for entry in feed.entries[:6]:
                link = entry.get("link", "")
                title = clean_title(entry.get("title", ""))
                oid = f"web_off_{link}"
                if oid not in known_ids and link not in seen_urls and title:
                    known_ids.add(oid)
                    web_official_candidates.append({
                        "channel": "official_web",
                        "source": agency_name,
                        "title": title,
                        "link": link,
                        "extra": "Resmi Kurum Duyurusu",
                    })
        except Exception as e:
            print(f"{agency_name} web tarama uyarısı: {e}")

    if is_baseline_run and len(updates) > 15:
        updates = updates[:15]

    return updates, web_official_candidates, list(known_ids)


# --- GEMINI AI ANALİZ (RATE LIMIT VE YEDEK MODEL KORUMALI) ---
def call_gemini_with_fallback(client, prompt, preferred_model=None):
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
                        temperature=0.0,
