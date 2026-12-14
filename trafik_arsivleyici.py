#!/usr/bin/env python3
"""
İstanbul ve Ankara Google Maps Trafik Arşivleyici & Kümülatif Analiz Aracı
-------------------------------------------------------------------------
Her gün 06:30 - 17:00 arası 15 dakikalık aralıklarla Google Maps trafik
katmanının ekran görüntüsünü alır, gün gün takvim klasörlerinde saklar,
Hafta İçi / Hafta Sonu ayrı olacak şekilde kümülatif SQLite veritabanı ve
trafik_takvim_harita.html ile uyumlu trafik_ozet.json dosyası üretir.

Kurulum:
    pip install playwright pillow numpy
    playwright install chromium

Kullanım:
    python trafik_arsivleyici.py --once     # Anlık tek çekim testi (İstanbul & Ankara)
    python trafik_arsivleyici.py --daemon   # 06:30 - 17:00 arası 15 dk aralıklarla sürekli çalışır
    python trafik_arsivleyici.py --analiz   # Mevcut arşivden kümülatif DB ve JSON üretir
"""

import argparse
import datetime as dt
import json
import os
import sqlite3
import time
from pathlib import Path

import numpy as np
from PIL import Image
from playwright.sync_api import sync_playwright

# --- AYARLAR ---
BASE_DIR = Path(__file__).resolve().parent
ARSIV_DIR = BASE_DIR / "arsiv"
KUMULATIF_DIR = BASE_DIR / "kumulatif_harita"
DB_PATH = BASE_DIR / "trafik_kumulatif.db"
JSON_OUT_PATH = BASE_DIR / "trafik_ozet.json"

START_TIME = (6, 30)   # 06:30
END_TIME = (17, 0)     # 17:00
INTERVAL_MIN = 15      # 15 dakika

VIEWPORT = {"width": 1440, "height": 900}

# Google Maps trafik katmanı URL'leri (!5m1!1e1 trafik katmanını açar)
SEHIRLER = {
    "istanbul": {
        "ad": "İstanbul",
        "lat": 41.0138,
        "lng": 28.9497,
        "zoom": 12,
        "url": "https://www.google.com/maps/@41.0138,28.9497,12z/data=!5m1!1e1?hl=tr",
    },
    "ankara": {
        "ad": "Ankara",
        "lat": 39.9334,
        "lng": 32.8597,
        "zoom": 12,
        "url": "https://www.google.com/maps/@39.9334,32.8597,12z/data=!5m1!1e1?hl=tr",
    },
}


def get_day_type(date_obj: dt.date) -> str:
    """Pazartesi-Cuma: hafta_ici, Cumartesi-Pazar: hafta_sonu"""
    return "hafta_sonu" if date_obj.weekday() >= 5 else "hafta_ici"


def generate_time_slots() -> list[str]:
    """06:30 ile 17:00 arasındaki 15 dakikalık tüm slotları üretir."""
    slots = []
    cur = dt.datetime(2026, 1, 1, START_TIME[0], START_TIME[1])
    end = dt.datetime(2026, 1, 1, END_TIME[0], END_TIME[1])
    while cur <= end:
        slots.append(cur.strftime("%H:%M"))
        cur += dt.timedelta(minutes=INTERVAL_MIN)
    return slots


