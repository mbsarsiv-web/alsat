import glob
import json
import os
import re
import time
import urllib.request
from collections import Counter
from datetime import datetime, timedelta, timezone
import pandas as pd
import yfinance as yf

ONS_TO_GRAM = 31.1034768
RESERVED_FILES = {"bolunmeler.csv", "mutabakat.csv"}
ISY_CACHE = os.path.join("veriler", "isy_bolunmeler.json")
ISY_URL = (
    "https://www.isyatirim.com.tr/_layouts/15/IsYatirim.Website/"
    "StockInfo/CompanyInfoAjax.aspx/GetSermayeArttirimlari"
)

KOD_ESLEME = {"ENRYA": "ENERY"}

# ==========================================
# TEMETTÜ STOPAJ TAKVİMİ (Resmi Gazete kararlarına göre)
# ==========================================
# En yeni tarihten eskiye doğru sıralı: (Yürürlük Tarihi, Stopaj Oranı)
# İleride stopaj oranı tekrar değişirse en başa tek satır eklemen yeterli.
TEMETTU_STOPAJ_TAKVIMI = [
    ("2024-12-22", 0.15),  # 22.12.2024 ve sonrası: %15
    ("2021-12-22", 0.10),  # 22.12.2021 - 21.12.2024 arası: %10
    ("2006-07-22", 0.15),  # 22.12.2021 öncesi: %15
]

# GYO ve stopajdan muaf diğer hisseler (%0 stopaj)
STOPAJSIZ_HISSELER = set()

# ==========================================
# MALİYET KURALLARI (İş Yatırım "Ortalama Maliyet" ile birebir uyum)
# ==========================================
# İş Yatırım ekranındaki Ortalama Maliyet şöyle hesaplanır:
#   (Σ lot × fiyat  [komisyon ve BSMV HARİÇ])  −  (Σ alınan net temettü)   ÷   güncel lot
# Satışlar maliyeti ortalama maliyet üzerinden düşürür, bedelsizler lotu artırır (maliyeti değil).
# Aşağıdaki kurumlarda alış maliyeti komisyonsuz hesaplanır. Komisyonlu maliyet istersen kurumu listeden çıkar.
KOMISYONSUZ_MALIYET_KURUMLARI = {"İş Bankası"}

# Alınan temettü, maliyetten düşülür. İş Yatırım'ın kendi ekranı bu temettüyü maliyete yansıtmadığı için
# ekran değeriyle birebir tutması adına burada hariç tutulur (temettü yine de "Temettü geliri" olarak görünür).
# Biçim: (HİSSE, "YYYY-MM-DD")  [±5 gün toleranslı kontrol edilir]
TEMETTU_MALIYETE_ETKISIZ = {("TUPRS", "2023-10-03")}

MALIYET_TOLERANS_YUZDE = 0.25  # hesaplanan ve resmi ortalama maliyet arasındaki kabul edilen fark (%)

RESMI_BOLUNMELER_VARSAYILAN = [
    {"hisse": "INDES", "tarih": "2023-11-30", "oran": 3.3482105263, "kaynak": "Resmi Ekstre"},
    {"hisse": "AKSA", "tarih": "2024-07-24", "oran": 12.0, "kaynak": "Resmi Ekstre"},
    {"hisse": "FROTO", "tarih": "2025-05-07", "oran": 10.0, "kaynak": "Resmi Ekstre"},
]

RESMI_BAKIYE_TARIHI = "2026-12-02"
RESMI_BAKIYE_VARSAYILAN = {
    ("İş Bankası", "AKSA"): 1228.0,
    ("İş Bankası", "ANHYT"): 55.0,
    ("İş Bankası", "CLEBI"): 18.0,
    ("İş Bankası", "DOAS"): 235.0,
    ("İş Bankası", "ENJSA"): 120.0,
    ("İş Bankası", "FROTO"): 1509.0,
    ("İş Bankası", "INDES"): 0.23,
    ("İş Bankası", "ISMEN"): 838.0,
    ("İş Bankası", "MASFN"): 80.0,
    ("İş Bankası", "ORZAX"): 36.0,
    ("İş Bankası", "TRGYO"): 6.0,
    ("İş Bankası", "TTRAK"): 98.0,
    ("İş Bankası", "TUPRS"): 586.0,
}

# İş Yatırım mobil ekranındaki "Ortalama Maliyet" değerleri (02.12.2026 akşamı)
RESMI_ORT_MALIYET_TARIHI = "2026-12-02"
RESMI_ORT_MALIYET_VARSAYILAN = {
    ("İş Bankası", "AKSA"): 8.227221,
    ("İş Bankası", "ANHYT"): 105.78091,
    ("İş Bankası", "CLEBI"): 1905.768889,
    ("İş Bankası", "DOAS"): 194.694128,
    ("İş Bankası", "ENJSA"): 70.705033,
    ("İş Bankası", "ISMEN"): 30.963843,
    ("İş Bankası", "TRGYO"): 96.95,
    ("İş Bankası", "TTRAK"): 688.261122,
    ("İş Bankası", "TUPRS"): 128.549274,
}


def temettu_stopaj_orani(hisse: str, dt: pd.Timestamp) -> float:
    """Dağıtım tarihine ve hisse türüne göre geçerli temettü stopaj oranını döndürür."""
    h = str(hisse).strip().upper()
    if h in STOPAJSIZ_HISSELER or h.endswith("GYO"):
        return 0.0
    for baslangic, oran in TEMETTU_STOPAJ_TAKVIMI:
        if dt >= pd.Timestamp(baslangic):
            return float(oran)
    return 0.15


def is_ruchan(hisse: str, all_tickers: set) -> bool:
    h = str(hisse).strip().upper()
    if len(h) == 6 and h.endswith("R"):
        return True
    if len(h) >= 5 and h.endswith("R") and h[:-1] in all_tickers:
        return True
    return False


def is_temettu_etkisiz(hisse: str, tarih_iso: str) -> bool:
    dt = pd.Timestamp(tarih_iso)
    for h, t in TEMETTU_MALIYETE_ETKISIZ:
        if h == hisse and abs((dt - pd.Timestamp(t)).days) <= 5:
            return True
    return False


