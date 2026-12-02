"""Jalankan satu evaluasi fertigasi untuk satu plot dan cetak hasilnya.

    python scripts/run_fertigation.py --plot <uuid> [--at "2026-11-14 10:00"] [--dry-run]

Memakai DATABASE_URL yang sama dengan aplikasi (role smile_ingest). Role itu
harus sudah diberi hak oleh migrasi v16a; kalau belum, skrip berhenti dengan
pesan yang menyebutkan migrasi tersebut.

--dry-run hanya membaca dan mencetak; tidak menulis apa pun.
--at menerima WIB tanpa zona, atau ISO dengan zona. Bawaan: sekarang.

Keluaran mengikuti Bab 6.1 konsep: status G1, G2, G3, faktor r, dan volume.
Pada mode awal (k kosong) yang ditampilkan hanya V_dasar dan outcome
recommend_uncalibrated; G3 ditandai belum aktif.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

import asyncpg

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import fertigation as ft  # noqa: E402


def _waktu(teks: str | None) -> datetime:
    if not teks:
        return datetime.now(timezone.utc)
    dt = datetime.fromisoformat(teks)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=ft.WIB)
    return dt


def _f(nilai, satuan="", lebar=6):
    if nilai is None:
        return "—".rjust(lebar)
    if isinstance(nilai, bool):
        return ("ya" if nilai else "tidak").ljust(lebar)
    if isinstance(nilai, float):
        return f"{nilai:.{lebar}f}"
    return str(nilai)


async def main() -> int:
    ap = argparse.ArgumentParser(description="Satu evaluasi fertigasi SMILE")
    ap.add_argument("--plot", required=True, help="uuid plot")
    ap.add_argument("--at", default=None, help="waktu evaluasi (WIB tanpa zona, atau ISO)")
    ap.add_argument("--dry-run", action="store_true", help="jangan tulis keputusan")
    args = ap.parse_args()

    at = _waktu(args.at)
    dsn = os.environ.get("DATABASE_URL", "").strip()
    if not dsn:
        print("DATABASE_URL kosong", file=sys.stderr)
        return 2

    conn = await asyncpg.connect(dsn)
    try:
        await ft.require_rights(conn)
        d = await ft.evaluate(conn, args.plot, at)

        print(f"plot        : {d.plot_id}")
        print(f"waktu       : {at.astimezone(ft.WIB):%Y-%m-%d %H:%M} WIB")
        print(f"config      : {d.config_id}")
        print(f"jendela     : {d.state.window_start} .. {d.state.window_end}")
        print()
        print(f"EC25        : {_f(d.state.ec25_uscm)} uS/cm")
        print(f"theta       : {_f(d.state.theta_pct)} %vol   (valid: {_f(d.state.theta_valid)})")
        print(f"suhu        : {_f(d.state.soil_temperature_c)} C")
        print(f"ECadj       : {_f(d.state.ec_adj_uscm)} uS/cm")
        print(f"bacaan      : {d.state.n_readings}")
        print()
        print(f"hujan 24 j  : {_f(d.rain_24h_mm)} mm")
        print(f"prakiraan   : {_f(d.rain_forecast_12h_mm)} mm / 12 j")
        print(f"sejak dosis : {_f(d.days_since_last_dose)} hari")
        print(f"dosis akhir : {_f(d.last_dose_ml)} mL")
        print(f"respons/mL  : {_f(d.last_response_per_ml)} uS/cm")
        print(f"tren 24 j   : {_f(d.ec_trend_24h)} uS/cm")
        print()
        print(f"G1          : {'LOLOS' if d.g1_pass else 'TAHAN'}  {d.g1_reason}")
        print(f"G2          : {'LOLOS' if d.g2_pass else 'TAHAN'}  {d.g2_reason}")
        g3 = "BELUM AKTIF" if d.g3_pass is None else ("LOLOS" if d.g3_pass else "TAHAN")
        print(f"G3          : {g3}  {d.g3_reason}")
        print()
        print(f"outcome     : {d.outcome}")
        print(f"r rumus     : {_f(d.r_formula)}")
        print(f"faktor      : {_f(d.factor)}")
        print(f"V usulan    : {_f(d.v_recommended_ml)} mL")
        print(f"sumber      : {d.decision_source}")

        if args.dry_run:
            print("\n(dry-run: keputusan tidak ditulis)")
            return 0

        new_id = await ft.write_decision(conn, d)
        d.extra["decision_id"] = new_id
        rec_id = await ft.write_recommendation(conn, d, at)
        print(f"\nkeputusan tersimpan: {new_id}")
        if rec_id:
            print(f"rekomendasi tersimpan: {rec_id}  (menunggu persetujuan petani)")
        elif d.v_recommended_ml:
            print("rekomendasi tidak dibuat: lihat peringatan di atas "
                  "(batch tangki, debit pompa, atau batas durasi)")
        else:
            print("rekomendasi tidak dibuat: tidak ada volume untuk diajukan")
        return 0
    finally:
        await conn.close()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
