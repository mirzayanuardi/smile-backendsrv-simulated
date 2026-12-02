"""Rule engine fertigasi SMILE — gerbang G1/G2/G3, rumus r, dan penyimpanan keputusan.

Mengikuti Konsep Fertigasi SMILE:
  Bab 6.1  G1 mutu data, G2 kelayakan theta/hujan, G3 batas EC
  Bab 6.2  r = (EC_target - EC_adj) / (k * V_dasar); batas 0,7 dan 1,3
  Bab 6.1  mode awal: selama k kosong, G3 belum aktif dan hanya V_dasar
           yang ditampilkan untuk dosis uji manual (outcome recommend_uncalibrated)

Tidak membuat atau mengubah objek basis data. Hanya membaca tabel yang ada dan
menulis satu baris ke fertigation_decisions.

Hak akses: modul ini berjalan dengan role aplikasi (smile_ingest) lewat pool
app.db.Database. Role itu harus punya SELECT pada fertigation_config,
fertigation_decisions, dan INSERT pada fertigation_decisions serta
fertigation_recommendations (migrasi v16a). Kalau haknya belum ada,
require_rights() berhenti dengan pesan jelas alih-alih diam-diam
menghasilkan nol baris.
"""

from __future__ import annotations

import asyncio
import logging
import os
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

import asyncpg

log = logging.getLogger("smile.fertigation")
WIB = timezone(timedelta(hours=7))

# Batas faktor dosis (Bab 6.2 / Lampiran A)
R_MIN_DEFAULT = 0.7
R_MAX_DEFAULT = 1.3
EC_MAX_FACTOR_DEFAULT = 1.5


class FertigationError(RuntimeError):
    """Kesalahan konfigurasi atau data yang menghalangi keputusan."""


@dataclass
class Config:
    id: str
    plot_id: str
    node_id: str
    theta_ref_pct: float
    s_ec_per_theta: float
    theta_valid_min_pct: float
    theta_valid_max_pct: float
    ec_window_min: int
    ec_base_uscm: float | None
    k_ec_per_ml: float | None
    v_dasar_ml: float | None
    v_maks_ml: float | None
    r_min: float
    r_max: float
    ec_max_factor: float
    sensor_min_readings: int
    parameters_approved: bool
    rain_forecast_max_mm: float | None
    decision_hour: int = 8
    nutrient_batch_id: str | None = None
    model_id: str | None = None


@dataclass
class State:
    window_start: datetime | None
    window_end: datetime | None
    ec25_uscm: float | None
    theta_pct: float | None
    soil_temperature_c: float | None
    ec_adj_uscm: float | None
    n_readings: int
    theta_valid: bool


@dataclass
class Decision:
    plot_id: str
    node_id: str | None
    config_id: str | None
    decision_timestamp: datetime
    state: State
    rain_24h_mm: float | None = None
    rain_forecast_12h_mm: float | None = None
    days_since_last_dose: float | None = None
    last_dose_ml: float | None = None
    last_response_per_ml: float | None = None
    ec_trend_24h: float | None = None
    g1_pass: bool = False
    g1_reason: str = ""
    g2_pass: bool = False
    g2_reason: str = ""
    g3_pass: bool | None = None
    g3_reason: str = ""
    r_formula: float | None = None
    factor: float | None = None
    v_recommended_ml: float | None = None
    outcome: str = "blocked_g1"
    decision_source: str = "rule"
    model_version: str | None = None
    data_version: str | None = None
    extra: dict = field(default_factory=dict)


# ---------------------------------------------------------------- konfigurasi

_CONFIG_SQL = """
select id, plot_id, node_id, theta_ref_pct, s_ec_per_theta,
       theta_valid_min_pct, theta_valid_max_pct, ec_window_min,
       ec_base_uscm, k_ec_per_ml, v_dasar_ml, v_maks_ml,
       r_min, r_max, ec_max_factor, sensor_min_readings,
       parameters_approved, rain_forecast_max_mm, decision_hour, nutrient_batch_id
from public.fertigation_config
where plot_id = $1 and valid_from <= $2::timestamptz
order by valid_from desc, created_at desc, id desc
limit 1
"""