def deduplicate_cross_file(df: pd.DataFrame):
    """Farklı CSV dosyaları arasında çakışan kopyaları maksimum frekans mantığıyla otomatik eler.
    - Aynı dosya içindeki gerçek çift emirler (ör. aynı gün aynı fiyattan 2 ayrı alış) korunur.
    - Resmi ekstreler (islemler.csv ve diğer ekstreler) manuel_islemler.csv'ye göre önceliklidir;
      manuel girilen bir işlemin resmi ekstresi sonradan yüklenirse ekstredeki kayıt tutulur,
      manuel kopya otomatik elenir (fiyat 2 ondalığa yuvarlanarak binde bir kuruşluk takas farkı aşılır).
    - Elenen her satır şeffaflık için loglanır."""
    seen_total = Counter()
    keep_indices = set()
    dropped_log = []

    def file_priority(p: str):
        base = os.path.basename(p).lower()
        if p == "islemler.csv":
            return (0, p)
        if base == "manuel_islemler.csv":
            return (2, p)
        return (1, p)

    file_order = sorted(df["KAYNAK"].unique().tolist(), key=file_priority)

    for kaynak in file_order:
        sub = df[df["KAYNAK"] == kaynak]
        file_counts = Counter()
        for idx, row in sub.iterrows():
            tip = row["ISLEM_TIPI"]
            key = (
                row["TARIH_ISO"],
                row["ARACI_KURUM"],
                row["HISSE"],
                tip,
                round(float(row["LOT_NUM"]), 4),
                round(float(row["FIYAT_NUM"]), 2),
                round(float(row["TOPLAM_NUM"]), 2) if tip == "TEMETTÜ" else 0.0,
            )
            occ = file_counts[key]
            file_counts[key] += 1
            if occ >= seen_total[key]:
                keep_indices.add(idx)
            else:
                dropped_log.append(
                    f"{row['TARIH_ISO']} {row['ARACI_KURUM']} {row['HISSE']} "
                    f"{tip} {row['LOT_NUM']} lot @ {row['FIYAT_NUM']} "
                    f"({row['TOPLAM_NUM']} TL) [{kaynak}]"
                )
        for k, cnt in file_counts.items():
            if cnt > seen_total[k]:
                seen_total[k] = cnt

    filtered_df = df.loc[df.index.isin(keep_indices)].reset_index(drop=True)
    return filtered_df, dropped_log


def get_close_series(ticker: str, start_str: str, end_str: str) -> pd.Series:
    df = yf.download(ticker, start=start_str, end=end_str, auto_adjust=True, progress=False)
    if df is None or df.empty:
        raise RuntimeError(f"{ticker} verisi çekilemedi.")
    close = df["Close"]
    if isinstance(close, pd.DataFrame):
        close = close.iloc[:, 0]
    close = close.dropna()
    close.index = pd.to_datetime(close.index).tz_localize(None).normalize()
    close = close[~close.index.duplicated(keep="last")].sort_index()
    return close


def fetch_latest_stock_prices(tickers: list) -> dict:
    prices = {}
    unique_tickers = sorted(set(t for t in tickers if t))
    if not unique_tickers:
        return prices

    yf_symbols = [f"{t}.IS" for t in unique_tickers]
    try:
        df = yf.download(yf_symbols, period="10d", auto_adjust=False, progress=False, group_by="ticker")
        if df is not None and not df.empty:
            if len(yf_symbols) == 1:
                close = df["Close"].dropna()
                if not close.empty:
                    prices[unique_tickers[0]] = round(float(close.iloc[-1]), 4)
            else:
                for t in unique_tickers:
                    sym = f"{t}.IS"
                    try:
                        if sym in df.columns.get_level_values(0):
                            close = df[sym]["Close"].dropna()
                            if not close.empty:
                                prices[t] = round(float(close.iloc[-1]), 4)
                    except Exception:
                        continue
    except Exception as exc:
        print(f"Toplu fiyat indirme hatası: {exc}")

    for t in unique_tickers:
        if t in prices:
            continue
        try:
            hist = yf.Ticker(f"{t}.IS").history(period="10d", auto_adjust=False)
            if hist is not None and not hist.empty:
                close = hist["Close"].dropna()
                if not close.empty:
                    prices[t] = round(float(close.iloc[-1]), 4)
        except Exception:
            continue
    return prices


def parse_flexible_date(val) -> pd.Timestamp:
    s = str(val).strip()
    for fmt in ("%Y-%m-%d", "%d.%m.%Y", "%d/%m/%Y", "%Y/%m/%d"):
        try:
            return pd.to_datetime(s, format=fmt).normalize()
        except Exception:
            continue
    return pd.to_datetime(s, dayfirst=True).normalize()


def parse_flexible_num(val) -> float:
    if pd.isna(val):
        return 0.0
    if isinstance(val, (int, float)):
        return float(val)
    s = str(val).strip().replace("₺", "").replace("TL", "").replace(" ", "")
    if "," in s and "." in s:
        if s.rfind(",") > s.rfind("."):
            s = s.replace(".", "").replace(",", ".")
        else:
            s = s.replace(",", "")
    elif "," in s:
        s = s.replace(",", ".")
    return float(s) if s else 0.0


def clean_num(val: float, decimals: int = 4):
    r = round(float(val), decimals)
    if abs(r - round(r)) < 1e-6:
        return int(round(r))
    return r