def init_db():
    """Kümülatif trafik veritabanını oluşturur."""
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS kayitlar (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            tarih TEXT NOT NULL,
            saat_slot TEXT NOT NULL,
            gun_tipi TEXT NOT NULL,
            sehir TEXT NOT NULL,
            dosya_yolu TEXT NOT NULL,
            yesil_oran REAL NOT NULL,
            turuncu_oran REAL NOT NULL,
            kirmizi_oran REAL NOT NULL,
            bordo_oran REAL NOT NULL,
            yogunluk_skoru REAL NOT NULL,
            olusturma_zamani TEXT NOT NULL,
            UNIQUE(tarih, saat_slot, sehir)
        )
        """
    )
    conn.commit()
    conn.close()


def analyze_traffic_colors(image_path: Path) -> dict:
    """
    Google Maps ekran görüntüsündeki trafik çizgisi renklerini piksel bazında analiz eder.
    Dönüş:
      yesil_oran, turuncu_oran, kirmizi_oran, bordo_oran (trafik pikselleri içindeki %)
      yogunluk_skoru (0-100 arası ağırlıklı skor)
    """
    img = Image.open(image_path).convert("RGB")
    arr = np.asarray(img, dtype=np.int16)

    # Kenarlardaki UI çubuklarını hariç tut (üst 90px, sol 80px, alt 60px)
    h, w, _ = arr.shape
    roi = arr[90 : h - 60, 80 : w - 60]
    r, g, b = roi[:, :, 0], roi[:, :, 1], roi[:, :, 2]

    # Google Maps trafik renk maskeleri (yaklaşık RGB aralıkları)
    # Yeşil (akıcı): G belirgin şekilde R ve B'den yüksek
    mask_yesil = (g > 140) & (g - r > 35) & (g - b > 35) & (r < 170)
    # Turuncu/Sarı (orta): R yüksek, G orta-yüksek, B düşük
    mask_turuncu = (r > 200) & (g > 110) & (g < 220) & (b < 110) & (r - b > 100)
    # Kırmızı (yoğun): R yüksek, G ve B düşük
    mask_kirmizi = (r > 190) & (g < 105) & (b < 105) & (r - g > 90)
    # Bordo (durma noktası): koyu kırmızı
    mask_bordo = (r >= 95) & (r <= 190) & (g < 65) & (b < 65) & (r - g > 50)

    c_yesil = int(np.sum(mask_yesil))
    c_turuncu = int(np.sum(mask_turuncu))
    c_kirmizi = int(np.sum(mask_kirmizi))
    c_bordo = int(np.sum(mask_bordo))

    toplam_trafik = c_yesil + c_turuncu + c_kirmizi + c_bordo
    if toplam_trafik == 0:
        return {
            "yesil_oran": 0.0,
            "turuncu_oran": 0.0,
            "kirmizi_oran": 0.0,
            "bordo_oran": 0.0,
            "yogunluk_skoru": 0.0,
        }

    p_yesil = round(c_yesil / toplam_trafik * 100, 2)
    p_turuncu = round(c_turuncu / toplam_trafik * 100, 2)
    p_kirmizi = round(c_kirmizi / toplam_trafik * 100, 2)
    p_bordo = round(c_bordo / toplam_trafik * 100, 2)

    # Ağırlıklı yoğunluk skoru (0 = tamamen açık, 100 = tamamen durma noktası)
    skor = (
        c_yesil * 10
        + c_turuncu * 45
        + c_kirmizi * 80
        + c_bordo * 100
    ) / toplam_trafik

    return {
        "yesil_oran": p_yesil,
        "turuncu_oran": p_turuncu,
        "kirmizi_oran": p_kirmizi,
        "bordo_oran": p_bordo,
        "yogunluk_skoru": round(float(skor), 2),
    }


def capture_slot(slot_str: str, tarih_str: str, gun_tipi: str):
    """Belirli bir zaman dilimi için İstanbul ve Ankara ekran görüntülerini alır."""
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        context = browser.new_context(viewport=VIEWPORT, locale="tr-TR")
        page = context.new_page()

        for sehir_key, info in SEHIRLER.items():
            out_dir = ARSIV_DIR / tarih_str / sehir_key
            out_dir.mkdir(parents=True, exist_ok=True)
            safe_slot = slot_str.replace(":", "-")
            img_path = out_dir / f"{safe_slot}.png"

            print(f"[{tarih_str} {slot_str}] {info['ad']} yakalanıyor...")
            page.goto(info["url"], wait_until="networkidle", timeout=60000)

            # Çerez/izin penceresi çıkarsa kapatmayı dene
            for btn_text in ["Tümünü reddet", "Reject all", "Kabul et", "Accept all"]:
                try:
                    btn = page.get_by_role("button", name=btn_text)
                    if btn.count() > 0:
                        btn.first.click(timeout=2000)
                        break
                except Exception:
                    pass

            # Trafik katmanının ve harita karolarının yüklenmesi için kısa bekleme
            page.wait_for_timeout(4500)
            page.screenshot(path=str(img_path))

            metrikler = analyze_traffic_colors(img_path)
            save_record(tarih_str, slot_str, gun_tipi, sehir_key, img_path, metrikler)
            print(
                f"  -> Kaydedildi: {img_path.relative_to(BASE_DIR)} | "
                f"Yoğunluk Skoru: {metrikler['yogunluk_skoru']}"
            )

        browser.close()


def save_record(
    tarih: str,
    saat_slot: str,
    gun_tipi: str,
    sehir: str,
    dosya_yolu: Path,
    metrikler: dict,
):
    conn = sqlite3.connect(DB_PATH)
    cur = conn.cursor()
    cur.execute(
        """
        INSERT OR REPLACE INTO kayitlar (
            tarih, saat_slot, gun_tipi, sehir, dosya_yolu,
            yesil_oran, turuncu_oran, kirmizi_oran, bordo_oran,
            yogunluk_skoru, olusturma_zamani
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            tarih,
            saat_slot,
            gun_tipi,
            sehir,
            str(dosya_yolu.relative_to(BASE_DIR)),
            metrikler["yesil_oran"],
            metrikler["turuncu_oran"],
            metrikler["kirmizi_oran"],
            metrikler["bordo_oran"],
            metrikler["yogunluk_skoru"],
            dt.datetime.now().isoformat(timespec="seconds"),
        ),
    )
    conn.commit()
    conn.close()