async def load_config(conn: asyncpg.Connection, plot_id: str, at: datetime) -> Config:
    row = await conn.fetchrow(_CONFIG_SQL, plot_id, at)
    if row is None:
        raise FertigationError(
            f"tidak ada fertigation_config berlaku untuk plot {plot_id} pada {at.isoformat()}"
        )
    cfg = _config_dari_baris(row)
    _periksa_batas_volume(cfg)
    return cfg


def _periksa_batas_volume(cfg: "Config") -> None:
    """Pastikan V_dasar x r_max masih di bawah V_maks.

    Trigger fertigation_config_validate tidak memeriksa ini: ia hanya memeriksa
    V_maks terhadap kapasitas pompa. Tanpa pemeriksaan di sini, rumus bisa
    meminta volume di atas V_maks dan RPC persetujuan akan menolaknya.
    """
    if not cfg.v_dasar_ml or not cfg.v_maks_ml:
        return
    puncak = cfg.v_dasar_ml * cfg.r_max
    if puncak > cfg.v_maks_ml + 1e-6:
        raise FertigationError(
            f"V_dasar {cfg.v_dasar_ml:g} mL x r_max {cfg.r_max:g} = {puncak:.1f} mL "
            f"melebihi V_maks {cfg.v_maks_ml:g} mL. Dosis maksimum akan ditolak "
            f"saat persetujuan. Kecilkan V_dasar atau naikkan V_maks."
        )


def _config_dari_baris(row) -> "Config":
    return Config(
        id=str(row["id"]),
        plot_id=str(row["plot_id"]),
        node_id=str(row["node_id"]),
        theta_ref_pct=float(row["theta_ref_pct"]),
        s_ec_per_theta=float(row["s_ec_per_theta"]),
        theta_valid_min_pct=float(row["theta_valid_min_pct"]),
        theta_valid_max_pct=float(row["theta_valid_max_pct"]),
        ec_window_min=int(row["ec_window_min"]),
        ec_base_uscm=None if row["ec_base_uscm"] is None else float(row["ec_base_uscm"]),
        k_ec_per_ml=None if row["k_ec_per_ml"] is None else float(row["k_ec_per_ml"]),
        v_dasar_ml=None if row["v_dasar_ml"] is None else float(row["v_dasar_ml"]),
        v_maks_ml=None if row["v_maks_ml"] is None else float(row["v_maks_ml"]),
        r_min=float(row["r_min"]),
        r_max=float(row["r_max"]),
        ec_max_factor=float(row["ec_max_factor"]),
        sensor_min_readings=int(row["sensor_min_readings"]),
        parameters_approved=bool(row["parameters_approved"]),
        rain_forecast_max_mm=(
            None if row["rain_forecast_max_mm"] is None else float(row["rain_forecast_max_mm"])
        ),
        decision_hour=int(row["decision_hour"] or 8),
        nutrient_batch_id=(
            None if row["nutrient_batch_id"] is None else str(row["nutrient_batch_id"])
        ),
    )


# ---------------------------------------------------------------- pembacaan

_VERSION_SQL = "select version from public.model_registries where is_active order by trained_date desc limit 1"


async def _ec_adj(conn, config_id: str, at: datetime):
    return await conn.fetchrow(
        "select ec25_uscm, theta_pct, soil_temperature_c, ec_adj_uscm, "
        "       n_readings, theta_valid, window_start, window_end "
        "from public.fertigation_ec_adj_config($1, $2)",
        config_id, at,
    )


async def read_state(conn, cfg: Config, at: datetime) -> State:
    row = await _ec_adj(conn, cfg.id, at)
    if row is None:
        return State(None, None, None, None, None, None, 0, False)
    return State(
        window_start=row["window_start"],
        window_end=row["window_end"],
        ec25_uscm=None if row["ec25_uscm"] is None else float(row["ec25_uscm"]),
        theta_pct=None if row["theta_pct"] is None else float(row["theta_pct"]),
        soil_temperature_c=(
            None if row["soil_temperature_c"] is None else float(row["soil_temperature_c"])
        ),
        ec_adj_uscm=None if row["ec_adj_uscm"] is None else float(row["ec_adj_uscm"]),
        n_readings=int(row["n_readings"] or 0),
        theta_valid=bool(row["theta_valid"]),
    )


