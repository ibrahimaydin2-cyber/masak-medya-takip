import csv
import io
import json
import os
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
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) MASAK-Compliance-Monitor/2.0"
}

MODEL_CANDIDATES = [
    "gemini-2.5-flash",
    "gemini-flash-latest",
    "gemini-2.5-flash-lite",
    "gemini-3-flash-preview",
    "gemini-2.0-flash",
]

# Ulusal En Çok Okunan 20 Haber Sitesi
TARGET_DOMAINS = [
    "aa.com.tr", "dha.com.tr", "iha.com.tr", "hurriyet.com.tr", "sozcu.com.tr",
    "milliyet.com.tr", "sabah.com.tr", "haberturk.com", "ntv.com.tr", "cnnturk.com",
    "trthaber.com", "t24.com.tr", "cumhuriyet.com.tr", "ensonhaber.com", "mynet.com",
    "haberler.com", "ekonomim.com", "bloomberght.com", "odatv.com", "halktv.com.tr"
]

HIGH_PRIORITY_CODES = {"SK-02", "SK-22", "SK-23", "SK-28", "SK-29", "SK-30", "SK-35", "SK-37", "KONTROL"}

# 1. ULUSAL BASIN SORGULARI (38 MASAK Kategorisi)
DOMESTIC_QUERIES = [
    '("pos tefeciliği" OR "tefeci operasyonu" OR "lisanssız ödeme" OR "hesap kiralama" OR "IBAN kiralama" OR "yasa dışı fatura ödeme" OR "hawala") when:1d',
    '("yasa dışı bahis" OR "yasadışı bahis" OR "sanal bahis" OR "bahis operasyonu" OR "7258 sayılı kanun") when:1d',
    '("terörizmin finansmanı" OR "terörün finansmanı" OR "mal varlığı donduruldu" OR "malvarlığı dondurma" OR "kitle imha silahı" OR "7262 sayılı kanun") when:1d',
    '("MASAK" OR "kara para aklama" OR "suç gelirlerini aklama" OR "naylon fatura" OR "borsa manipülasyonu" OR "SPK suç duyurusu" OR "hileli iflas" OR "BDDK") when:1d',
    '("nitelikli dolandırıcılık" OR "siber operasyon" OR "sibergöz" OR "sazan sarmalı" OR "saadet zinciri" OR "ponzi" OR "kripto para vurgunu") when:1d',
    '("rüşvet operasyonu" OR "zimmet" OR "ihaleye fesat" OR "evrakta sahtecilik" OR "sahte para operasyonu" OR "sigorta dolandırıcılığı" OR "SGK dolandırıcılığı") when:1d',
    '("uyuşturucu operasyonu" OR "göçmen kaçakçılığı" OR "insan ticareti" OR "fuhuş operasyonu" OR "organ ticareti" OR "müstehcenlik operasyonu" OR "çocuk müstehcenliği" OR "TCK 226") when:1d',
    '("silah kaçakçılığı" OR "tarihi eser kaçakçılığı" OR "gümrük kaçakçılığı" OR "hayali ihracat" OR "altın kaçakçılığı" OR "akaryakıt kaçakçılığı" OR "kaçak sigara") when:1d',
    '("organize suç örgütü" OR "şantaj çetesi" OR "yağma çetesi" OR "dernek yolsuzluğu" OR "izinsiz yardım toplama" OR "sahte bağış") when:1d',
]

# 2. YURT DIŞI BASIN SORGULARI (Türkiye / Türk Vatandaşı Bağlantılı)
FOREIGN_QUERIES = [
    '("Turkey" OR "Turkish" OR "Istanbul") AND ("illegal betting" OR "Curacao" OR "money laundering" OR "financial crime" OR "terrorist financing") when:1d',
    '("Turkey" OR "Turkish" OR "Turkish citizen" OR "Turkish national") AND ("FBI" OR "indicted" OR "fraud" OR "sanctions" OR "extradited" OR "arrested" OR "Interpol") when:1d',
    '("Turkish businessman" OR "Turkish company" OR "Turkey-based") AND ("scam" OR "ponzi" OR "smuggling" OR "drug trafficking" OR "frozen assets" OR "investigation") when:1d',
]