def load_all_csv_files() -> pd.DataFrame:
    file_paths = []
    if os.path.exists("islemler.csv"):
        file_paths.append("islemler.csv")

    if os.path.isdir("veriler"):
        for p in sorted(glob.glob(os.path.join("veriler", "*.csv"))):
            if os.path.basename(p).lower() in RESERVED_FILES:
                continue
            file_paths.append(p)

    if not file_paths:
        raise RuntimeError("Okunacak işlem CSV dosyası bulunamadı.")

    frames = []
    for path in file_paths:
        norm_path = path.replace("\\", "/")
        try:
            df = pd.read_csv(path, encoding="utf-8-sig")
        except UnicodeDecodeError:
            df = pd.read_csv(path, encoding="cp1254")
        if df.empty:
            continue

        col_map = {}
        for c in df.columns:
            key = (
                str(c).strip().upper()
                .replace("İ", "I").replace("Ş", "S").replace("Ğ", "G")
                .replace("Ü", "U").replace("Ö", "O").replace("Ç", "C")
                .replace(" ", "_")
            )
            col_map[c] = key
        df = df.rename(columns=col_map)

        required = ["TARIH", "ARACI_KURUM", "HISSE", "ISLEM_TIPI", "LOT_SAYISI", "FIYAT"]
        missing = [c for c in required if c not in df.columns]
        if missing:
            print(f"UYARI: {norm_path} atlandı, eksik sütunlar: {missing}")
            continue

        df["KAYNAK"] = norm_path
        df["SATIR_NO"] = range(len(df))
        frames.append(df)

    if not frames:
        return pd.DataFrame(
            columns=["TARIH", "ARACI_KURUM", "HISSE", "ISLEM_TIPI", "LOT_SAYISI",
                     "FIYAT", "TOPLAM_DEGER", "KAYNAK", "SATIR_NO"]
        )
    return pd.concat(frames, ignore_index=True)


def load_manual_splits() -> list:
    path = os.path.join("veriler", "bolunmeler.csv")
    if not os.path.exists(path):
        return []
    try:
        df = pd.read_csv(path, encoding="utf-8-sig")
    except Exception:
        return []
    if df.empty:
        return []

    out = []
    for _, r in df.iterrows():
        try:
            hisse = str(r["HISSE"]).strip().upper()
            hisse = KOD_ESLEME.get(hisse, hisse)
            dt = parse_flexible_date(r["TARIH"]).strftime("%Y-%m-%d")
            oran = parse_flexible_num(r["ORAN"])
            if hisse and oran > 0:
                out.append({"hisse": hisse, "tarih": dt, "oran": float(oran), "kaynak": "Manuel"})
        except Exception:
            continue
    return out


def load_manual_mutabakat():
    """Dönüş: (lot bakiyeleri, ortalama maliyetler). mutabakat.csv sütunları:
    ARACI_KURUM, HISSE, RESMI_BAKIYE, RESMI_ORT_MALIYET (son sütun eski dosyalarda olmayabilir).
    Bir hücre boş bırakılırsa varsayılan değer silinir."""
    bakiye = dict(RESMI_BAKIYE_VARSAYILAN)
    maliyet = dict(RESMI_ORT_MALIYET_VARSAYILAN)
    path = os.path.join("veriler", "mutabakat.csv")
    if not os.path.exists(path):
        return bakiye, maliyet
    try:
        df = pd.read_csv(path, encoding="utf-8-sig")
    except Exception:
        return bakiye, maliyet
    if df.empty:
        return bakiye, maliyet

    has_bakiye = "RESMI_BAKIYE" in df.columns
    has_maliyet = "RESMI_ORT_MALIYET" in df.columns

    for _, r in df.iterrows():
        try:
            kurum = str(r["ARACI_KURUM"]).strip()
            hisse = str(r["HISSE"]).strip().upper()
            hisse = KOD_ESLEME.get(hisse, hisse)
        except Exception:
            continue

        if has_bakiye:
            try:
                val = r["RESMI_BAKIYE"]
                if pd.isna(val) or str(val).strip() == "":
                    bakiye.pop((kurum, hisse), None)
                else:
                    bakiye[(kurum, hisse)] = float(parse_flexible_num(val))
            except Exception:
                pass

        if has_maliyet:
            try:
                val = r["RESMI_ORT_MALIYET"]
                if pd.isna(val) or str(val).strip() == "":
                    maliyet.pop((kurum, hisse), None)
                else:
                    maliyet[(kurum, hisse)] = float(parse_flexible_num(val))
            except Exception:
                pass
    return bakiye, maliyet


# ==========================================
# MALİYET HESABI
# ==========================================
def maliyet_bazi(kurum: str, tip: str, lot_ham: float, fiyat_ham: float, toplam_tl: float) -> float:
    """Bir kaydın pozisyon maliyetine eklenen tutarı.
    İş Yatırım'da alış maliyeti = lot × fiyat (komisyon + BSMV hariç). Diğer durumlarda toplam tutar."""
    if tip == "TEMETTÜ":
        return toplam_tl
    if kurum in KOMISYONSUZ_MALIYET_KURUMLARI and tip == "ALIŞ" and lot_ham > 0 and fiyat_ham > 0:
        return round(lot_ham * fiyat_ham, 2)
    return toplam_tl


def hesapla_pozisyon_maliyeti(rows: list):
    """Tek bir kurum+hisse için kronolojik ortalama maliyet.
    Dönüş: (kalan lot, toplam maliyet TL, maliyetten düşülen temettü, maliyete etkisiz temettü geliri)
    Kurallar index.html içindeki computePortfolioRows ile aynıdır."""
    def sira(r):
        tip = str(r["islem_tipi"])
        rank = 2 if "SATIŞ" in tip else (1 if tip == "TEMETTÜ" else 0)
        return (str(r["tarih"]), rank)

    lot = 0.0
    maliyet = 0.0
    temettu_dusen = 0.0
    temettu_gelir = 0.0
    for r in sorted(rows, key=sira):
        tip = str(r["islem_tipi"])
        tl = float(r.get("toplam_deger") or 0)
        if tip == "TEMETTÜ":
            etkili = int(r.get("maliyete_etki", 1)) == 1
            if etkili and lot > 0.005 and maliyet > 0:
                dus = min(tl, maliyet)
                maliyet -= dus
                temettu_dusen += dus
                temettu_gelir += tl - dus
            else:
                temettu_gelir += tl
            continue

        l = float(r["lot"])
        if "SATIŞ" in tip:
            if lot > 0:
                dus_lot = min(l, lot)
                maliyet -= maliyet * (dus_lot / lot)
            lot -= l
            if abs(lot) < 0.005:
                lot = 0.0
                maliyet = 0.0
        else:
            lot += l
            m = r.get("maliyet_tutari")
            maliyet += float(m) if m is not None and not pd.isna(m) else tl
    return lot, maliyet, temettu_dusen, temettu_gelir


# ==========================================
# İŞ YATIRIM BÖLÜNME & TEMETTÜ KAYNAĞI (+ kalıcı önbellek)
# ==========================================
def _norm_key(k: str) -> str:
    return (str(k).upper().replace("İ", "I").replace("Ü", "U").replace("Ş", "S")
            .replace("Ğ", "G").replace("Ö", "O").replace("Ç", "C"))