def build_cumulative_heatmaps_and_json():
    """
    Veritabanındaki tüm kayıtlardan:
    1) Hafta İçi ve Hafta Sonu kümülatif özet verilerini hesaplar
    2) Her şehir + gün tipi + saat slotu için ortalama piksel ısı haritası PNG'leri üretir
    3) trafik_takvim_harita.html'in doğrudan okuyabileceği trafik_ozet.json dosyasını yazar
    """
    init_db()
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    cur = conn.cursor()

    # Günlük takvim kayıtları
    rows = cur.execute(
        "SELECT * FROM kayitlar ORDER BY tarih ASC, saat_slot ASC"
    ).fetchall()

    takvim = {}
    for r in rows:
        t = r["tarih"]
        if t not in takvim:
            takvim[t] = {
                "tarih": t,
                "gun_tipi": r["gun_tipi"],
                "kayitlar": {"istanbul": {}, "ankara": {}},
            }
        takvim[t]["kayitlar"][r["sehir"]][r["saat_slot"]] = {
            "dosya": r["dosya_yolu"],
            "skor": r["yogunluk_skoru"],
            "yesil": r["yesil_oran"],
            "turuncu": r["turuncu_oran"],
            "kirmizi": r["kirmizi_oran"],
            "bordo": r["bordo_oran"],
        }

    # Kümülatif ortalama hesaplama
    kumulatif = {
        "istanbul": {"hafta_ici": {}, "hafta_sonu": {}},
        "ankara": {"hafta_ici": {}, "hafta_sonu": {}},
    }

    agg_rows = cur.execute(
        """
        SELECT sehir, gun_tipi, saat_slot,
               COUNT(*) as ornek_sayisi,
               AVG(yogunluk_skoru) as ort_skor,
               AVG(yesil_oran) as ort_yesil,
               AVG(turuncu_oran) as ort_turuncu,
               AVG(kirmizi_oran) as ort_kirmizi,
               AVG(bordo_oran) as ort_bordo
        FROM kayitlar
        GROUP BY sehir, gun_tipi, saat_slot
        ORDER BY saat_slot ASC
        """
    ).fetchall()

    for r in agg_rows:
        kumulatif[r["sehir"]][r["gun_tipi"]][r["saat_slot"]] = {
            "ornek_sayisi": r["ornek_sayisi"],
            "skor": round(r["ort_skor"], 2),
            "yesil": round(r["ort_yesil"], 2),
            "turuncu": round(r["ort_turuncu"], 2),
            "kirmizi": round(r["ort_kirmizi"], 2),
            "bordo": round(r["ort_bordo"], 2),
        }

    # Kümülatif görsel harita birleştirme (aynı şehir + gün tipi + saat slotundaki PNG ortalaması)
    KUMULATIF_DIR.mkdir(parents=True, exist_ok=True)
    grouped_files = {}
    for r in rows:
        key = (r["sehir"], r["gun_tipi"], r["saat_slot"])
        grouped_files.setdefault(key, []).append(BASE_DIR / r["dosya_yolu"])

    for (sehir, gun_tipi, slot), paths in grouped_files.items():
        valid_imgs = [np.asarray(Image.open(p).convert("RGB"), dtype=np.float32) for p in paths if p.exists()]
        if not valid_imgs:
            continue
        mean_arr = np.mean(valid_imgs, axis=0).astype(np.uint8)
        out_img = KUMULATIF_DIR / f"{sehir}_{gun_tipi}_{slot.replace(':', '-')}.png"
        Image.fromarray(mean_arr).save(out_img)

    conn.close()

    ozet = {
        "olusturma_zamani": dt.datetime.now().isoformat(timespec="seconds"),
        "mod": "gercek_arsiv",
        "saat_slotlari": generate_time_slots(),
        "kumulatif": kumulatif,
        "takvim": list(takvim.values()),
    }
    JSON_OUT_PATH.write_text(json.dumps(ozet, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Kümülatif özet güncellendi: {JSON_OUT_PATH}")


def run_daemon():
    """06:30 - 17:00 arası her 15 dakikada bir ekran görüntüsü alır."""
    init_db()
    slots = set(generate_time_slots())
    print("Trafik Arşivleyici başlatıldı (06:30 - 17:00, 15 dk aralıklarla)...")
    last_run_key = None

    while True:
        now = dt.datetime.now()
        slot_str = now.strftime("%H:%M")
        tarih_str = now.strftime("%Y-%m-%d")
        run_key = f"{tarih_str}_{slot_str}"

        if slot_str in slots and run_key != last_run_key:
            gun_tipi = get_day_type(now.date())
            try:
                capture_slot(slot_str, tarih_str, gun_tipi)
                build_cumulative_heatmaps_and_json()
                last_run_key = run_key
            except Exception as exc:
                print(f"Hata ({run_key}): {exc}")

        time.sleep(20)


def main():
    parser = argparse.ArgumentParser(
        description="İstanbul ve Ankara Google Maps Trafik Arşivleyici"
    )
    parser.add_argument("--once", action="store_true", help="Şu anki saat için tek çekim yap")
    parser.add_argument("--daemon", action="store_true", help="06:30-17:00 arası 15 dk döngüde çalış")
    parser.add_argument("--analiz", action="store_true", help="Mevcut arşivden kümülatif JSON üret")
    args = parser.parse_args()

    init_db()

    if args.daemon:
        run_daemon()
    elif args.analiz:
        build_cumulative_heatmaps_and_json()
    else:
        now = dt.datetime.now()
        # En yakın 15 dk slotuna yuvarla
        minute = (now.minute // 15) * 15
        slot_str = f"{now.hour:02d}:{minute:02d}"
        tarih_str = now.strftime("%Y-%m-%d")
        gun_tipi = get_day_type(now.date())
        capture_slot(slot_str, tarih_str, gun_tipi)
        build_cumulative_heatmaps_and_json()


if __name__ == "__main__":
    main()