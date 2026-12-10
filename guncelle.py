import glob
import json
import os
from datetime import datetime, timedelta, timezone
import pandas as pd
import yfinance as yf

ONS_TO_GRAM = 31.1034768
RESERVED_FILES = {"bolunmeler.csv", "mutabakat.csv"}

# Halka arz veya birleşme sonrası değişen hisse kodları
KOD_ESLEME = {
    "ENRYA": "ENERY",
}

# Ekstrelerden resmi olarak teyit edilmiş bölünmeler (Yahoo Finance'te tarih/oran sapmasını önler)
RESMI_BOLUNMELER_VARSAYILAN = [
    {"hisse": "INDES", "tarih": "2023-11-30", "oran": 3.3482105263, "kaynak": "Resmi Ekstre"},
    {"hisse": "AKSA", "tarih": "2024-07-24", "oran": 12.0, "kaynak": "Resmi Ekstre"},
    {"hisse": "FROTO", "tarih": "2025-05-07", "oran": 10.0, "kaynak": "Resmi Ekstre"},
]

# 02.12.2026 tarihli İş Bankası resmi Kıymet Bakiye teyitleri (mutabakat.csv ile ezilebilir)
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


def is_ruchan(hisse: str, all_tickers: set) -> bool:
    """5 harfli normal hisseleri (ISDMR, KLSER, DOFER vb.) korur; yalnızca gerçek rüçhan kuponlarını (HEKTSR vb.) ayırır."""
    h = str(hisse).strip().upper()
    if len(h) == 6 and h.endswith("R"):
        return True
    if len(h) >= 5 and h.endswith("R") and h[:-1] in all_tickers:
        return True
    return False


def get_close_series(ticker: str, start_str: str, end_str: str) -> pd.Series:
    df = yf.download(
        ticker,
        start=start_str,
        end=end_str,
        auto_adjust=True,
        progress=False,
    )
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
    """Aktif BIST hisselerinin en güncel kapanış fiyatlarını toplu olarak çeker."""
    prices = {}
    unique_tickers = sorted(set(t for t in tickers if t))
    if not unique_tickers:
        return prices

    yf_symbols = [f"{t}.IS" for t in unique_tickers]
    try:
        df = yf.download(
            yf_symbols,
            period="10d",
            auto_adjust=False,
            progress=False,
            group_by="ticker",
        )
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

    # Toplu indirmede boş kalanları tekil dene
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
                str(c)
                .strip()
                .upper()
                .replace("İ", "I")
                .replace("Ş", "S")
                .replace("Ğ", "G")
                .replace("Ü", "U")
                .replace("Ö", "O")
                .replace("Ç", "C")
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
            columns=[
                "TARIH",
                "ARACI_KURUM",
                "HISSE",
                "ISLEM_TIPI",
                "LOT_SAYISI",
                "FIYAT",
                "TOPLAM_DEGER",
                "KAYNAK",
                "SATIR_NO",
            ]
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
                out.append({
                    "hisse": hisse,
                    "tarih": dt,
                    "oran": float(oran),
                    "kaynak": "Manuel",
                })
        except Exception:
            continue
    return out


def load_manual_mutabakat() -> dict:
    res = dict(RESMI_BAKIYE_VARSAYILAN)
    path = os.path.join("veriler", "mutabakat.csv")
    if not os.path.exists(path):
        return res
    try:
        df = pd.read_csv(path, encoding="utf-8-sig")
    except Exception:
        return res
    if df.empty:
        return res

    for _, r in df.iterrows():
        try:
            kurum = str(r["ARACI_KURUM"]).strip()
            hisse = str(r["HISSE"]).strip().upper()
            hisse = KOD_ESLEME.get(hisse, hisse)
            val = r["RESMI_BAKIYE"]
            if pd.isna(val) or str(val).strip() == "":
                res.pop((kurum, hisse), None)
            else:
                res[(kurum, hisse)] = float(parse_flexible_num(val))
        except Exception:
            continue
    return res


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
                        "hisse": hisse,
                        "tarih": dt.strftime("%Y-%m-%d"),
                        "oran": round(ratio_f, 8),
                        "kaynak": "Yahoo Finance",
                    })
        except Exception as exc:
            print(f"Bölünme sorgusu atlandı ({hisse}): {exc}")
    return yahoo_list