def _isy_parse_date(v):
    if v is None or v == "":
        return None
    s = str(v)
    m = re.search(r"/Date\((-?\d+)", s)
    if m:
        return pd.Timestamp(int(m.group(1)), unit="ms").normalize()
    try:
        return parse_flexible_date(s[:10] if re.match(r"\d{4}-\d{2}-\d{2}", s) else s)
    except Exception:
        return None


def _isy_num(v) -> float:
    try:
        return float(parse_flexible_num(v)) if v is not None else 0.0
    except Exception:
        return 0.0


def _isy_post(hisse: str) -> list:
    payload = json.dumps({
        "hisseKodu": hisse, "hisseTanimKodu": "", "yil": 0,
        "zaman": "HEPSI", "endeksKodu": "09", "sektorKodu": "",
    }).encode("utf-8")
    req = urllib.request.Request(
        ISY_URL, data=payload, method="POST",
        headers={
            "Content-Type": "application/json; charset=UTF-8",
            "User-Agent": "Mozilla/5.0",
            "Referer": "https://www.isyatirim.com.tr/",
        },
    )
    with urllib.request.urlopen(req, timeout=25) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    d = data.get("d", data)
    if isinstance(d, str):
        d = json.loads(d)
    return d if isinstance(d, list) else []


def _isy_extract_splits_and_dividends(records: list, hisse: str, today_dt: pd.Timestamp, debug: dict):
    """Tek İş Yatırım yanıtından hem bedelsiz bölünmeleri hem gerçekleşen nakit temettüleri çıkarır.
    Stopaj oranları (22.12.2024 sonrası %15, öncesi %10, GYO %0) otomatik uygulanır."""
    splits = []
    dividends = []
    seen_div_dates = set()

    for rec in records:
        if not isinstance(rec, dict):
            continue
        keys = {_norm_key(k): v for k, v in rec.items()}
        if not debug.get("ornek_alanlar"):
            debug["ornek_alanlar"] = list(rec.keys())

        dt = None
        for k, v in keys.items():
            if "TARIH" in k:
                dt = _isy_parse_date(v)
                if dt is not None:
                    break
        if dt is None:
            continue
        dt_iso = dt.strftime("%Y-%m-%d")

        # 1) Bedelsiz (İK + Temettü) oranlarından bölünme çarpanı
        ik = tem = 0.0
        for k, v in keys.items():
            if "BEDELSIZ" in k and "TEMETTU" in k:
                tem = max(tem, _isy_num(v))
            elif "BEDELSIZ" in k and "ORAN" in k:
                ik = max(ik, _isy_num(v))
            elif "BEDELSIZ" in k and ("IK" in k or "ARTIRIM" in k) and not ik:
                ik = _isy_num(v)
        toplam_bedelsiz = ik + tem
        if toplam_bedelsiz > 0:
            splits.append({
                "hisse": hisse,
                "tarih": dt_iso,
                "oran": round(1.0 + toplam_bedelsiz / 100.0, 8),
                "kaynak": "İş Yatırım",
            })

        # 2) Gerçekleşen nakit temettü (planlanan gelecek tarihler hariç)
        if dt <= today_dt:
            net_oran = 0.0
            brut_oran = 0.0
            hisse_basi = 0.0
            for k, v in keys.items():
                if "NAKIT" in k and "NET" in k:
                    net_oran = max(net_oran, _isy_num(v))
                elif "NAKIT" in k and ("BRUT" in k or "ORAN" in k) and "NET" not in k and "DAGIT" not in k:
                    brut_oran = max(brut_oran, _isy_num(v))
                elif "HISSE_BASI" in k or ("NAKIT" in k and "HISSE" in k):
                    hisse_basi = max(hisse_basi, _isy_num(v))

            stopaj = temettu_stopaj_orani(hisse, dt)
            net_tl = 0.0
            brut_tl = 0.0
            if net_oran > 0:
                net_tl = net_oran / 100.0
                if brut_oran > 0:
                    brut_tl = brut_oran / 100.0
                elif hisse_basi > 0:
                    brut_tl = hisse_basi
                else:
                    brut_tl = net_tl / (1.0 - stopaj) if stopaj < 1.0 else net_tl
                if brut_tl > 0 and net_tl <= brut_tl:
                    stopaj = round(1.0 - (net_tl / brut_tl), 4)
            elif brut_oran > 0 or hisse_basi > 0:
                brut_tl = (brut_oran / 100.0) if brut_oran > 0 else hisse_basi
                net_tl = brut_tl * (1.0 - stopaj)

            if net_tl > 0 and dt_iso not in seen_div_dates:
                seen_div_dates.add(dt_iso)
                dividends.append({
                    "hisse": hisse,
                    "tarih": dt_iso,
                    "net_tl": round(net_tl, 6),
                    "brut_tl": round(brut_tl, 6),
                    "stopaj_yuzde": round(stopaj * 100.0, 2),
                    "kaynak": "İş Yatırım",
                })

    return splits, dividends


def fetch_isy_data(tickers: list, today_dt: pd.Timestamp):
    """Dönüş: (bölünme listesi, temettü listesi, başarıyla sorgulanan hisseler).
    Başarısızlıkta önbellekteki son iyi kopya kullanılır."""
    cache = {}
    if os.path.exists(ISY_CACHE):
        try:
            with open(ISY_CACHE, "r", encoding="utf-8") as f:
                cache = json.load(f)
        except Exception:
            cache = {}

    all_splits, all_dividends, ok_set, debug = [], [], set(), {}
    for hisse in sorted(set(tickers)):
        try:
            recs = _isy_post(hisse)
            sp, dv = _isy_extract_splits_and_dividends(recs, hisse, today_dt, debug)
            cache[hisse] = {
                "guncelleme": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
                "bolunmeler": sp,
                "temettuler": dv,
                "kayit": len(recs),
            }
            if recs:
                ok_set.add(hisse)
            time.sleep(0.4)
        except Exception as exc:
            print(f"İş Yatırım sorgusu başarısız ({hisse}): {exc} -> önbellek kullanılıyor")

        entry = cache.get(hisse)
        if entry:
            all_splits.extend(entry.get("bolunmeler", []))
            all_dividends.extend(entry.get("temettuler", []))
            if hisse not in ok_set and entry.get("kayit", 0) > 0:
                ok_set.add(hisse)

    if debug.get("ornek_alanlar"):
        print("İş Yatırım alan adları:", debug["ornek_alanlar"])
    elif tickers:
        print("UYARI: İş Yatırım hiç kayıt döndürmedi, Yahoo yedeği kullanılacak.")

    try:
        os.makedirs("veriler", exist_ok=True)
        with open(ISY_CACHE, "w", encoding="utf-8") as f:
            json.dump(cache, f, ensure_ascii=False, indent=1)
    except Exception as exc:
        print(f"Önbellek yazılamadı: {exc}")
    return all_splits, all_dividends, ok_set