async def rain_24h(conn, cfg: Config, at: datetime) -> float | None:
    """Hujan 24 jam dari arsip cuaca, dihitung oleh fungsi database.

    fertigation_rain_config menuntut 24 slot jam tanpa celah; kalau ada celah
    hasilnya NULL, bukan nol. Itu perilaku yang benar: hujan yang tidak lengkap
    tidak boleh dianggap tidak hujan.
    """
    return await conn.fetchval(
        "select public.fertigation_rain_config($1, $2::timestamptz, false)",
        cfg.id, at,
    )


async def rain_forecast_12h(conn, cfg: Config, at: datetime) -> float | None:
    """Prakiraan hujan 12 jam ke depan dari snapshot terakhir yang masih segar."""
    return await conn.fetchval(
        "select public.fertigation_rain_config($1, $2::timestamptz, true)",
        cfg.id, at,
    )


_PROPOSAL_SQL = """
select max(decision_timestamp) from public.fertigation_decisions
where plot_id = $1 and decision_timestamp <= $2::timestamptz
  and outcome::text in ('recommend', 'recommend_uncalibrated')
"""

_DOSE_SQL = """
select a.execution_timestamp, a.actual_volume,
       r.delta_ec_adj, r.v_actual_ml, r.readable, r.theta_comparable
from public.fertigation_actions a
left join public.fertigation_dose_responses r on r.fertigation_action_id = a.id
where a.plot_id = $1
  and a.execution_timestamp <= $2::timestamptz
  and a.execution_status::text in ('success', 'overridden')
order by a.execution_timestamp desc
limit 1
"""


async def dose_history(conn, plot_id: str, at: datetime):
    """Kembalikan (hari_sejak, volume_ml, respons_per_ml) dari dosis terakhir."""
    row = await conn.fetchrow(_DOSE_SQL, plot_id, at)
    if row is None:
        return None, None, None
    ts = row["execution_timestamp"]
    days = (at - ts).total_seconds() / 86400.0 if ts else None
    vol = row["actual_volume"]
    vol = float(vol) if vol is not None else None
    if vol is None and row["v_actual_ml"] is not None:
        vol = float(row["v_actual_ml"])
    resp = None
    if row["delta_ec_adj"] is not None and vol and vol > 0 and row["readable"] is not False:
        resp = float(row["delta_ec_adj"]) / vol
    return days, vol, resp


async def days_since_last_proposal(conn, plot_id: str, at: datetime) -> float | None:
    """Jarak ke usulan dosis terakhir, supaya jeda juga berlaku walau belum dieksekusi."""
    ts = await conn.fetchval(_PROPOSAL_SQL, plot_id, at)
    if ts is None:
        return None
    return (at - ts).total_seconds() / 86400.0


async def ec_trend_24h(conn, cfg: Config, at: datetime) -> float | None:
    now = await _ec_adj(conn, cfg.id, at)
    then = await _ec_adj(conn, cfg.id, at - timedelta(hours=24))
    if not now or not then:
        return None
    if not now["theta_valid"] or not then["theta_valid"]:
        return None
    if now["ec_adj_uscm"] is None or then["ec_adj_uscm"] is None:
        return None
    return float(now["ec_adj_uscm"]) - float(then["ec_adj_uscm"])


async def active_model_version(conn) -> str | None:
    return await conn.fetchval(_VERSION_SQL)


# ---------------------------------------------------------------- keputusan

def _hitungan_r(cfg: Config, ec_adj: float):
    """r menurut rumus Bab 6.2. Butuh k dan v_dasar."""
    if not cfg.k_ec_per_ml or not cfg.v_dasar_ml or cfg.ec_base_uscm is None:
        return None
    k_v = cfg.k_ec_per_ml * cfg.v_dasar_ml
    if k_v <= 0:
        return None
    ec_target = cfg.ec_base_uscm + k_v
    return (ec_target - ec_adj) / k_v


def _batasi(cfg: Config, r: float) -> tuple[float, float]:
    """Ubah r menjadi (faktor, volume) menurut batas 0,7 / 1,3 dan Vmaks."""
    if r < cfg.r_min:
        return 0.0, 0.0
    factor = min(r, cfg.r_max)
    vol = factor * (cfg.v_dasar_ml or 0.0)
    if cfg.v_maks_ml:
        vol = min(vol, cfg.v_maks_ml)
        factor = vol / cfg.v_dasar_ml if cfg.v_dasar_ml else factor
    return factor, vol