def merge_splits(manual_splits: list, default_splits: list, yahoo_splits: list, active_tickers: set) -> list:
    """Öncelik sırası: Manuel > Resmi Ekstre > Yahoo Finance. Aynı hisse ±14 gün içindeyse tekilleştirilir."""
    merged = []

    def already_exists(hisse: str, dt_str: str) -> bool:
        dt = pd.Timestamp(dt_str)
        for item in merged:
            if item["hisse"] == hisse and abs((pd.Timestamp(item["tarih"]) - dt).days) <= 14:
                return True
        return False

    for group in (manual_splits, default_splits, yahoo_splits):
        for sp in group:
            if sp["hisse"] not in active_tickers and sp["kaynak"] != "Manuel":
                continue
            if not already_exists(sp["hisse"], sp["tarih"]):
                merged.append(sp)

    final_list = []
    for sp in merged:
        if abs(sp["oran"] - 1.0) <= 1e-4:
            continue
        final_list.append({
            "hisse": sp["hisse"],
            "tarih": sp["tarih"],
            "oran": round(float(sp["oran"]), 6),
            "yuzde": round((float(sp["oran"]) - 1.0) * 100.0, 2),
            "kaynak": sp["kaynak"],
        })

    final_list.sort(key=lambda x: (x["tarih"], x["hisse"]), reverse=True)
    return final_list


