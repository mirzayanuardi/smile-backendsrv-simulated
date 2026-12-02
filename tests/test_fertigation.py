"""Tes rule engine fertigasi: gerbang G1/G2/G3, rumus r, rekomendasi, dan jeda.

Semua tes memakai role smile_ingest (INGEST_DSN), sama seperti aplikasi di
produksi, sehingga hak akses dan policy RLS ikut teruji. Skema uji dibangun
dari schema_stub.sql + migrasi asli, lalu ditambal schema_fertigation.sql
(kolom fertigation_config yang ada di Supabase tetapi belum ada di migrasi).
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import asyncpg
import pytest

from app import fertigation as ft

from .conftest import INGEST_DSN, NODE1, PLOT

WIB = timezone(timedelta(hours=7))
MODEL = "00000000-0000-0000-0000-0000000000c1"


@pytest.fixture
async def ingest():
    """Koneksi sebagai smile_ingest, role yang sama dengan aplikasi."""
    conn = await asyncpg.connect(INGEST_DSN)
    try:
        yield conn
    finally:
        await conn.close()


async def _batch(admin) -> uuid.UUID:
    return await admin.fetchval(
        "insert into public.nutrient_batches (node_id, name, solution_volume_l, prepared_at, is_active) "
        "values ($1, 'galon 6,10 g/L', 19, now(), true) returning id",
        NODE1,
    )


async def _config(admin, batch, **ubah) -> uuid.UUID:
    nilai = dict(
        theta_ref_pct=59.5, s_ec_per_theta=4.0,
        theta_valid_min_pct=58, theta_valid_max_pct=63,
        ec_window_min=60, ec_base_uscm=238.8, k_ec_per_ml=0.1159,
        v_dasar_ml=382, v_maks_ml=497.1, r_min=0.7, r_max=1.3,
        ec_max_factor=1.5, operation_mode="calibrated", parameters_approved=True,
        decision_hour=12, decision_source="rule", nutrient_batch_id=batch,
        rain_observed_max_mm=30, rain_forecast_max_mm=15,
        recommendation_valid_hours=24, sensor_min_readings=6, sensor_max_gap_min=15,
        weather_source="open_meteo", weather_model="best_match",
        observed_source="open_meteo_archive", forecast_max_age_hours=6,
        valid_from=datetime(2026, 11, 1, tzinfo=WIB),
    )
    nilai.update(ubah)
    kolom = ", ".join(nilai)
    tanda = ", ".join(f"${i}" for i in range(3, len(nilai) + 3))
    return await admin.fetchval(
        f"insert into public.fertigation_config (plot_id, node_id, {kolom}) "
        f"values ($1, $2, {tanda}) returning id",
        PLOT, NODE1, *nilai.values(),
    )


async def _bacaan(admin, theta=62.17, ec=172.7, suhu=24.0, n=60, akhir=None):
    """Sisipkan n bacaan 1 per menit ke tabel terkalibrasi.

    Nilai dimasukkan langsung sebagai nilai terkalibrasi (bukan lewat trigger
    kalibrasi), supaya tes menguji gerbang fertigasi, bukan proses kalibrasi.
    Tiap baris tetap butuh sensor_raw_readings berstatus verified karena
    fertigation_ec_adj_config melakukan join ke sana.
    """
    akhir = akhir or datetime.now(timezone.utc)
    for i in range(n):
        ts = akhir - timedelta(minutes=i)
        raw_id = await admin.fetchval(
            "insert into public.sensor_raw_readings (reading_timestamp, soil_moisture_pct, "
            "soil_temperature_c, soil_ec_uscm, node_id, plot_id, time_status, quality_flag) "
            "values ($1, $2, $3, $4, $5, $6, 'verified', null) returning id",
            ts, theta, suhu, ec, NODE1, PLOT,
        )
        await admin.execute(
            "insert into public.calibrated_sensor_raw_readings "
            "(reading_timestamp, soil_moisture_pct, soil_temperature_c, soil_ec_uscm, "
            " node_id, plot_id, raw_reading_id) values ($1, $2, $3, $4, $5, $6, $7)",
            ts, theta, suhu, ec, NODE1, PLOT, raw_id,
        )


async def _hujan(admin, jam=24, mm=0.0, prakiraan_mm=0.0):
    """Arsip 24 jam terakhir + satu snapshot prakiraan untuk 12 jam ke depan.

    fertigation_rain_config menuntut keduanya lengkap: observasi 24 jam tanpa
    celah, dan prakiraan 12 jam dari satu issued_at yang seragam.
    """
    for i in range(jam):
        await admin.execute(
            "insert into public.weather_observed_hourly (plot_id, source, time, precipitation_mm) "
            "values ($1, 'open_meteo_archive', "
            "date_trunc('hour', now()) - make_interval(hours => $2), $3) "
            "on conflict do nothing",
            PLOT, i, mm,
        )
    # Constraint wfs_lead_matches: valid_time harus issued_at + lead_hours persis.
    issued = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    for i in range(1, 13):
        await admin.execute(
            "insert into public.weather_forecast_snapshots "
            "(plot_id, source, model, issued_at, valid_time, lead_hours, precipitation_mm) "
            "values ($1, 'open_meteo', 'best_match', $2::timestamptz, "
            "$2::timestamptz + make_interval(hours => $3), $3, $4)",
            PLOT, issued, i, prakiraan_mm,
        )


# --- G1 ---------------------------------------------------------------------
async def test_g1_menahan_saat_tidak_ada_bacaan(admin, ingest):
    batch = await _batch(admin)
    await _config(admin, batch)
    d = await ft.evaluate(ingest, str(PLOT), datetime.now(timezone.utc))
    assert d.g1_pass is False
    assert d.outcome == "blocked_g1"
    assert d.v_recommended_ml is None


async def test_g1_menahan_saat_bacaan_kurang(admin, ingest):
    batch = await _batch(admin)
    await _config(admin, batch)
    await _bacaan(admin, n=3)
    d = await ft.evaluate(ingest, str(PLOT), datetime.now(timezone.utc))
    assert d.g1_pass is False
    assert "bacaan" in d.g1_reason


# --- G2 ---------------------------------------------------------------------
async def test_g2_menahan_saat_theta_di_luar_jendela(admin, ingest):
    batch = await _batch(admin)
    await _config(admin, batch)
    await _bacaan(admin, theta=50.0)
    await _hujan(admin)
    d = await ft.evaluate(ingest, str(PLOT), datetime.now(timezone.utc))
    assert d.g1_pass is False  # theta di luar jendela -> fungsi mengembalikan 0 baris
    assert d.outcome == "blocked_g1"


async def test_g2_menahan_saat_jeda_belum_lewat(admin, ingest, monkeypatch):
    batch = await _batch(admin)
    await _config(admin, batch)
    await _bacaan(admin)
    await _hujan(admin)
    monkeypatch.setenv("FERTIGATION_MIN_INTERVAL_DAYS", "6")
    at = datetime.now(timezone.utc)
    # Usulan kemarin harus berstatus memberi dosis, karena hanya itu yang
    # dihitung sebagai usulan oleh days_since_last_proposal.
    await admin.execute(
        "insert into public.fertigation_decisions (plot_id, node_id, decision_timestamp, outcome) "
        "values ($1, $2, $3, 'recommend')",
        PLOT, NODE1, at - timedelta(days=1),
    )
    d = await ft.evaluate(ingest, str(PLOT), at)
    assert d.g2_pass is False
    assert "jeda" in d.g2_reason


# --- G3 dan rumus r ---------------------------------------------------------
async def test_r_sama_dengan_satu_saat_ecadj_sama_dengan_ecbase(admin, ingest):
    """r = 1 tepat di ECbase, dan volumenya sama dengan V_dasar."""
    cfg = ft.Config(
        id="x", plot_id=str(PLOT), node_id=str(NODE1), theta_ref_pct=59.5,
        s_ec_per_theta=4.0, theta_valid_min_pct=58, theta_valid_max_pct=63,
        ec_window_min=60, ec_base_uscm=238.8, k_ec_per_ml=0.1159,
        v_dasar_ml=382, v_maks_ml=497.1, r_min=0.7, r_max=1.3, ec_max_factor=1.5,
        sensor_min_readings=6, parameters_approved=True, rain_forecast_max_mm=15,
    )
    r = ft._hitungan_r(cfg, 238.8)
    assert r == pytest.approx(1.0, abs=1e-9)
    faktor, vol = ft._batasi(cfg, r)
    assert faktor == pytest.approx(1.0)
    assert vol == pytest.approx(382.0)


async def test_r_di_bawah_min_tidak_memberi_dosis():
    cfg = ft.Config(
        id="x", plot_id=str(PLOT), node_id=str(NODE1), theta_ref_pct=59.5,
        s_ec_per_theta=4.0, theta_valid_min_pct=58, theta_valid_max_pct=63,
        ec_window_min=60, ec_base_uscm=238.8, k_ec_per_ml=0.1159,
        v_dasar_ml=382, v_maks_ml=497.1, r_min=0.7, r_max=1.3, ec_max_factor=1.5,
        sensor_min_readings=6, parameters_approved=True, rain_forecast_max_mm=15,
    )
    # ECadj di atas target -> r negatif
    r = ft._hitungan_r(cfg, 283.0)
    assert r < 0.7
    _, vol = ft._batasi(cfg, r)
    assert vol == 0.0


async def test_r_di_atas_maks_dipotong_di_batas_pompa():
    cfg = ft.Config(
        id="x", plot_id=str(PLOT), node_id=str(NODE1), theta_ref_pct=59.5,
        s_ec_per_theta=4.0, theta_valid_min_pct=58, theta_valid_max_pct=63,
        ec_window_min=60, ec_base_uscm=238.8, k_ec_per_ml=0.1159,
        v_dasar_ml=382, v_maks_ml=497.1, r_min=0.7, r_max=1.3, ec_max_factor=1.5,
        sensor_min_readings=6, parameters_approved=True, rain_forecast_max_mm=15,
    )
    r = ft._hitungan_r(cfg, 150.0)
    assert r > 1.3
    faktor, vol = ft._batasi(cfg, r)
    assert faktor == pytest.approx(1.3)
    assert vol == pytest.approx(382 * 1.3)
    # masih di bawah batas keras 300 detik pada 1,657 mL/s
    assert vol <= 497.1


# --- rekomendasi ------------------------------------------------------------
async def test_rekomendasi_pending_dibuat_saat_gerbang_lolos(admin, ingest, monkeypatch):
    batch = await _batch(admin)
    await _config(admin, batch)
    # Debit hasil kalibrasi lapangan: 382 mL = 231 s, di bawah batas 300 s.
    await admin.execute(
        "update public.node_actuator_config set dose_flow_ml_per_s = 1.657, max_dose_day_s = 300 "
        "where node_id = $1", NODE1)
    await _bacaan(admin, ec=172.7)
    await _hujan(admin)
    monkeypatch.setenv("FERTIGATION_MIN_INTERVAL_DAYS", "0")
    at = datetime.now(timezone.utc)
    cfg_id = await admin.fetchval("select id from public.fertigation_config limit 1")
    obs = await ingest.fetchval("select public.fertigation_rain_config($1,$2,false)", cfg_id, at)
    fc = await ingest.fetchval("select public.fertigation_rain_config($1,$2,true)", cfg_id, at)
    d = await ft.evaluate(ingest, str(PLOT), at)
    assert d.outcome == "recommend", (
        f"obs={obs} fc={fc} | {d.g1_reason} | {d.g2_reason} | {d.g3_reason}"
    )
    d.extra["decision_id"] = await ft.write_decision(ingest, d)
    d.extra["nutrient_batch_id"] = str(batch)
    rid = await ft.write_recommendation(ingest, d, at)
    assert rid is not None
    baris = await admin.fetchrow("select * from public.fertigation_recommendations where id = $1", rid)
    assert baris["approval_status"] == "pending"
    assert baris["nutrient_batch_id"] == batch
    assert baris["decision_id"] is not None
    assert baris["valid_until"] is not None
    assert baris["volume_pump_ml"] > 0


async def test_tanpa_batch_tidak_membuat_rekomendasi(admin, ingest, monkeypatch):
    batch = await _batch(admin)
    await _config(admin, batch)
    await _bacaan(admin, ec=172.7)
    await _hujan(admin)
    monkeypatch.setenv("FERTIGATION_MIN_INTERVAL_DAYS", "0")
    at = datetime.now(timezone.utc)
    d = await ft.evaluate(ingest, str(PLOT), at)
    d.extra["decision_id"] = await ft.write_decision(ingest, d)
    d.extra["nutrient_batch_id"] = None  # config tanpa batch
    rid = await ft.write_recommendation(ingest, d, at)
    assert rid is None
    assert await admin.fetchval(
        "select count(*) from public.fertigation_recommendations where decision_id = $1",
        d.extra["decision_id"],
    ) == 0


async def test_run_once_idempoten_dalam_sehari(admin, ingest, monkeypatch):
    batch = await _batch(admin)
    await _config(admin, batch, decision_hour=datetime.now(WIB).hour)
    await _bacaan(admin, ec=172.7)
    await _hujan(admin)
    monkeypatch.setenv("FERTIGATION_MIN_INTERVAL_DAYS", "0")
    at = datetime.now(timezone.utc)
    hasil1 = await ft.run_once(ingest, at=at)
    hasil2 = await ft.run_once(ingest, at=at)
    assert len(hasil1) == 1
    assert hasil2 == []


# --- hak akses --------------------------------------------------------------
async def test_role_tanpa_hak_ditolak_jelas(admin):
    """Role yang tidak punya SELECT harus gagal dengan pesan migrasi v16a."""
    try:
        await admin.execute("drop role if exists uji_tanpa_hak")
        await admin.execute("create role uji_tanpa_hak login password 'uji'")
    except asyncpg.PostgresError:
        pytest.skip("tidak bisa membuat role uji")
    try:
        conn = await asyncpg.connect(
            INGEST_DSN.replace("smile_ingest", "uji_tanpa_hak").replace("4lw4y55m1l3", "uji")
        )
        try:
            with pytest.raises(ft.FertigationError) as e:
                await ft.require_rights(conn)
            assert "v16a" in str(e.value)
        finally:
            await conn.close()
    finally:
        await admin.execute("drop role if exists uji_tanpa_hak")


async def test_volume_melebihi_batas_pompa_tidak_dibuatkan_rekomendasi(admin, ingest, monkeypatch):
    """Dosis yang butuh lebih dari max_dose_day_s tidak boleh jadi rekomendasi.

    RPC persetujuan menolak durasi di atas batas perangkat, jadi rekomendasi
    seperti itu hanya akan menggantung tanpa bisa dieksekusi.
    """
    batch = await _batch(admin)
    await _config(admin, batch)
    await admin.execute(
        "update public.node_actuator_config set dose_flow_ml_per_s = 1.0 where node_id = $1",
        NODE1,
    )
    await _bacaan(admin, ec=172.7)
    await _hujan(admin)
    monkeypatch.setenv("FERTIGATION_MIN_INTERVAL_DAYS", "0")
    at = datetime.now(timezone.utc)
    d = await ft.evaluate(ingest, str(PLOT), at)
    d.extra["nutrient_batch_id"] = str(batch)
    d.extra["decision_id"] = await ft.write_decision(ingest, d)
    rid = await ft.write_recommendation(ingest, d, at)
    assert rid is None
    assert d.outcome == "blocked_pump"
    assert await admin.fetchval(
        "select count(*) from public.fertigation_recommendations where decision_id = $1",
        d.extra["decision_id"],
    ) == 0


# --- persetujuan petani lewat RPC asli --------------------------------------
async def test_rpc_setuju_membuat_perintah_dan_menolak_sebelum_disetujui(admin, ingest, monkeypatch):
    """Rantai penuh: usulan -> pending -> setuju -> perintah.

    Dispatcher tidak boleh mengirim apa pun sebelum approval_status berubah.
    RPC approve_fertigation_recommendation yang dipakai aplikasi diuji apa
    adanya, bukan tiruan.
    """
    from app import dispatcher

    batch = await _batch(admin)
    await _config(admin, batch)
    await admin.execute(
        "update public.node_actuator_config set dose_flow_ml_per_s = 1.657, max_dose_day_s = 300 "
        "where node_id = $1", NODE1)
    await admin.execute("update public.plots set user_id = $1 where id = $2",
                        uuid.UUID("00000000-0000-0000-0000-0000000000aa"), PLOT)
    # RPC menolak persetujuan manual saat pompa AUTO: memang begitu aturannya.
    await admin.execute("update public.nodes set pump_mode = 'manual' where id = $1", NODE1)
    await _bacaan(admin, ec=172.7)
    await _hujan(admin)
    monkeypatch.setenv("FERTIGATION_MIN_INTERVAL_DAYS", "0")

    at = datetime.now(timezone.utc)
    d = await ft.evaluate(ingest, str(PLOT), at)
    d.extra["nutrient_batch_id"] = str(batch)
    d.extra["decision_id"] = await ft.write_decision(ingest, d)
    rec = await ft.write_recommendation(ingest, d, at)
    assert rec is not None

    # 1. belum disetujui -> dispatcher tidak memilih apa pun
    assert await ingest.fetchval(
        "select count(*) from public.fertigation_recommendations "
        "where approval_status = 'approved' and id = $1", uuid.UUID(rec)) == 0

    # 2. petani menekan setuju lewat RPC
    async with ingest.transaction():
        await ingest.execute("select set_config('request.jwt.claims', $1, true)",
                             '{"sub":"00000000-0000-0000-0000-0000000000aa","role":"authenticated"}')
        cmd = await ingest.fetchval(
            "select public.approve_fertigation_recommendation($1, 'approve')", uuid.UUID(rec))
    assert cmd is not None

    baris = await admin.fetchrow("select * from public.fertigation_recommendations where id = $1",
                                 uuid.UUID(rec))
    assert baris["approval_status"] == "approved"
    assert baris["approved_volume_ml"] > 0

    # 3. perintah lahir dan menunggu diambil firmware
    perintah = await admin.fetchrow(
        "select * from public.actuator_commands where fertigation_recommendation_id = $1",
        uuid.UUID(rec))
    assert perintah is not None
    assert perintah["command"] == "fertigate"
    assert 0 < perintah["dose_s"] <= 300
    assert perintah["status"] == "pending"


async def test_rpc_menolak_tolak_tanpa_perintah(admin, ingest, monkeypatch):
    batch = await _batch(admin)
    await _config(admin, batch)
    await admin.execute(
        "update public.node_actuator_config set dose_flow_ml_per_s = 1.657, max_dose_day_s = 300 "
        "where node_id = $1", NODE1)
    await admin.execute("update public.plots set user_id = $1 where id = $2",
                        uuid.UUID("00000000-0000-0000-0000-0000000000aa"), PLOT)
    await _bacaan(admin, ec=172.7)
    await _hujan(admin)
    monkeypatch.setenv("FERTIGATION_MIN_INTERVAL_DAYS", "0")

    at = datetime.now(timezone.utc)
    d = await ft.evaluate(ingest, str(PLOT), at)
    d.extra["nutrient_batch_id"] = str(batch)
    d.extra["decision_id"] = await ft.write_decision(ingest, d)
    rec = await ft.write_recommendation(ingest, d, at)

    async with ingest.transaction():
        await ingest.execute("select set_config('request.jwt.claims', $1, true)",
                             '{"sub":"00000000-0000-0000-0000-0000000000aa","role":"authenticated"}')
        hasil = await ingest.fetchval(
            "select public.approve_fertigation_recommendation($1, 'reject')", uuid.UUID(rec))
    assert hasil is None
    assert await admin.fetchval(
        "select approval_status from public.fertigation_recommendations where id = $1",
        uuid.UUID(rec)) == "rejected"
    assert await admin.fetchval(
        "select count(*) from public.actuator_commands where fertigation_recommendation_id = $1",
        uuid.UUID(rec)) == 0


async def test_config_dengan_v_dasar_terlalu_besar_ditolak(admin, ingest):
    """V_dasar x r_max di atas V_maks harus gagal saat memuat, bukan saat setuju.

    Trigger fertigation_config_validate tidak memeriksa ini, jadi tanpa
    pemeriksaan di modul, rekomendasi lahir tetapi selalu ditolak saat
    persetujuan.
    """
    batch = await _batch(admin)
    await _config(admin, batch, v_dasar_ml=420.0, v_maks_ml=497.1)
    with pytest.raises(ft.FertigationError) as e:
        await ft.load_config(ingest, str(PLOT), datetime.now(timezone.utc))
    assert "melebihi V_maks" in str(e.value)


async def test_config_dengan_v_dasar_aman_diterima(admin, ingest):
    batch = await _batch(admin)
    await _config(admin, batch, v_dasar_ml=382.0, v_maks_ml=497.1)
    cfg = await ft.load_config(ingest, str(PLOT), datetime.now(timezone.utc))
    assert cfg.v_dasar_ml == pytest.approx(382.0)

async def test_rekomendasi_tanpa_mengisi_extra_batch(admin, ingest, monkeypatch):
    """Jalur scripts/run_fertigation.py: batch tidak diisi pemanggil.

    run_once mengisi d.extra["nutrient_batch_id"] sendiri, sedangkan CLI tidak.
    Sebelumnya write_recommendation langsung menyerah, sehingga CLI selalu
    melaporkan "rekomendasi tidak dibuat" walau config-nya sah. Tes ini meniru
    jalur CLI apa adanya: tanpa menyentuh d.extra.
    """
    batch = await _batch(admin)
    await _config(admin, batch)
    await admin.execute(
        "update public.node_actuator_config set dose_flow_ml_per_s = 1.657, max_dose_day_s = 300 "
        "where node_id = $1", NODE1)
    await _bacaan(admin, ec=172.7)
    await _hujan(admin)
    monkeypatch.setenv("FERTIGATION_MIN_INTERVAL_DAYS", "0")

    at = datetime.now(timezone.utc)
    d = await ft.evaluate(ingest, str(PLOT), at)
    assert "nutrient_batch_id" not in d.extra
    d.extra["decision_id"] = await ft.write_decision(ingest, d)
    rec = await ft.write_recommendation(ingest, d, at)

    assert rec is not None
    baris = await admin.fetchrow(
        "select nutrient_batch_id, approval_status, decision_id "
        "from public.fertigation_recommendations where id = $1", uuid.UUID(rec))
    assert baris["nutrient_batch_id"] == batch      # sama dengan batch di config
    assert baris["approval_status"] == "pending"
    assert baris["decision_id"] is not None