async def evaluate(conn, plot_id: str, at: datetime) -> Decision:
    cfg = await load_config(conn, plot_id, at)
    st = await read_state(conn, cfg, at)

    d = Decision(
        plot_id=plot_id,
        node_id=cfg.node_id,
        config_id=cfg.id,
        decision_timestamp=at,
        state=st,
        model_version=await active_model_version(conn),
        data_version=f"cfg:{cfg.id}",
    )

    d.rain_24h_mm = await rain_24h(conn, cfg, at)
    d.rain_forecast_12h_mm = await rain_forecast_12h(conn, cfg, at)
    d.days_since_last_dose, d.last_dose_ml, d.last_response_per_ml = await dose_history(
        conn, plot_id, at
    )
    _usul = await days_since_last_proposal(conn, plot_id, at)
    if _usul is not None:
        d.days_since_last_dose = (
            _usul if d.days_since_last_dose is None
            else min(d.days_since_last_dose, _usul)
        )
    d.ec_trend_24h = await ec_trend_24h(conn, cfg, at)

    # ---- G1a: mutu data
    alasan = []
    if st.ec_adj_uscm is None:
        alasan.append("ECadj kosong")
    if not st.theta_valid and st.n_readings > 0:
        alasan.append("theta di luar rentang valid atau sebaran bacaan tidak rata")
    if st.n_readings < cfg.sensor_min_readings:
        alasan.append(
            f"bacaan dalam jendela theta {cfg.theta_valid_min_pct:g}-"
            f"{cfg.theta_valid_max_pct:g}: {st.n_readings} < minimal {cfg.sensor_min_readings}"
        )
    d.g1_pass = not alasan
    d.g1_reason = "lolos" if d.g1_pass else "; ".join(alasan)
    if not d.g1_pass:
        d.outcome = "blocked_g1"
        return d

    # ---- G2: kelayakan theta dan hujan
    alasan = []
    if cfg.theta_valid_min_pct > st.theta_pct or st.theta_pct > cfg.theta_valid_max_pct:
        alasan.append(
            f"theta {st.theta_pct:.2f} di luar {cfg.theta_valid_min_pct:g}-"
            f"{cfg.theta_valid_max_pct:g}"
        )
    _jeda = float(os.environ.get("FERTIGATION_MIN_INTERVAL_DAYS", "6") or 0)
    if _jeda > 0 and d.days_since_last_dose is not None and d.days_since_last_dose < _jeda:
        alasan.append(
            f"jeda {d.days_since_last_dose:.1f} hari < minimum {_jeda:g} hari"
        )
    if cfg.rain_forecast_max_mm is not None:
        if d.rain_forecast_12h_mm is None:
            alasan.append("prakiraan hujan tidak tersedia")
        elif d.rain_forecast_12h_mm > cfg.rain_forecast_max_mm:
            alasan.append(
                f"prakiraan hujan {d.rain_forecast_12h_mm:.1f} mm > "
                f"{cfg.rain_forecast_max_mm:.1f} mm"
            )
    d.g2_pass = not alasan
    d.g2_reason = "lolos" if d.g2_pass else "; ".join(alasan)
    if not d.g2_pass:
        d.outcome = "blocked_g2"
        return d

    # ---- mode awal: k belum ada -> G3 belum aktif, hanya V_dasar
    if cfg.k_ec_per_ml is None:
        d.g3_pass = None
        d.g3_reason = "belum aktif: k_ec_per_ml kosong"
        d.r_formula = None
        # Tanpa k besarannya tidak bisa dihitung, tetapi arahnya masih bisa dinilai:
        # ECadj di atas ECbase berarti garam masih cukup, jadi tidak perlu dosis uji.
        if cfg.ec_base_uscm is not None and st.ec_adj_uscm >= cfg.ec_base_uscm:
            d.factor = 0.0
            d.v_recommended_ml = 0.0
            d.outcome = "not_needed"
            d.g3_reason += (
                f"; ECadj {st.ec_adj_uscm:.1f} >= ECbase {cfg.ec_base_uscm:.1f}, "
                "belum perlu pupuk (arah saja; besar dosis butuh k)"
            )
            return d
        d.factor = None
        d.v_recommended_ml = cfg.v_dasar_ml if cfg.parameters_approved else None
        d.outcome = "recommend_uncalibrated"
        if not cfg.parameters_approved:
            d.g3_reason += "; eksekusi ditahan: parameters_approved=false"
        if cfg.v_dasar_ml is None:
            d.g3_reason += "; v_dasar_ml belum ditetapkan"
        return d

    # ---- G3: batas EC
    k_v = cfg.k_ec_per_ml * (cfg.v_dasar_ml or 0.0)
    ec_max = (cfg.ec_base_uscm or 0.0) + cfg.ec_max_factor * k_v
    d.g3_pass = st.ec_adj_uscm <= ec_max
    d.g3_reason = (
        f"ECadj {st.ec_adj_uscm:.1f} <= ECmax {ec_max:.1f}"
        if d.g3_pass
        else f"ECadj {st.ec_adj_uscm:.1f} > ECmax {ec_max:.1f}"
    )
    if not d.g3_pass:
        d.outcome = "blocked_g3"
        return d

    r = _hitungan_r(cfg, st.ec_adj_uscm)
    d.r_formula = r
    if r is None:
        d.outcome = "blocked_g3"
        d.g3_pass = False
        d.g3_reason = "rumus tidak bisa dihitung: k atau V_dasar tidak sah"
        return d

    factor, vol = _batasi(cfg, r)
    if vol <= 0:
        d.factor = 0.0
        d.v_recommended_ml = 0.0
        d.outcome = "not_needed"
        return d

    d.factor = factor
    d.v_recommended_ml = vol
    d.outcome = "recommend"
    return d