def fetch_yahoo_splits(tickers: list, min_dt: pd.Timestamp) -> list:
    yahoo_list = []
    for hisse in sorted(set(tickers)):
        try:
            tk = yf.Ticker(f"{hisse}.IS")
            sp = tk.splits
            if sp is None or len(sp) == 0:
                continue
            sp.index = pd.to_datetime(sp.index).tz_localize(None).normalize()
            for dt, ratio in sp.items():
                ratio_f = float(ratio)
                if dt >= min_dt and ratio_f > 0 and abs(ratio_f - 1.0) > 1e-4:
                    yahoo_list.append({
                        "hisse": hisse, "tarih": dt.strftime("%Y-%m-%d"),
                        "oran": round(ratio_f, 8), "kaynak": "Yahoo Finance",
                    })
        except Exception as exc:
            print(f"Bölünme sorgusu atlandı ({hisse}): {exc}")
    return yahoo_list


def merge_splits(manual, default, isy, yahoo, active_tickers, isy_ok, uyarilar):
    """Öncelik: Manuel > Resmi Ekstre > İş Yatırım > Yahoo (yalnızca yedek). ±14 gün içindeki aynı hisse tekilleştirilir."""
    merged = []

    def find_near(hisse, dt_str):
        dt = pd.Timestamp(dt_str)
        for item in merged:
            if item["hisse"] == hisse and abs((pd.Timestamp(item["tarih"]) - dt).days) <= 14:
                return item
        return None

    for group in (manual, default, isy, yahoo):
        for sp in group:
            if sp["hisse"] not in active_tickers and sp["kaynak"] != "Manuel":
                continue
            near = find_near(sp["hisse"], sp["tarih"])
            if near is None:
                # Yahoo, İş Yatırım'ın başarıyla sorgulandığı hissede yeni bölünme uyduramaz
                if sp["kaynak"] == "Yahoo Finance" and sp["hisse"] in isy_ok:
                    uyarilar.append(f"{sp['hisse']} {sp['tarih']}: Yahoo ×{sp['oran']} diyor, İş Yatırım'da yok (yok sayıldı)")
                    continue
                merged.append(sp)
            elif abs(near["oran"] - sp["oran"]) / max(near["oran"], 1e-9) > 0.02:
                uyarilar.append(
                    f"{sp['hisse']} {sp['tarih']}: {near['kaynak']} ×{round(near['oran'], 4)} ≠ {sp['kaynak']} ×{round(sp['oran'], 4)}"
                )

    final_list = []
    for sp in merged:
        if abs(sp["oran"] - 1.0) <= 1e-4:
            continue
        final_list.append({
            "hisse": sp["hisse"], "tarih": sp["tarih"],
            "oran": round(float(sp["oran"]), 6),
            "yuzde": round((float(sp["oran"]) - 1.0) * 100.0, 2),
            "kaynak": sp["kaynak"],
        })
    final_list.sort(key=lambda x: (x["tarih"], x["hisse"]), reverse=True)
    return final_list


def get_post_split_ref_price(hisse, split_dt, cache):
    key = (hisse, split_dt.strftime("%Y-%m-%d"))
    if key in cache:
        return cache[key]
    try:
        start = (split_dt - timedelta(days=5)).strftime("%Y-%m-%d")
        end = (split_dt + timedelta(days=10)).strftime("%Y-%m-%d")
        s = get_close_series(f"{hisse}.IS", start, end)
        after = s[s.index >= split_dt]
        val = float(after.iloc[0]) if not after.empty else float(s.iloc[-1])
        cache[key] = val
        return val
    except Exception:
        cache[key] = None
        return None