# 3. SOSYAL MEDYA & ÇEVRİM İÇİ PLATFORM SORGULARI (Son 24 Saat Yüksek Etkileşimli Paylaşımlar)
SOCIAL_GOOGLE_QUERIES = [
    '(site:x.com OR site:twitter.com OR site:instagram.com OR site:tiktok.com) ("yasa dışı bahis" OR "IBAN kiralama" OR "hesap kiralama" OR "POS tefeciliği" OR "sazan sarmalı" OR "ponzi" OR "kara para") when:1d',
    '(site:x.com OR site:twitter.com OR site:instagram.com OR site:tiktok.com) ("IŞİD listesi" OR "terör listesi" OR "haksız oturum" OR "sahte ikamet" OR "kaçak göçmen listesi" OR "arananlar listesi" OR "kırmızı bülten") when:1d',
    '(site:youtube.com OR site:linkedin.com OR site:reddit.com) ("MASAK" OR "kara para" OR "yasa dışı bahis" OR "dolandırıcılık operasyonu" OR "saadet zinciri" OR "kripto vurgunu") when:1d',
    '(site:sikayetvar.com OR site:eksisozluk.com) ("hesabım kiralandı" OR "yasa dışı bahis" OR "POS tefeciliği" OR "dolandırıcılık" OR "izinsiz işlem" OR "kara para" OR "saadet zinciri") when:1d',
]