# ---------------------------------------------------------------- penyimpanan

_INSERT_SQL = """
insert into public.fertigation_decisions (
  plot_id, node_id, config_id, model_id, decision_timestamp,
  ec25_uscm, ec_adj_uscm, theta_pct, soil_temperature_c,
  rain_24h_mm, rain_forecast_12h_mm, days_since_last_dose,
  last_dose_ml, last_response_per_ml, ec_trend_24h,
  g1_pass, g1_reason, g2_pass, g2_reason, g3_pass, g3_reason,
  r_rf, rf_spread, r_formula, rf_disagree, decision_source,
  factor, v_recommended_ml, outcome, data_version, model_version, origin
) values (
  $1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15,
  $16,$17,$18,$19,$20,$21,$22,$23,$24,$25,$26,$27,$28,$29,$30,$31,'real'
) returning id
"""


async def write_decision(conn, d: Decision) -> str:
    return str(
        await conn.fetchval(
            _INSERT_SQL,
            d.plot_id, d.node_id, d.config_id, d.extra.get("model_id"), d.decision_timestamp,
            d.state.ec25_uscm, d.state.ec_adj_uscm, d.state.theta_pct,
            d.state.soil_temperature_c,
            d.rain_24h_mm, d.rain_forecast_12h_mm, d.days_since_last_dose,
            d.last_dose_ml, d.last_response_per_ml, d.ec_trend_24h,
            d.g1_pass, d.g1_reason, d.g2_pass, d.g2_reason, d.g3_pass, d.g3_reason,
            d.extra.get("r_rf"), d.extra.get("rf_spread"), d.r_formula,
            d.extra.get("rf_disagree"), d.decision_source,
            d.factor, d.v_recommended_ml, d.outcome, d.data_version, d.model_version,
        )
    )


async def require_rights(conn) -> None:
    """Pastikan role aplikasi benar-benar bisa dipakai mesin fertigasi.

    Tanpa pemeriksaan ini, kegagalan hak akses muncul sebagai nol baris
    (RLS menolak tanpa error) dan mesin tampak "tidak menemukan konfigurasi".
    """
    try:
        ok = await conn.fetchval("select has_table_privilege('fertigation_config','SELECT')")
    except Exception as exc:  # noqa: BLE001
        raise FertigationError(f"tidak bisa memeriksa hak akses: {exc}") from exc
    if not ok:
        raise FertigationError(
            "role aplikasi tidak punya SELECT pada fertigation_config. "
            "Jalankan migrasi v16a (GRANT + policy RLS) lebih dulu."
        )


# ---------------------------------------------------------------- rekomendasi

# Massa garam per dosis dasar. Berasal dari resep tetap (galon 3,0 g/L, 350 mL),
# bukan dari kolom: fertigation_config tidak menyimpan konsentrasi stok.
DASAR_GARAM_G = 2.33
BASE_DOSE_SOURCE = "galon 6,10 g/L; 382 mL = 2,33 g garam"

