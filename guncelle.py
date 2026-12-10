import glob
import json
import os
from datetime import datetime, timedelta, timezone
import pandas as pd
import yfinance as yf

ONS_TO_GRAM = 31.1034768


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


def load_all_csv_files() -> pd.DataFrame:
    file_paths = []
    if os.path.exists("islemler.csv"):
        file_paths.append("islemler.csv")

    if os.path.isdir("veriler"):
        extra = sorted(glob.glob(os.path.join("veriler", "*.csv")))
        file_paths.extend(extra)

    if not file_paths:
        raise RuntimeError("Okunacak CSV dosyası bulunamadı.")

    frames = []
    for path in file_paths:
        norm_path = path.replace("\\", "/")
        try:
            df = pd.read_csv(path, encoding="utf-8-sig")
        except UnicodeDecodeError:
            df = pd.read_csv(path, encoding="cp1254")

        if df.empty:
            continue

        # Sütun adlarını normalize et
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


def main():
    df = load_all_csv_files()

    if df.empty:
        cikti = {
            "son_guncelleme": datetime.now(timezone(timedelta(hours=3))).strftime("%d.%m.%Y %H:%M"),
            "toplam_islem": 0,
            "dosyalar": [],
            "islemler": [],
        }
        with open("veriler.json", "w", encoding="utf-8") as f:
            json.dump(cikti, f, ensure_ascii=False, separators=(",", ":"))
        print("Boş veriler.json oluşturuldu.")
        return

    df["TARIH_DT"] = df["TARIH"].apply(parse_flexible_date)
    df["TARIH_ISO"] = df["TARIH_DT"].dt.strftime("%Y-%m-%d")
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

    min_dt = df["TARIH_DT"].min() - timedelta(days=10)
    today_dt = pd.Timestamp.utcnow().tz_localize(None).normalize()
    max_dt = max(df["TARIH_DT"].max(), today_dt)

    start_str = min_dt.strftime("%Y-%m-%d")
    end_str = (max_dt + timedelta(days=2)).strftime("%Y-%m-%d")

    full_idx = pd.date_range(start=min_dt, end=max_dt, freq="D")

    usd_series = get_close_series("USDTRY=X", start_str, end_str).reindex(full_idx).ffill().bfill()
    ons_series = get_close_series("GC=F", start_str, end_str).reindex(full_idx).ffill().bfill()
    gram_altin_series = (ons_series * usd_series) / ONS_TO_GRAM

    kayitlar = []
    for _, row in df.iterrows():
        dt = row["TARIH_DT"]
        dolar_tl = round(float(usd_series.loc[dt]), 4)
        gr_altin_tl = round(float(gram_altin_series.loc[dt]), 2)
        toplam_tl = round(float(row["TOPLAM_NUM"]), 2)
        lot_val = float(row["LOT_NUM"])
        lot_clean = int(lot_val) if lot_val.is_integer() else round(lot_val, 4)

        kayitlar.append({
            "tarih": row["TARIH_ISO"],
            "araci_kurum": str(row["ARACI_KURUM"]).strip(),
            "hisse": str(row["HISSE"]).strip().upper(),
            "islem_tipi": str(row["ISLEM_TIPI"]).strip().upper(),
            "lot": lot_clean,
            "fiyat": round(float(row["FIYAT_NUM"]), 4),
            "toplam_deger": toplam_tl,
            "dolar_tl": dolar_tl,
            "gr_altin_tl": gr_altin_tl,
            "dolar_karsiligi": round(toplam_tl / dolar_tl, 2) if dolar_tl > 0 else 0,
            "gr_altin_karsiligi": round(toplam_tl / gr_altin_tl, 4) if gr_altin_tl > 0 else 0,
            "kaynak": str(row["KAYNAK"]),
            "satir_no": int(row["SATIR_NO"]),
        })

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
        "dosyalar": dosya_ozet,
        "islemler": kayitlar,
    }

    with open("veriler.json", "w", encoding="utf-8") as f:
        json.dump(cikti, f, ensure_ascii=False, separators=(",", ":"))

    print(f"Başarılı: {len(dosya_ozet)} dosyadan toplam {len(kayitlar)} işlem veriler.json'a yazıldı.")


if __name__ == "__main__":
    main()