REDDIT_SEARCH_TERMS = [
    "yasa dışı bahis",
    "dolandırıcılık",
    "MASAK",
    "kara para",
    "hesap kiralama",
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


def load_seen():
    if os.path.exists(SEEN_FILE):
        with open(SEEN_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            data.setdefault("urls", [])
            data.setdefault("official_ids", [])
            return data
    return {"urls": [], "official_ids": [], "last_run": ""}


def save_seen(seen_data):
    seen_data["urls"] = seen_data["urls"][-2500:]
    seen_data["official_ids"] = list(dict.fromkeys(seen_data["official_ids"]))[-40000:]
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

        for entry in feed.entries:
            source_href = getattr(entry, "source", {}).get("href", "").lower()
            source_title = getattr(entry, "source", {}).get("title", "Ulusal Basın")
            link = entry.get("link", "")
            title = entry.get("title", "")

            if not any(domain in source_href for domain in TARGET_DOMAINS):
                continue
            if link in seen_in_run:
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


# --- 2. YURT DIŞI BASIN TARAMASI (TÜRKİYE BAĞLANTILI) ---
def fetch_foreign_news(seen_urls):
    candidates = []
    seen_in_run = set(seen_urls)

    for query in FOREIGN_QUERIES:
        encoded_q = urllib.parse.quote(query)
        rss_url = f"https://news.google.com/rss/search?q={encoded_q}&hl=en&gl=US&ceid=US:en"
        feed = feedparser.parse(rss_url)

        for entry in feed.entries:
            source_href = getattr(entry, "source", {}).get("href", "").lower()
            source_title = getattr(entry, "source", {}).get("title", "Foreign Media")
            link = entry.get("link", "")
            title = entry.get("title", "")

            # Yerel Türk sitelerinin İngilizce servislerini eleyip yabancı kaynaklara odaklan
            if any(domain in source_href for domain in TARGET_DOMAINS):
                continue
            if link in seen_in_run:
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

    # A) Google son 24 saat indeksi (X/Twitter, Instagram, TikTok, YouTube, LinkedIn, Şikayetvar, Ekşi)
    for query in SOCIAL_GOOGLE_QUERIES:
        encoded_q = urllib.parse.quote(query)
        rss_url = f"https://news.google.com/rss/search?q={encoded_q}&hl=tr&gl=TR&ceid=TR:tr"
        feed = feedparser.parse(rss_url)

        for entry in feed.entries:
            source_title = getattr(entry, "source", {}).get("title", "Sosyal Medya / Platform")
            link = entry.get("link", "")
            title = entry.get("title", "")

            if link in seen_in_run:
                continue

            seen_in_run.add(link)
            candidates.append({
                "channel": "social",
                "source": source_title,
                "title": title,
                "link": link,
                "extra": "Son 24s Öne Çıkan Paylaşım"
            })
        time.sleep(0.8)

    # B) Reddit Doğrudan Top 24s API (En yüksek etkileşim alanlar)
    for term in REDDIT_SEARCH_TERMS:
        try:
            q = urllib.parse.quote(term)
            url = f"https://www.reddit.com/search.json?q={q}&sort=top&t=day&limit=10"
            resp = requests.get(url, headers=HTTP_HEADERS, timeout=12)
            if resp.status_code == 200:
                posts = resp.json().get("data", {}).get("children", [])
                for p in posts:
                    d = p.get("data", {})
                    permalink = f"https://www.reddit.com{d.get('permalink', '')}"
                    if permalink in seen_in_run:
                        continue
                    score = d.get("score", 0)
                    comments = d.get("num_comments", 0)
                    subreddit = d.get("subreddit_name_prefixed", "r/reddit")
                    title = d.get("title", "")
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
    new_ids_collected = []
    updates = []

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
                    new_ids_collected.append(uid)
                    if uid not in known_ids:
                        known_ids.add(uid)
                        title = item.get("title", "Bilinmiyor")
                        subjects = ", ".join(item.get("subjects") or ["Aranan Şahıs"])
                        desc = (item.get("description") or "")[:180]
                        if not is_baseline_run or is_tr_related(f"{title} {desc} {subjects}"):
                            updates.append({
                                "agency": "FBI Wanted",
                                "status": "YENİ KAYIT" if not is_baseline_run else "MEVCUT TR BAĞLANTILI",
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
                    new_ids_collected.append(eid)
                    if eid not in known_ids:
                        known_ids.add(eid)
                        name = f"{n.get('forename', '')} {n.get('name', '')}".strip()
                        dob = n.get("date_of_birth", "")
                        nat = ", ".join(n.get("nationalities") or [])
                        notice_link = n.get("_links", {}).get("self", {}).get("href", "https://www.interpol.int/How-we-work/Notices/Red-Notices/View-Red-Notices")
                        if not is_baseline_run or "TR" in nat or is_tr_related(label):
                            updates.append({
                                "agency": label,
                                "status": "YENİ BÜLTEN" if not is_baseline_run else "AKTİF KAYIT",
                                "entity": name or "İsimsiz Kayıt",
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
                    dataid = node.findtext("DATAID", "")
                    last_upd = node.findtext("LAST_DAY_UPDATED", "")
                    uid = f"un_{dataid}_{last_upd}"
                    new_ids_collected.append(uid)
                    if uid not in known_ids:
                        known_ids.add(uid)
                        first = node.findtext("FIRST_NAME", "")
                        second = node.findtext("SECOND_NAME", "")
                        third = node.findtext("THIRD_NAME", "")
                        full_name = " ".join(x for x in [first, second, third] if x).strip()
                        list_type = node.findtext("UN_LIST_TYPE", "BM Yaptırım Listesi")
                        comments = (node.findtext("COMMENTS1") or "")[:180]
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
            for row in reader:
                if len(row) < 4:
                    continue
                ent_num = row[0].strip()
                if not ent_num.isdigit():
                    continue
                uid = f"ofac_{ent_num}"
                new_ids_collected.append(uid)
                if uid not in known_ids:
                    known_ids.add(uid)
                    sdn_name = row[1].strip()
                    sdn_type = row[2].strip()
                    program = row[3].strip()
                    remarks = row[11].strip()[:180] if len(row) > 11 else ""
                    if not is_baseline_run or is_tr_related(f"{sdn_name} {program} {remarks}"):
                        updates.append({
                            "agency": "OFAC SDN Yaptırım Listesi",
                            "status": "YENİ EKLENDİ" if not is_baseline_run else "AKTİF TR BAĞLANTILI",
                            "entity": sdn_name,
                            "detail": f"Tür: {sdn_type} | Program: {program} — {remarks}",
                            "link": "https://sanctionssearch.ofac.treas.gov/",
                        })
    except Exception as e:
        print(f"OFAC CSV uyarısı: {e}")

    # 5) UK Sanctions List Resmi Atom Akışı (GOV.UK)
    try:
        feed = feedparser.parse("https://www.gov.uk/government/publications/the-uk-sanctions-list.atom")
        for entry in feed.entries[:25]:
            eid = f"uk_{entry.get('id', entry.get('link', ''))}"
            new_ids_collected.append(eid)
            if eid not in known_ids:
                known_ids.add(eid)
                updates.append({
                    "agency": "UK Sanctions List (GOV.UK)",
                    "status": "LİSTE GÜNCELLEMESİ",
                    "entity": entry.get("title", "UK Yaptırım Güncellemesi"),
                    "detail": (entry.get("summary") or "")[:180],
                    "link": entry.get("link", "https://www.gov.uk/government/publications/the-uk-sanctions-list"),
                })
    except Exception as e:
        print(f"UK Sanctions uyarısı: {e}")

    # 6) Kanada Sanctions Listesi (SEMA XML)
    try:
        r = requests.get(
            "https://www.international.gc.ca/world-monde/assets/office_docs/international_relations-relations_internationales/sanctions/sema-lmes.xml",
            headers=HTTP_HEADERS,
            timeout=20,
        )
        if r.status_code == 200:
            root = ET.fromstring(r.content)
            for idx, rec in enumerate(root.findall(".//record")):
                country = rec.findtext("Country", "")
                given = rec.findtext("GivenName", "")
                last = rec.findtext("LastName", "")
                entity_name = rec.findtext("Entity", "")
                full_name = entity_name or f"{given} {last}".strip()
                item_no = rec.findtext("Item", str(idx))
                uid = f"ca_{country}_{item_no}_{full_name[:30]}"
                new_ids_collected.append(uid)
                if uid not in known_ids:
                    known_ids.add(uid)
                    if not is_baseline_run or is_tr_related(f"{country} {full_name}"):
                        updates.append({
                            "agency": "Canada Sanctions List",
                            "status": "YENİ EKLENDİ" if not is_baseline_run else "AKTİF TR BAĞLANTILI",
                            "entity": full_name,
                            "detail": f"Ülke/Rejim: {country}",
                            "link": "https://www.international.gc.ca/world-monde/international_relations-relations_internationales/sanctions/consolidated-consolide.aspx",
                        })
    except Exception as e:
        print(f"Canada XML uyarısı: {e}")

    # 7) T.C. İçişleri Terör Arananlar, NCA (UK) Most Wanted ve AB Yaptırım Duyuruları
    official_web_queries = [
        ("T.C. İçişleri Terör Arananlar", '(site:terorarananlar.pol.tr OR site:icisleri.gov.tr) ("terör arananlar" OR "kırmızı kategori" OR "gri kategori" OR "malvarlığı dondurma") when:7d'),
        ("NCA (UK) Most Wanted", 'site:nationalcrimeagency.gov.uk ("most wanted" OR "arrested" OR "extradited" OR "Turkey") when:7d'),
        ("EU Financial Sanctions", '(site:finance.ec.europa.eu OR site:consilium.europa.eu) ("sanctions" OR "restrictive measures" OR "consolidated list") when:7d'),
    ]
    for agency_name, oq in official_web_queries:
        try:
            encoded_q = urllib.parse.quote(oq)
            feed = feedparser.parse(f"https://news.google.com/rss/search?q={encoded_q}&hl=en&gl=US&ceid=US:en")
            for entry in feed.entries[:10]:
                link = entry.get("link", "")
                oid = f"web_off_{link}"
                new_ids_collected.append(oid)
                if oid not in known_ids and link not in seen_urls:
                    known_ids.add(oid)
                    updates.append({
                        "agency": agency_name,
                        "status": "RESMİ DUYURU / LİSTE",
                        "entity": entry.get("title", ""),
                        "detail": "Resmi kurum kaynaklı güncel duyuru/liste güncellemesi",
                        "link": link,
                    })
        except Exception as e:
            print(f"{agency_name} web tarama uyarısı: {e}")

    # İlk çalıştırmada mailin binlerce satırla taşmasını önlemek için en fazla 15 örnek özet göster
    if is_baseline_run and len(updates) > 15:
        updates = updates[:15]

    return updates, list(known_ids)


# --- GEMINI AI ANALİZ KATMANI ---
def call_gemini_with_fallback(client, prompt, preferred_model=None):
    models_to_try = [preferred_model] if preferred_model else MODEL_CANDIDATES
    for model_name in models_to_try:
        try:
            response = client.models.generate_content(
                model=model_name,
                contents=prompt,
                config=types.GenerateContentConfig(
                    response_mime_type="application/json",
                    temperature=0.1,
                ),
            )
            return response.text, model_name
        except Exception as e:
            print(f"Model {model_name} hatası: {e}")
    return None, None


def analyze_all_items(all_items):
    if not all_items:
        return []

    for idx, item in enumerate(all_items, start=1):
        item["id"] = idx

    client = genai.Client(api_key=GEMINI_API_KEY)
    results = []
    working_model = None

    batch_size = 35
    for i in range(0, len(all_items), batch_size):
        batch = all_items[i:i + batch_size]
        items_text = "\n".join(
            [
                f"[{c['id']}] Kanal: {c['channel']} | Kaynak: {c['source']} | Not: {c['extra']} | Başlık: {c['title']}"
                for c in batch
            ]
        )

        prompt = f"""
Sen bir Ödeme ve Elektronik Para Kuruluşunda (Paycell) çalışan kıdemli MASAK Uyum (Compliance) Uzmanısın.
Aşağıdaki ulusal haber, yurt dışı haber ve sosyal medya paylaşımlarını incele. Amacımız müşteri kabul (KYC), yaptırım taraması ve şüpheli işlem (ŞİB) süreçlerinde risk teşkil eden; hakkında operasyon, gözaltı, tutuklama, soruşturma, yaptırım, arananlar listesi, sızdırılmış/ifşa edilmiş suç listeleri (ör. terör/IŞİD listesi, sahte ikamet/haksız oturum listesi, yasa dışı bahis/Curaçao ağları, hesap kiralama) veya ciddi mali suç iddiası bulunan GERÇEK/TÜZEL kişileri ve ağları tespit etmektir.

ELEME KURALLARI:
- Siyasi polemikler, genel ekonomik yorumlar, spor/magazin dedikoduları veya somut suç/risk vakası içermeyen genel paylaşımları KESİNLİKLE ELE.
- Aynı olayı anlatan birden fazla kayıt varsa sadece en kapsamlı olan 1 tanesini seç.
- Yabancı dildeki (İngilizce vb.) haber ve paylaşımların özetini (reason) ve gerekirse başlık açıklamasını TÜRKÇE yaz.
- Sosyal medya paylaşımlarında (channel: social) özellikle yüksek etkileşimli ifşa, liste paylaşımı, dolandırıcılık/bahis/hesap kiralama şikayet ve ihbarlarını yakala.

MASAK KATEGORİLERİ:
{MASAK_CATEGORIES_TEXT}

İNCELENECEK KAYITLAR:
{items_text}

Çıktıyı SADECE aşağıdaki JSON formatında bir liste olarak döndür:
[
  {{
    "id": 1,
    "sk_code": "SK-22",
    "sk_name": "Yasa dışı bahis ve kumar oynatma/oynanmasına aracılık etme",
    "entities": "Geçen şüpheli şahıs, şirket veya liste adı (açık isim yoksa 'Detay incelenmeli' yaz)",
    "reason": "1 cümlelik Türkçe uyum riski özeti"
  }}
]
Eğer riskli kayıt yoksa boş liste [] döndür.
"""
        raw_text, used_model = call_gemini_with_fallback(client, prompt, working_model)

        if raw_text is None:
            for orig in batch:
                results.append({
                    "channel": orig["channel"],
                    "sk_code": "KONTROL",
                    "sk_name": "Anahtar Kelime Eşleşmesi",
                    "entities": "Detay incelenmeli",
                    "reason": orig["extra"] or "Doğrudan kelime eşleşmesi",
                    "source": orig["source"],
                    "title": orig["title"],
                    "link": orig["link"],
                    "extra": orig["extra"],
                    "is_high_priority": True,
                })
            continue

        working_model = used_model
        try:
            parsed = json.loads(raw_text)
            id_map = {c["id"]: c for c in batch}
            for item in parsed:
                orig = id_map.get(item.get("id"))
                if orig:
                    item["channel"] = orig["channel"]
                    item["source"] = orig["source"]
                    item["title"] = orig["title"]
                    item["link"] = orig["link"]
                    item["extra"] = orig["extra"]
                    item["is_high_priority"] = item.get("sk_code") in HIGH_PRIORITY_CODES
                    results.append(item)
        except Exception as e:
            print(f"JSON parse hatası: {e}")

    return results


# --- HTML E-POSTA RAPORU OLUŞTURMA ---
def build_email_html(findings, official_updates, stats):
    today_str = datetime.now(TR_TZ).strftime("%d.%m.%Y")

    domestic_high = [f for f in findings if f["channel"] == "domestic" and f["is_high_priority"]]
    domestic_norm = [f for f in findings if f["channel"] == "domestic" and not f["is_high_priority"]]
    foreign_items = [f for f in findings if f["channel"] == "foreign"]
    social_items = [f for f in findings if f["channel"] == "social"]

    def make_news_rows(items, badge_color):
        rows = ""
        for item in items:
            extra_tag = f"<span style='background:#f3f4f6; color:#374151; padding:2px 6px; border-radius:3px; font-size:11px;'>{item['extra']}</span> " if item.get("extra") else ""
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
                    {extra_tag}<a href="{item['link']}" style="color:#0056b3; text-decoration:none; font-weight:bold;">{item['title']}</a><br>
                    <small style="color:#555;">Kaynak: {item['source']} — {item['reason']}</small>
                </td>
            </tr>
            """
        return rows

    def make_section(title, color, bg_header, items, badge_color):
        if not items:
            return ""
        return f"""
        <h3 style="color:{color}; border-bottom:2px solid {color}; padding-bottom:5px; margin-top:25px;">
            {title} ({len(items)} Kayıt)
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

    official_html = ""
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
        official_html = f"""
        <h3 style="color:#4a148c; border-bottom:2px solid #4a148c; padding-bottom:5px; margin-top:25px;">
            Resmi Kurum Arananlar & Yaptırım Listeleri ({len(official_updates)} Güncelleme)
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

    body_sections = (
        make_section("1. Yüksek Öncelikli / Kırmızı Alarm (Ulusal Basın)", "#c62828", "#fdecea", domestic_high, "#c62828")
        + official_html
        + make_section("3. Yurt Dışı Basın — Türkiye / Türk Vatandaşı Bağlantılı Vakalar", "#00695c", "#e0f2f1", foreign_items, "#00695c")
        + make_section("4. Sosyal Medya & Çevrim İçi Platformlar (X, Reddit, YouTube, TikTok, Instagram, Şikayetvar, Ekşi)", "#e65100", "#fff3e0", social_items, "#e65100")
        + make_section("5. Diğer Şüphe Kategorileri (Ulusal Basın)", "#1565c0", "#e8f0fe", domestic_norm, "#1565c0")
    )

    if not body_sections.strip():
        body_sections = "<p style='color:#2e7d32; font-weight:bold;'>Son 24 saatte taranan ulusal/yurt dışı kaynaklar, sosyal medya platformları ve resmi listelerde yeni bir uyum riski tespit edilmedi.</p>"

    return f"""
    <html>
    <body style="font-family: Arial, sans-serif; color:#222; line-height:1.5;">
        <h2 style="color:#0b3d91;">Günlük MASAK İstihbarat & Olumsuz Medya Raporu — {today_str}</h2>
        <div style="background:#f8f9fa; border:1px solid #e0e0e0; padding:12px; border-radius:6px; font-size:13px; margin-bottom:20px;">
            <strong>Tarama Özeti:</strong>
            Ulusal Basın Adayı: <strong>{stats['domestic']}</strong> |
            Yurt Dışı Basın Adayı: <strong>{stats['foreign']}</strong> |
            Sosyal Medya/Platform: <strong>{stats['social']}</strong> |
            Resmi Liste Güncellemesi: <strong>{len(official_updates)}</strong> |
            Toplam Raporlanan Risk: <strong>{len(findings) + len(official_updates)}</strong>
        </div>
        {body_sections}
        <hr style="margin-top:30px; border:none; border-top:1px solid #eee;">
        <p style="font-size:11px; color:#888;">
            Kapsam: 20 Ulusal Haber Sitesi, Yurt Dışı Basın (TR Bağlantılı), Sosyal Medya (X, Instagram, TikTok, YouTube, LinkedIn, Reddit, Şikayetvar, Ekşi Sözlük) ve Resmi Listeler (FBI, INTERPOL, BM, OFAC, UK/NCA, AB, Kanada, T.C. İçişleri).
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
    seen_urls = set(seen_data["urls"])

    domestic = fetch_domestic_news(seen_urls)
    foreign = fetch_foreign_news(seen_urls)
    social = fetch_social_media(seen_urls)
    official_updates, updated_official_ids = fetch_official_lists(seen_data["official_ids"], seen_urls)

    all_candidates = domestic + foreign + social
    stats = {
        "domestic": len(domestic),
        "foreign": len(foreign),
        "social": len(social),
    }
    print(f"Tarama tamamlandı -> Ulusal: {len(domestic)}, Yurt Dışı: {len(foreign)}, Sosyal Medya: {len(social)}, Resmi Liste: {len(official_updates)}")

    findings = analyze_all_items(all_candidates)
    total_reported = len(findings) + len(official_updates)

    html = build_email_html(findings, official_updates, stats)
    send_email(html, total_reported)

    seen_data["urls"].extend([c["link"] for c in all_candidates])
    seen_data["urls"].extend([u["link"] for u in official_updates if u.get("link")])
    seen_data["official_ids"] = updated_official_ids
    save_seen(seen_data)


if __name__ == "__main__":
    main()