def main():
    df = load_all_csv_files()

    if df.empty:
        cikti = {
            "son_guncelleme": datetime.now(timezone(timedelta(hours=3))).strftime("%d.%m.%Y %H:%M"),
            "toplam_islem": 0, "temettu_sayisi": 0, "guncel_dolar": 0, "guncel_gr_altin": 0,
            "guncel_fiyatlar": {}, "dosyalar": [], "bolunmeler": [], "mutabakat": [],
            "bolunme_uyarilari": [], "resmi_bakiye_tarihi": RESMI_BAKIYE_TARIHI,
            "resmi_ort_maliyet_tarihi": RESMI_ORT_MALIYET_TARIHI,
            "kontrol_ozet": {"toplam_pozisyon": 0, "tutan": 0, "farkli": 0, "negatif": 0,
                             "bekleyen": 0, "tutar_hatasi": 0,
                             "maliyet_tutan": 0, "maliyet_farkli": 0, "maliyet_bekleyen": 0},
            "islemler": [],
        }
        with open("veriler.json", "w", encoding="utf-8") as f:
            json.dump(cikti, f, ensure_ascii=False, separators=(",", ":"))
        return

    df["TARIH_DT"] = df["TARIH"].apply(parse_flexible_date)
    df["TARIH_ISO"] = df["TARIH_DT"].dt.strftime("%Y-%m-%d")
    df["ARACI_KURUM"] = df["ARACI_KURUM"].astype(str).str.strip()
    df["HISSE"] = df["HISSE"].astype(str).str.strip().str.upper().replace(KOD_ESLEME)
    df["ISLEM_TIPI"] = df["ISLEM_TIPI"].astype(str).str.strip().str.upper()
    df["LOT_NUM"] = df["LOT_SAYISI"].apply(parse_flexible_num)
    df["FIYAT_NUM"] = df["FIYAT"].apply(parse_flexible_num)

    # Toplam değer boşsa veya 0 ise (manuel girişler dahil) lot × fiyat
    if "TOPLAM_DEGER" in df.columns:
        df["TOPLAM_NUM"] = df["TOPLAM_DEGER"].apply(parse_flexible_num)
        zero_mask = df["TOPLAM_NUM"] == 0
        df.loc[zero_mask, "TOPLAM_NUM"] = df.loc[zero_mask, "LOT_NUM"] * df.loc[zero_mask, "FIYAT_NUM"]
    else:
        df["TOPLAM_NUM"] = df["LOT_NUM"] * df["FIYAT_NUM"]

    # Dosyalar arası çakışan kopyaları otomatik temizle (aynı dosya içi çift emirler korunur)
    df, dropped_log = deduplicate_cross_file(df)

    df = df.sort_values(
        by=["TARIH_DT", "ARACI_KURUM", "HISSE", "SATIR_NO"],
        ascending=[False, True, True, True],
    ).reset_index(drop=True)

    all_ticker_set = set(df["HISSE"].unique().tolist())

    min_dt = df["TARIH_DT"].min() - timedelta(days=10)
    today_dt = pd.Timestamp.utcnow().tz_localize(None).normalize()
    max_dt = max(df["TARIH_DT"].max(), today_dt)

    start_str = min_dt.strftime("%Y-%m-%d")
    end_str = (max_dt + timedelta(days=2)).strftime("%Y-%m-%d")
    full_idx = pd.date_range(start=min_dt, end=max_dt, freq="D")

    usd_series = get_close_series("USDTRY=X", start_str, end_str).reindex(full_idx).ffill().bfill()
    ons_series = get_close_series("GC=F", start_str, end_str).reindex(full_idx).ffill().bfill()
    gram_altin_series = (ons_series * usd_series) / ONS_TO_GRAM

    guncel_dolar = round(float(usd_series.iloc[-1]), 4)
    guncel_gr_altin = round(float(gram_altin_series.iloc[-1]), 2)

    # Bölünmeler & Temettüler: hisse listesi her çalıştırmada tüm işlemlerden (ekstre + manuel) türetilir
    stock_mask = (~df["ISLEM_TIPI"].str.contains("FON", na=False)) & (
        ~df["HISSE"].apply(lambda h: is_ruchan(h, all_ticker_set))
    )
    stock_tickers = sorted(df.loc[stock_mask, "HISSE"].unique().tolist())
    uyarilar = []

    manual_splits = load_manual_splits()
    isy_splits, isy_dividends, isy_ok = fetch_isy_data(stock_tickers, today_dt)
    yahoo_splits = fetch_yahoo_splits(stock_tickers, df["TARIH_DT"].min())
    bolunmeler = merge_splits(manual_splits, RESMI_BOLUNMELER_VARSAYILAN, isy_splits,
                              yahoo_splits, set(stock_tickers), isy_ok, uyarilar)

    splits_by_ticker = {}
    for sp in bolunmeler:
        splits_by_ticker.setdefault(sp["hisse"], []).append((pd.Timestamp(sp["tarih"]), float(sp["oran"])))

    divs_by_ticker = {}
    for dv in isy_dividends:
        divs_by_ticker.setdefault(dv["hisse"], []).append(dv)

    ref_price_cache = {}
    kayitlar = []

    for _, row in df.iterrows():
        dt = row["TARIH_DT"]
        hisse = row["HISSE"]
        tip = row["ISLEM_TIPI"]
        kurum = row["ARACI_KURUM"]
        lot_ham = float(row["LOT_NUM"])
        fiyat_ham = float(row["FIYAT_NUM"])
        toplam_tl = round(float(row["TOPLAM_NUM"]), 2)
        temettu_mu = (tip == "TEMETTÜ")

        mult = 1.0
        if (not temettu_mu) and ("FON" not in tip) and (not is_ruchan(hisse, all_ticker_set)) and (hisse in splits_by_ticker):
            for s_dt, s_ratio in splits_by_ticker[hisse]:
                day_diff = (s_dt - dt).days
                if day_diff > 3:
                    mult *= s_ratio  # işlemden sonraki bölünme -> uygula
                elif -3 <= day_diff <= 3:
                    # sınır bölge: fiyat bölünme öncesi mi sonrası mı?
                    ref_p = get_post_split_ref_price(hisse, s_dt, ref_price_cache)
                    if ref_p and ref_p > 0 and fiyat_ham > 0:
                        err_without = abs(fiyat_ham - ref_p) / ref_p
                        err_with = abs((fiyat_ham / s_ratio) - ref_p) / ref_p
                        if err_with < err_without:
                            mult *= s_ratio
                    elif day_diff > 0:
                        mult *= s_ratio
                # day_diff < -3: bölünme işlemden önce -> dokunma

        lot_adj = lot_ham * mult
        fiyat_adj = (fiyat_ham / mult) if mult > 0 else fiyat_ham

        dolar_tl = round(float(usd_series.loc[dt]), 4)
        gr_altin_tl = round(float(gram_altin_series.loc[dt]), 2)

        # Pozisyon maliyetine giren tutar (İş Yatırım: komisyonsuz) ve TL/USD/altın karşılıkları
        maliyet_tutari = round(float(maliyet_bazi(kurum, tip, lot_ham, fiyat_ham, toplam_tl)), 2)
        komisyon = round(max(toplam_tl - maliyet_tutari, 0.0), 2) if tip == "ALIŞ" else 0.0
        maliyete_etki = 0 if (temettu_mu and is_temettu_etkisiz(hisse, row["TARIH_ISO"])) else 1
        stopaj_yuzde = round(temettu_stopaj_orani(hisse, dt) * 100.0, 2) if temettu_mu else 0.0

        kayitlar.append({
            "tarih": row["TARIH_ISO"],
            "araci_kurum": kurum,
            "hisse": hisse,
            "islem_tipi": tip,
            "lot": clean_num(lot_adj, 4),
            "fiyat": round(fiyat_adj, 4),
            "lot_ham": clean_num(lot_ham, 4),
            "fiyat_ham": round(fiyat_ham, 4),
            "bolunme_carpani": round(mult, 6),
            "toplam_deger": toplam_tl,
            "maliyet_tutari": maliyet_tutari,
            "komisyon": komisyon,
            "maliyete_etki": maliyete_etki,
            "stopaj_yuzde": stopaj_yuzde,
            "dolar_tl": dolar_tl,
            "gr_altin_tl": gr_altin_tl,
            "dolar_karsiligi": round(toplam_tl / dolar_tl, 2) if dolar_tl > 0 else 0,
            "gr_altin_karsiligi": round(toplam_tl / gr_altin_tl, 4) if gr_altin_tl > 0 else 0,
            "maliyet_dolar": round(maliyet_tutari / dolar_tl, 2) if dolar_tl > 0 else 0,
            "maliyet_gr_altin": round(maliyet_tutari / gr_altin_tl, 4) if gr_altin_tl > 0 else 0,
            "kaynak": str(row["KAYNAK"]),
            "satir_no": int(row["SATIR_NO"]),
        })

    # ==========================================
    # OTOMATİK TEMETTÜ ÜRETİMİ (İş Yatırım verisinden, stopaj düşülmüş net tutar)
    # Ekstrede/CSV'de zaten kayıtlı (±10 gün) temettüler atlanır; eksik olanlar otomatik eklenir.
    # ==========================================
    oto_temettu_sayisi = 0
    by_kh = {}
    for k in kayitlar:
        by_kh.setdefault((k["araci_kurum"], k["hisse"]), []).append(k)

    for (kurum, hisse), rows in by_kh.items():
        if hisse not in divs_by_ticker:
            continue
        if any("FON" in r["islem_tipi"] for r in rows) or is_ruchan(hisse, all_ticker_set):
            continue

        mevcut_tem_tarihler = [pd.Timestamp(r["tarih"]) for r in rows if r["islem_tipi"] == "TEMETTÜ"]
        trade_rows = [r for r in rows if r["islem_tipi"] != "TEMETTÜ"]

        for dv in divs_by_ticker[hisse]:
            d_dt = pd.Timestamp(dv["tarih"])
            if d_dt < min_dt or d_dt > today_dt:
                continue
            # Ekstrede/CSV'de aynı döneme ait temettü zaten varsa mükerrer ekleme
            if any(abs((d_dt - mt).days) <= 10 for mt in mevcut_tem_tarihler):
                continue

            # Temettü dağıtım tarihinden ÖNCE (tarih < dağıtım tarihi) elde bulunan bölünmeli lot
            adj_lot_before = 0.0
            for r in trade_rows:
                if r["tarih"] < dv["tarih"]:
                    sign = -1.0 if "SATIŞ" in r["islem_tipi"] else 1.0
                    adj_lot_before += float(r["lot"]) * sign
            if adj_lot_before <= 0.005:
                continue

            # Dağıtım tarihinden SONRA gerçekleşen bölünmeleri geri alarak o günkü gerçek lotu bul
            future_mult = 1.0
            for s_dt, s_ratio in splits_by_ticker.get(hisse, []):
                if s_dt > d_dt:
                    future_mult *= s_ratio
            lot_at_ex = adj_lot_before / future_mult if future_mult > 0 else adj_lot_before

            toplam_tl = round(lot_at_ex * float(dv["net_tl"]), 2)
            if toplam_tl <= 0:
                continue

            lookup_dt = min(max(d_dt, full_idx[0]), full_idx[-1])
            dolar_tl = round(float(usd_series.loc[lookup_dt]), 4)
            gr_altin_tl = round(float(gram_altin_series.loc[lookup_dt]), 2)
            maliyete_etki = 0 if is_temettu_etkisiz(hisse, dv["tarih"]) else 1
            stopaj_yuzde = float(dv.get("stopaj_yuzde", round(temettu_stopaj_orani(hisse, d_dt) * 100.0, 2)))

            kayitlar.append({
                "tarih": dv["tarih"],
                "araci_kurum": kurum,
                "hisse": hisse,
                "islem_tipi": "TEMETTÜ",
                "lot": 0,
                "fiyat": 0,
                "lot_ham": 0,
                "fiyat_ham": 0,
                "bolunme_carpani": 1.0,
                "toplam_deger": toplam_tl,
                "maliyet_tutari": toplam_tl,
                "komisyon": 0.0,
                "maliyete_etki": maliyete_etki,
                "stopaj_yuzde": stopaj_yuzde,
                "dolar_tl": dolar_tl,
                "gr_altin_tl": gr_altin_tl,
                "dolar_karsiligi": round(toplam_tl / dolar_tl, 2) if dolar_tl > 0 else 0,
                "gr_altin_karsiligi": round(toplam_tl / gr_altin_tl, 4) if gr_altin_tl > 0 else 0,
                "maliyet_dolar": round(toplam_tl / dolar_tl, 2) if dolar_tl > 0 else 0,
                "maliyet_gr_altin": round(toplam_tl / gr_altin_tl, 4) if gr_altin_tl > 0 else 0,
                "kaynak": "İş Yatırım (Oto)",
                "satir_no": -1,
            })
            oto_temettu_sayisi += 1

    kayitlar.sort(key=lambda x: (x["tarih"], x["araci_kurum"], x["hisse"]), reverse=True)

    # Kurum + Hisse bazlı mutabakat (lot + ortalama maliyet)
    resmi_map, resmi_maliyet_map = load_manual_mutabakat()
    df_k = pd.DataFrame(kayitlar)
    df_k["SIGN"] = df_k["islem_tipi"].apply(lambda x: -1.0 if "SATIŞ" in x else 1.0)
    df_k["HAM_NET"] = df_k["lot_ham"] * df_k["SIGN"]
    df_k["ADJ_NET"] = df_k["lot"] * df_k["SIGN"]

    mutabakat = []
    aktif_hisseler = set()
    tutan = farkli = negatif = bekleyen = 0
    mal_tutan = mal_farkli = mal_bekleyen = 0

    for (kurum, hisse), g in df_k.groupby(["araci_kurum", "hisse"]):
        is_fon = g["islem_tipi"].str.contains("FON").any()
        ruchan = is_ruchan(hisse, all_ticker_set)
        ham_net = round(float(g["HAM_NET"].sum()), 4)
        adj_net = round(float(g["ADJ_NET"].sum()), 4)
        resmi = resmi_map.get((kurum, hisse), None)
        resmi_mal = resmi_maliyet_map.get((kurum, hisse), None)

        if not is_fon and not ruchan and adj_net > 0.01:
            aktif_hisseler.add(hisse)

        if abs(adj_net) < 0.005 and resmi is None:
            continue

        fark = None
        if adj_net < -0.01:
            durum = "NEGATIF"
            negatif += 1
            if resmi is not None:
                fark = round(adj_net - resmi, 4)
        elif resmi is not None:
            fark = round(adj_net - resmi, 4)
            if abs(fark) <= 0.02:
                durum = "TUTUYOR"
                tutan += 1
            else:
                durum = "FARK_VAR"
                farkli += 1
        else:
            durum = "BEKLIYOR"
            bekleyen += 1

        # Ortalama maliyet mutabakatı (yalnızca eldeki hisse pozisyonları)
        ort_maliyet = None
        mal_fark = None
        mal_yuzde = None
        mal_durum = None
        temettu_dusen = 0.0
        temettu_gelir = 0.0
        if (not is_fon) and (not ruchan) and adj_net > 0.01:
            lot_son, mal_toplam, temettu_dusen, temettu_gelir = hesapla_pozisyon_maliyeti(g.to_dict("records"))
            if lot_son > 0.005:
                ort_maliyet = mal_toplam / lot_son
                if resmi_mal is not None and resmi_mal > 0:
                    mal_fark = ort_maliyet - resmi_mal
                    mal_yuzde = mal_fark / resmi_mal * 100.0
                    if abs(mal_yuzde) <= MALIYET_TOLERANS_YUZDE:
                        mal_durum = "TUTUYOR"
                        mal_tutan += 1
                    else:
                        mal_durum = "FARK_VAR"
                        mal_farkli += 1
                else:
                    mal_durum = "BEKLIYOR"
                    mal_bekleyen += 1

        mutabakat.append({
            "araci_kurum": kurum,
            "hisse": hisse,
            "tur": "FON" if is_fon else ("RÜÇHAN" if ruchan else "HİSSE"),
            "ham_net_lot": clean_num(ham_net, 3),
            "duzeltilmis_net_lot": clean_num(adj_net, 3),
            "resmi_bakiye": clean_num(resmi, 3) if resmi is not None else None,
            "fark": clean_num(fark, 3) if fark is not None else None,
            "durum": durum,
            "bolunme_sayisi": len(splits_by_ticker.get(hisse, [])),
            "ort_maliyet": clean_num(ort_maliyet, 6) if ort_maliyet is not None else None,
            "resmi_ort_maliyet": clean_num(resmi_mal, 6) if resmi_mal is not None else None,
            "maliyet_fark": clean_num(mal_fark, 6) if mal_fark is not None else None,
            "maliyet_fark_yuzde": round(mal_yuzde, 4) if mal_yuzde is not None else None,
            "maliyet_durum": mal_durum,
            "temettu_dusen": round(temettu_dusen, 2),
            "temettu_gelir": round(temettu_gelir, 2),
        })

    durum_sira = {"NEGATIF": 0, "FARK_VAR": 1, "BEKLIYOR": 2, "TUTUYOR": 3}
    mutabakat.sort(key=lambda x: (durum_sira.get(x["durum"], 9), x["araci_kurum"], x["hisse"]))

    guncel_fiyatlar = fetch_latest_stock_prices(list(aktif_hisseler))

    dosya_ozet = (
        df.groupby("KAYNAK")
        .agg(adet=("TARIH_ISO", "count"), ilk_tarih=("TARIH_ISO", "min"), son_tarih=("TARIH_ISO", "max"))
        .reset_index()
        .to_dict(orient="records")
    )

    temettu_sayisi = sum(1 for k in kayitlar if k["islem_tipi"] == "TEMETTÜ")
    tr_now = datetime.now(timezone(timedelta(hours=3))).strftime("%d.%m.%Y %H:%M")
    cikti = {
        "son_guncelleme": tr_now,
        "toplam_islem": len(kayitlar) - temettu_sayisi,
        "temettu_sayisi": temettu_sayisi,
        "guncel_dolar": guncel_dolar,
        "guncel_gr_altin": guncel_gr_altin,
        "guncel_fiyatlar": guncel_fiyatlar,
        "dosyalar": dosya_ozet,
        "bolunmeler": bolunmeler,
        "bolunme_uyarilari": uyarilar,
        "resmi_bakiye_tarihi": RESMI_BAKIYE_TARIHI,
        "resmi_ort_maliyet_tarihi": RESMI_ORT_MALIYET_TARIHI,
        "mutabakat": mutabakat,
        "kontrol_ozet": {
            "toplam_pozisyon": len(mutabakat),
            "tutan": tutan,
            "farkli": farkli,
            "negatif": negatif,
            "bekleyen": bekleyen,
            # Kaynaklar arası bölünme çelişkisi sayısı
            "tutar_hatasi": len(uyarilar),
            "maliyet_tutan": mal_tutan,
            "maliyet_farkli": mal_farkli,
            "maliyet_bekleyen": mal_bekleyen,
        },
        "islemler": kayitlar,
    }

    with open("veriler.json", "w", encoding="utf-8") as f:
        json.dump(cikti, f, ensure_ascii=False, separators=(",", ":"))

    for d in dropped_log:
        print("MÜKERRER ELENDİ:", d)
    for u in uyarilar:
        print("BÖLÜNME UYARISI:", u)
    print(
        f"Başarılı: {len(kayitlar) - temettu_sayisi} işlem + {temettu_sayisi} temettü "
        f"({oto_temettu_sayisi} İş Yatırım oto, {len(dropped_log)} mükerrer elendi), {len(bolunmeler)} bölünme "
        f"(İş Yatırım: {len(isy_ok)} hisse), {len(guncel_fiyatlar)} güncel fiyat | "
        f"Lot mutabakatı: {tutan} tutan, {farkli} fark, {negatif} negatif, {bekleyen} bekleyen | "
        f"Maliyet mutabakatı: {mal_tutan} tutan, {mal_farkli} fark, {mal_bekleyen} bekleyen."
    )


if __name__ == "__main__":
    main()
