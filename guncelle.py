import json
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


def main():
    df = pd.read_csv("islemler.csv", encoding="utf-8-sig")
    df["TARIH_DT"] = pd.to_datetime(df["TARIH"], format="%Y-%m-%d").dt.normalize()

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
        toplam_tl = round(float(row["TOPLAM_DEGER"]), 2)
        lot_val = float(row["LOT_SAYISI"])
        lot_clean = int(lot_val) if lot_val.is_integer() else round(lot_val, 4)

        kayitlar.append({
            "tarih": row["TARIH"],
            "araci_kurum": str(row["ARACI_KURUM"]),
            "hisse": str(row["HISSE"]),
            "islem_tipi": str(row["ISLEM_TIPI"]),
            "lot": lot_clean,
            "fiyat": round(float(row["FIYAT"]), 4),
            "toplam_deger": toplam_tl,
            "dolar_tl": dolar_tl,
            "gr_altin_tl": gr_altin_tl,
            "dolar_karsiligi": round(toplam_tl / dolar_tl, 2) if dolar_tl > 0 else 0,
            "gr_altin_karsiligi": round(toplam_tl / gr_altin_tl, 4) if gr_altin_tl > 0 else 0,
        })

    tr_now = datetime.now(timezone(timedelta(hours=3))).strftime("%d.%m.%Y %H:%M")
    cikti = {
        "son_guncelleme": tr_now,
        "toplam_islem": len(kayitlar),
        "islemler": kayitlar,
    }

    with open("veriler.json", "w", encoding="utf-8") as f:
        json.dump(cikti, f, ensure_ascii=False, separators=(",", ":"))

    print(f"Başarılı: {len(kayitlar)} işlem veriler.json dosyasına yazıldı.")


if __name__ == "__main__":
    main()