_FORCE_SQL = "select dose_flow_ml_per_s from public.node_actuator_config where node_id = $1"

_REC_INSERT = """
insert into public.fertigation_recommendations (
  plot_id, recommendation_timestamp, dosis_dasar_g, modulation_factor, final_dose_g,
  volume_pump_ml, pump_duration_seconds, status, reason, base_dose_source,
  decision_id, decision_source, r_formula, valid_until, approval_status, nutrient_batch_id
) values (
  $1, $2, $3, $4, $5, $6, $7,
  $8::text::public.fertigation_recommendation_type,
  $9, $10, $11, $12, $13, $14, 'pending', $15
) returning id
"""


def _status_rekomendasi(d: Decision) -> str:
    """Petakan keputusan ke enum fertigation_recommendation_type."""
    if d.outcome == "not_needed":
        return "tunda"
    if d.outcome not in ("recommend", "recommend_uncalibrated"):
        return "blokir"
    if d.r_formula is not None and d.factor is not None and d.r_formula > (d.factor or 0) + 1e-9:
        return "naikkan"
    return "normal"


async def write_recommendation(conn, d: Decision, at: datetime) -> str | None:
    """Buat baris rekomendasi berstatus pending untuk disetujui atau ditolak petani.

    Hanya dibuat kalau ada volume yang bisa dieksekusi. Tanpa volume tidak ada
    yang perlu disetujui, dan alasannya sudah tercatat di fertigation_decisions.
    """
    if not d.v_recommended_ml or d.v_recommended_ml <= 0:
        return None
    batch = d.extra.get("nutrient_batch_id")
    if not batch and d.config_id:
        # run_once mengisi ini sendiri, tetapi pemanggil lain (misalnya
        # scripts/run_fertigation.py) tidak. Tanpa cadangan ini rekomendasi tidak
        # pernah lahir dari jalur CLI padahal konfigurasinya sah. Sumber kebenaran
        # tetap fertigation_config, dan RPC menuntut batch rekomendasi = batch config.
        batch = await conn.fetchval(
            "select nutrient_batch_id from public.fertigation_config where id = $1",
            d.config_id,
        )
        if batch:
            d.extra["nutrient_batch_id"] = str(batch)
    if not batch:
        log.warning(
            "rekomendasi dilewati: fertigation_config belum menunjuk nutrient_batch aktif, "
            "sehingga RPC persetujuan akan menolak"
        )
        return None

    flow = await conn.fetchval(_FORCE_SQL, d.node_id)
    if not flow or float(flow) <= 0:
        log.warning("rekomendasi dilewati: dose_flow_ml_per_s node %s kosong", d.node_id)
        return None

    # Batas perangkat: satu perintah tidak boleh lebih lama dari max_dose_day_s,
    # dan RPC persetujuan menolak durasi di atasnya. Tanpa pemeriksaan ini
    # rekomendasi lahir dalam keadaan mustahil disetujui.
    batas_s = await conn.fetchval(
        "select max_dose_day_s from public.node_actuator_config where node_id = $1",
        d.node_id,
    )
    durasi = float(d.v_recommended_ml) / float(flow)

    # Debit tersimpan bisa basi antar-generasi pompa: pada proyek ini Supabase
    # menyimpan 10 mL/s sementara kalibrasi lapangan 1,657 mL/s (enam kali).
    # Selama belum diperbarui, durasi yang dilaporkan terlalu pendek.
    kalibrasi = os.environ.get("FERTIGATION_CALIBRATED_ML_PER_S", "").strip()
    if kalibrasi:
        try:
            q_kal = float(kalibrasi)
        except ValueError:
            q_kal = 0.0
        if q_kal > 0 and abs(float(flow) - q_kal) / q_kal > 0.05:
            log.warning(
                "dose_flow_ml_per_s tersimpan %.3f mL/s, kalibrasi lapangan %.3f mL/s. "
                "Durasi %.0f s akan salah %.1f kali. Perbarui node_actuator_config.",
                float(flow), q_kal, durasi, float(flow) / q_kal,
            )

    if batas_s and durasi > float(batas_s):
        log.warning(
            "rekomendasi dilewati: butuh %.0f s, batas perangkat %.0f s "
            "(ECadj %.1f, volume %.0f mL)",
            durasi, float(batas_s), d.state.ec_adj_uscm or 0.0, d.v_recommended_ml,
        )
        d.outcome = "blocked_pump"
        return None

    alasan = (
        f"ECadj {d.state.ec_adj_uscm:.1f} uS/cm, theta {d.state.theta_pct:.1f}%, "
        f"r {d.r_formula if d.r_formula is not None else 0:.2f}, "
        f"{d.v_recommended_ml:.0f} mL pada {flow} mL/s = {durasi:.0f} s"
    )
    # Mode awal: volume = V_dasar, jadi faktornya 1,0 walau r tidak dihitung.
    faktor = d.factor if d.factor is not None else 1.0
    return str(
        await conn.fetchval(
            _REC_INSERT,
            d.plot_id, at, DASAR_GARAM_G, faktor,
            DASAR_GARAM_G * faktor,
            d.v_recommended_ml, durasi, _status_rekomendasi(d), alasan,
            BASE_DOSE_SOURCE, d.extra.get("decision_id"), d.decision_source,
            d.r_formula, at + timedelta(hours=int(os.environ.get("FERTIGATION_VALID_HOURS", "24"))), d.extra.get("nutrient_batch_id"),
        )
    )