def get_post_split_ref_price(hisse: str, split_dt: pd.Timestamp, cache: dict):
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
            "toplam_islem": 0,
            "guncel_dolar": 0,
            "guncel_gr_altin": 0,
            "guncel_fiyatlar": {},
            "dosyalar": [],
            "bolunmeler": [],
            "mutabakat": [],
            "kontrol_ozet": {
                "toplam_pozisyon": 0,
                "tutan": 0,
                "farkli": 0,
                "negatif": 0,
                "bekleyen": 0,
                "tutar_hatasi": 0,
            },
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

    if "TOPLAM_DEGER" in df.columns:
        df["TOPLAM_NUM"] = df["TOPLAM_DEGER"].apply(parse_flexible_num)
        zero_mask = df["TOPLAM_NUM"] == 0
        df.loc[zero_mask, "TOPLAM_NUM"] = df.loc[zero_mask, "LOT_NUM"] * df.loc[zero_mask, "FIYAT_NUM"]
    else:
        df["TOPLAM_NUM"] = df["LOT_NUM"] * df["FIYAT_NUM"]

    df = df.sort_values(
        by=["TARIH_DT", "ARACI_KURUM", "HISSE", "SATIR_NO"],
        ascending=[False, True, True, True],
    ).reset_index(drop=True)

    all_ticker_set = set(df["HISSE"].unique().tolist())

    # 1) Günlük USD/TRY ve Gram Altın (TL) serileri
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

    # 2) Bölünmeleri çek ve birleştir (yalnızca hisse senetleri, fonlar ve gerçek rüçhanlar hariç)
    stock_mask = (~df["ISLEM_TIPI"].str.contains("FON", na=False)) & (
        ~df["HISSE"].apply(lambda h: is_ruchan(h, all_ticker_set))
    )
    stock_tickers = sorted(df.loc[stock_mask, "HISSE"].unique().tolist())

    manual_splits = load_manual_splits()
    yahoo_splits = fetch_yahoo_splits(stock_tickers, df["TARIH_DT"].min())
    bolunmeler = merge_splits(manual_splits, RESMI_BOLUNMELER_VARSAYILAN, yahoo_splits, set(stock_tickers))

    splits_by_ticker = {}
    for sp in bolunmeler:
        splits_by_ticker.setdefault(sp["hisse"], []).append((pd.Timestamp(sp["tarih"]), float(sp["oran"])))

    ref_price_cache = {}
    kayitlar = []
    tutar_hatasi = 0

    for _, row in df.iterrows():
        dt = row["TARIH_DT"]
        hisse = row["HISSE"]
        tip = row["ISLEM_TIPI"]
        lot_ham = float(row["LOT_NUM"])
        fiyat_ham = float(row["FIYAT_NUM"])
        toplam_tl = round(float(row["TOPLAM_NUM"]), 2)

        mult = 1.0
        if ("FON" not in tip) and (not is_ruchan(hisse, all_ticker_set)) and (hisse in splits_by_ticker):
            for s_dt, s_ratio in splits_by_ticker[hisse]:
                day_diff = (s_dt - dt).days
                if day_diff > 3:
                    mult *= s_ratio
                elif -3 <= day_diff <= 3:
                    ref_p = get_post_split_ref_price(hisse, s_dt, ref_price_cache)
                    if ref_p and ref_p > 0 and fiyat_ham > 0:
                        err_without = abs(fiyat_ham - ref_p) / ref_p
                        err_with = abs((fiyat_ham / s_ratio) - ref_p) / ref_p
                        if err_with < err_without:
                            mult *= s_ratio
                    elif day_diff > 0:
                        mult *= s_ratio

        lot_adj = lot_ham * mult
        fiyat_adj = (fiyat_ham / mult) if mult > 0 else fiyat_ham

        ham_carpim = lot_ham * fiyat_ham
        adj_carpim = lot_adj * fiyat_adj
        if ham_carpim > 0 and abs(adj_carpim - ham_carpim) / ham_carpim > 0.005:
            tutar_hatasi += 1

        dolar_tl = round(float(usd_series.loc[dt]), 4)
        gr_altin_tl = round(float(gram_altin_series.loc[dt]), 2)

        kayitlar.append({
            "tarih": row["TARIH_ISO"],
            "araci_kurum": row["ARACI_KURUM"],
            "hisse": hisse,
            "islem_tipi": tip,
            "lot": clean_num(lot_adj, 4),
            "fiyat": round(fiyat_adj, 4),
            "lot_ham": clean_num(lot_ham, 4),
            "fiyat_ham": round(fiyat_ham, 4),
            "bolunme_carpani": round(mult, 6),
            "toplam_deger": toplam_tl,
            "dolar_tl": dolar_tl,
            "gr_altin_tl": gr_altin_tl,
            "dolar_karsiligi": round(toplam_tl / dolar_tl, 2) if dolar_tl > 0 else 0,
            "gr_altin_karsiligi": round(toplam_tl / gr_altin_tl, 4) if gr_altin_tl > 0 else 0,
            "kaynak": str(row["KAYNAK"]),
            "satir_no": int(row["SATIR_NO"]),
        })

    # 3) Kurum + Hisse bazlı Mutabakat (Kontrol) Tablosu ve aktif hisse listesi
    resmi_map = load_manual_mutabakat()
    df_k = pd.DataFrame(kayitlar)
    df_k["SIGN"] = df_k["islem_tipi"].apply(lambda x: -1.0 if "SATIŞ" in x else 1.0)
    df_k["HAM_NET"] = df_k["lot_ham"] * df_k["SIGN"]
    df_k["ADJ_NET"] = df_k["lot"] * df_k["SIGN"]

    mutabakat = []
    aktif_hisseler = set()
    tutan = farkli = negatif = bekleyen = 0

    for (kurum, hisse), g in df_k.groupby(["araci_kurum", "hisse"]):
        is_fon = g["islem_tipi"].str.contains("FON").any()
        ruchan = is_ruchan(hisse, all_ticker_set)
        ham_net = round(float(g["HAM_NET"].sum()), 4)
        adj_net = round(float(g["ADJ_NET"].sum()), 4)
        resmi = resmi_map.get((kurum, hisse), None)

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
        })

    durum_sira = {"NEGATIF": 0, "FARK_VAR": 1, "BEKLIYOR": 2, "TUTUYOR": 3}
    mutabakat.sort(key=lambda x: (durum_sira.get(x["durum"], 9), x["araci_kurum"], x["hisse"]))

    # 4) Aktif hisselerin güncel kapanış fiyatlarını çek
    guncel_fiyatlar = fetch_latest_stock_prices(list(aktif_hisseler))

    dosya_ozet = (
        df.groupby("KAYNAK")
        .agg(
            adet=("TARIH_ISO", "count"),
            ilk_tarih=("TARIH_ISO", "min"),
            son_tarih=("TARIH_ISO", "max"),
        )
        .reset_index()
        .to_dict(orient="records")
    )

    tr_now = datetime.now(timezone(timedelta(hours=3))).strftime("%d.%m.%Y %H:%M")
    cikti = {
        "son_guncelleme": tr_now,
        "toplam_islem": len(kayitlar),
        "guncel_dolar": guncel_dolar,
        "guncel_gr_altin": guncel_gr_altin,
        "guncel_fiyatlar": guncel_fiyatlar,
        "dosyalar": dosya_ozet,
        "bolunmeler": bolunmeler,
        "mutabakat": mutabakat,
        "kontrol_ozet": {
            "toplam_pozisyon": len(mutabakat),
            "tutan": tutan,
            "farkli": farkli,
            "negatif": negatif,
            "bekleyen": bekleyen,
            "tutar_hatasi": tutar_hatasi,
        },
        "islemler": kayitlar,
    }

    with open("veriler.json", "w", encoding="utf-8") as f:
        json.dump(cikti, f, ensure_ascii=False, separators=(",", ":"))

    print(
        f"Başarılı: {len(kayitlar)} işlem, {len(bolunmeler)} bölünme, {len(guncel_fiyatlar)} güncel fiyat | "
        f"Mutabakat: {tutan} tutan, {farkli} fark, {negatif} negatif, {bekleyen} bekleyen."
    )


if __name__ == "__main__":
    main()