# ---------------------------------------------------------------- penjadwalan

_PLOTS_SQL = "select distinct plot_id from public.fertigation_config"

_EXPIRE_SQL = "select public.fertigation_expire_recommendations()"

_DONE_SQL = """
select 1 from public.fertigation_decisions
where plot_id = $1
  and (decision_timestamp at time zone 'Asia/Jakarta')::date
      = ($2::timestamptz at time zone 'Asia/Jakarta')::date
limit 1
"""


async def run_once(conn, at: datetime | None = None) -> list[tuple[str, str]]:
    """Evaluasi semua plot yang punya konfigurasi pada jam keputusan.

    Kembalikan daftar (plot_id, outcome). Satu plot hanya dievaluasi sekali per
    hari; pemanggilan berikutnya pada hari yang sama dilewati.
    """
    now = at or datetime.now(timezone.utc)
    hasil: list[tuple[str, str]] = []
    try:
        n_exp = await conn.fetchval(_EXPIRE_SQL)
        if n_exp:
            log.info("%s rekomendasi kedaluwarsa ditandai", n_exp)
    except Exception as exc:  # noqa: BLE001
        log.warning("gagal menandai rekomendasi kedaluwarsa: %s", exc)
    for row in await conn.fetch(_PLOTS_SQL):
        plot_id = str(row["plot_id"])
        try:
            cfg = await load_config(conn, plot_id, now)
        except FertigationError as exc:
            log.warning("plot %s dilewati: %s", plot_id, exc)
            continue
        if now.astimezone(WIB).hour != cfg.decision_hour:
            continue
        if await conn.fetchval(_DONE_SQL, plot_id, now):
            continue
        d = await evaluate(conn, plot_id, now)
        d.extra["decision_id"] = await write_decision(conn, d)
        d.extra["nutrient_batch_id"] = cfg.nutrient_batch_id
        rec_id = await write_recommendation(conn, d, now)
        if rec_id:
            log.info("rekomendasi %s dibuat (menunggu persetujuan petani)", rec_id)
        hasil.append((plot_id, d.outcome))
    return hasil


async def run_forever(database, interval_s: float = 300.0) -> None:
    """Loop latar memakai pool aplikasi.

    database adalah app.db.Database (pool asyncpg). Tidak membuka koneksi
    sendiri, supaya tidak ada kredensial kedua yang harus dirawat.
    """
    log.info("job fertigasi aktif, interval %.0f s", interval_s)
    while True:
        try:
            if database.pool is not None:
                async with database.pool.acquire() as conn:
                    await require_rights(conn)
                    for plot_id, outcome in await run_once(conn):
                        log.info("fertigasi plot=%s outcome=%s", plot_id, outcome)
        except asyncio.CancelledError:
            raise
        except FertigationError as exc:
            log.warning("fertigasi belum bisa jalan: %s", exc)
        except Exception as exc:  # noqa: BLE001
            log.warning("siklus fertigasi gagal: %s", exc)
        await asyncio.sleep(interval_s)
