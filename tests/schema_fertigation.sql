-- Skema uji untuk modul fertigasi (app/fertigation.py).
--
-- Yang dibuat di sini hanya berlaku di database uji lokal. Semuanya SUDAH ADA
-- di Supabase (diperiksa 30 Nov 2026 lewat information_schema), tetapi tidak
-- tertulis di berkas migrasi repo: schema_stub.sql berhenti di tingkat v8 dan
-- supabase_ddl_referensi.sql hanya memuat tiga fungsi.
--
-- Tanpa ini, tes fertigasi tidak bisa membangun konfigurasi yang sama dengan
-- produksi, sehingga hasil tesnya tidak menggambarkan perilaku produksi.
--
-- Dijalankan setelah schema_stub.sql + migrasi v7..v12.

-- ---------------------------------------------------------------- tabel baru

create table if not exists public.fertigation_config (
  id uuid primary key default gen_random_uuid(),
  plot_id uuid not null references public.plots (id),
  node_id uuid not null references public.nodes (id),
  theta_ref_pct double precision not null default 59.5,
  s_ec_per_theta double precision not null default 3.10,
  theta_valid_min_pct double precision not null default 58,
  theta_valid_max_pct double precision not null default 63,
  ec_window_min integer not null default 60,
  flag_exclude_regex text default 'soil_sensor_down|time_unverified|maintenance',
  ec_base_uscm double precision default 233,
  k_ec_per_ml double precision,
  ec_max_factor double precision not null default 1.5,
  nutrient_batch_id uuid references public.nutrient_batches (id),
  v_dasar_ml double precision,
  v_maks_ml double precision,
  r_min double precision not null default 0.7,
  r_max double precision not null default 1.3,
  decision_source text not null default 'rule',
  rf_spread_max double precision,
  rf_real_weight double precision not null default 10,
  rf_disagree_threshold double precision not null default 0.3,
  decision_hour smallint not null default 8,
  recommendation_valid_hours integer not null default 24,
  notes text,
  valid_from timestamptz not null default now(),
  created_by uuid,
  created_at timestamptz not null default now(),
  operation_mode text not null default 'calibrated',
  parameters_approved boolean not null default false,
  rain_observed_max_mm double precision,
  rain_forecast_max_mm double precision,
  weather_source text not null default 'open_meteo',
  weather_model text not null default 'best_match',
  observed_source text not null default 'open_meteo_archive',
  sensor_min_readings integer not null default 6,
  sensor_max_gap_min integer not null default 15,
  forecast_max_age_hours integer not null default 6,
  constraint fertigation_config_decision_hour_check check (decision_hour >= 0 and decision_hour <= 23),
  constraint fertigation_config_decision_source_check check (decision_source = any (array['rule', 'rf']))
);

create table if not exists public.fertigation_decisions (
  id uuid primary key default gen_random_uuid(),
  plot_id uuid not null references public.plots (id),
  node_id uuid references public.nodes (id),
  config_id uuid references public.fertigation_config (id),
  model_id uuid references public.model_registries (id),
  decision_timestamp timestamptz not null,
  ec25_uscm double precision,
  ec_adj_uscm double precision,
  theta_pct double precision,
  soil_temperature_c double precision,
  rain_24h_mm double precision,
  rain_forecast_12h_mm double precision,
  days_since_last_dose double precision,
  last_dose_ml double precision,
  last_response_per_ml double precision,
  ec_trend_24h double precision,
  g1_pass boolean not null default false,
  g1_reason text,
  g2_pass boolean not null default false,
  g2_reason text,
  g3_pass boolean,
  g3_reason text,
  r_rf double precision,
  rf_spread double precision,
  r_formula double precision,
  rf_disagree boolean,
  decision_source text not null default 'rule',
  factor double precision,
  v_recommended_ml double precision,
  outcome text not null default 'blocked_g1',
  data_version text,
  model_version text,
  origin text not null default 'real',
  created_at timestamptz not null default now(),
  unique (plot_id, decision_timestamp)
);

create index if not exists fertigation_decisions_plot_ts
  on public.fertigation_decisions (plot_id, decision_timestamp desc);

-- ------------------------------------------------------- kolom yang menyusul

alter table public.fertigation_recommendations
  add column if not exists approval_status text not null default 'pending',
  add column if not exists approved_by uuid,
  add column if not exists approved_at timestamptz,
  add column if not exists approved_volume_ml double precision,
  add column if not exists modification_reason text,
  add column if not exists decision_id uuid references public.fertigation_decisions (id),
  add column if not exists decision_source text,
  add column if not exists r_rf double precision,
  add column if not exists r_formula double precision,
  add column if not exists valid_until timestamptz,
  add column if not exists dosis_dasar_g double precision,
  add column if not exists modulation_factor double precision,
  add column if not exists final_dose_g double precision,
  add column if not exists volume_pump_ml double precision,
  add column if not exists base_dose_source varchar(120),
  add column if not exists nutrient_batch_id uuid references public.nutrient_batches (id),
  add column if not exists target_n_g double precision,
  add column if not exists target_p2o5_g double precision,
  add column if not exists target_k2o_g double precision,
  add column if not exists dispatch_note text;

alter table public.fertigation_recommendations
  drop constraint if exists fertigation_recommendations_approval_status_check;
alter table public.fertigation_recommendations
  add constraint fertigation_recommendations_approval_status_check
  check (approval_status = any (array['pending', 'approved', 'modified', 'rejected', 'expired']));

-- ------------------------------------------------------------- hak akses uji
-- Sama dengan migrasi v16a yang diminta untuk Supabase.

grant select on public.fertigation_config          to smile_ingest;
grant select on public.fertigation_decisions       to smile_ingest;
grant insert on public.fertigation_decisions       to smile_ingest;
grant insert, update on public.fertigation_recommendations to smile_ingest;
grant select on public.nutrient_batches            to smile_ingest;
grant select on public.nutrient_batch_concentration to smile_ingest;
grant select on public.weather_observed_hourly     to smile_ingest;
grant select on public.weather_forecast_snapshots  to smile_ingest;
grant select on public.model_registries            to smile_ingest;

-- Tabel turunan yang dibutuhkan fungsi di atas.
create table if not exists public.calibrated_sensor_raw_readings (
  id bigint generated by default as identity primary key,
  reading_timestamp timestamptz not null,
  soil_moisture_pct double precision,
  soil_temperature_c double precision,
  soil_ec_uscm double precision,
  soil_ph real,
  rainfall_tip_count bigint,
  rainfall_mm double precision,
  quality_flag text,
  node_id uuid,
  plot_id uuid,
  raw_reading_id bigint references public.sensor_raw_readings (id),
  calibrated_at timestamptz default now()
);

create index if not exists calibrated_sensor_raw_readings_window
  on public.calibrated_sensor_raw_readings (plot_id, node_id, reading_timestamp desc);

-- --------------------------------------------------- fungsi yang dipakai mesin
-- Diambil apa adanya dari Supabase (pg_get_functiondef, 30 Nov 2026) supaya
-- tes menguji fungsi yang sama dengan produksi, bukan tiruan.

CREATE OR REPLACE FUNCTION public.fertigation_finite(x double precision)
 RETURNS boolean
 LANGUAGE sql
 IMMUTABLE
AS $function$ SELECT coalesce(x > '-Infinity'::float8 AND x < 'Infinity'::float8,false) $function$;

CREATE OR REPLACE FUNCTION public.fertigation_ec_adj_config(p_config_id uuid, p_at timestamp with time zone)
 RETURNS TABLE(config_id uuid, window_start timestamp with time zone, window_end timestamp with time zone, n_readings integer, ec25_uscm double precision, theta_pct double precision, soil_temperature_c double precision, ec_adj_uscm double precision, theta_valid boolean)
 LANGUAGE sql
 STABLE
 SET search_path TO 'pg_catalog', 'public'
AS $function$
 WITH cfg AS(SELECT * FROM public.fertigation_config WHERE id=p_config_id),
 w AS(SELECT r.*,lag(r.reading_timestamp) OVER(ORDER BY r.reading_timestamp) AS prev
 FROM public.calibrated_sensor_raw_readings r CROSS JOIN cfg
 LEFT JOIN public.sensor_raw_readings raw ON raw.id=r.raw_reading_id
 WHERE r.plot_id=cfg.plot_id AND r.node_id=cfg.node_id
 AND r.reading_timestamp>p_at-make_interval(mins=>cfg.ec_window_min) AND r.reading_timestamp<=p_at
 AND public.fertigation_finite(r.soil_ec_uscm) AND r.soil_ec_uscm>=0
 AND public.fertigation_finite(r.soil_moisture_pct) AND r.soil_moisture_pct BETWEEN cfg.theta_valid_min_pct AND cfg.theta_valid_max_pct
 AND public.fertigation_finite(r.soil_temperature_c)
 AND (cfg.flag_exclude_regex IS NULL OR coalesce(r.quality_flag,'')!~cfg.flag_exclude_regex)
 AND coalesce(r.quality_flag,'') !~* 'unverified|maintenance|sensor_down'
 AND raw.time_status IN('verified','corrected_constant','corrected_linear')
 AND raw.node_id=cfg.node_id AND raw.plot_id=cfg.plot_id AND raw.reading_timestamp=r.reading_timestamp),
 a AS(SELECT count(DISTINCT reading_timestamp)::integer n,min(reading_timestamp) first_t,max(reading_timestamp) last_t,
 max(reading_timestamp-prev) gap,
 percentile_cont(0.5) WITHIN GROUP(ORDER BY soil_ec_uscm) ec,
 percentile_cont(0.5) WITHIN GROUP(ORDER BY soil_moisture_pct) th,avg(soil_temperature_c) temp,
 percentile_cont(0.5) WITHIN GROUP(ORDER BY soil_ec_uscm-cfg.s_ec_per_theta*(soil_moisture_pct-cfg.theta_ref_pct)) adj
 FROM w CROSS JOIN cfg)
 SELECT cfg.id,p_at-make_interval(mins=>cfg.ec_window_min),p_at,a.n,a.ec,a.th,a.temp,a.adj,
 coalesce(a.n>=cfg.sensor_min_readings AND a.first_t<=p_at-make_interval(mins=>cfg.ec_window_min-cfg.sensor_max_gap_min)
 AND a.last_t>=p_at-make_interval(mins=>cfg.sensor_max_gap_min)
 AND a.gap<=make_interval(mins=>cfg.sensor_max_gap_min),false) FROM cfg CROSS JOIN a
$function$;

CREATE OR REPLACE FUNCTION public.fertigation_expire_recommendations()
 RETURNS integer
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO 'pg_catalog', 'public'
AS $function$ DECLARE n integer; BEGIN
 UPDATE public.fertigation_recommendations SET approval_status='expired' WHERE approval_status='pending' AND valid_until<=now();
 GET DIAGNOSTICS n=ROW_COUNT; RETURN n; END $function$;


-- model_registries di stub hanya punya id; mesin membaca versi model aktif.
alter table public.model_registries
  add column if not exists version text,
  add column if not exists is_active boolean not null default false,
  add column if not exists trained_date timestamptz default now();

-- Tabel respons dosis: dibaca dose_history untuk menghitung respons per mL.
create table if not exists public.fertigation_dose_responses (
  id uuid primary key default gen_random_uuid(),
  fertigation_action_id uuid references public.fertigation_actions (id),
  plot_id uuid references public.plots (id),
  node_id uuid references public.nodes (id),
  measured_at timestamptz,
  ec_before_uscm double precision,
  ec_after_uscm double precision,
  delta_ec_adj double precision,
  v_actual_ml double precision,
  readable boolean,
  theta_comparable boolean,
  created_at timestamptz not null default now()
);

grant select on public.fertigation_dose_responses to smile_ingest;

CREATE OR REPLACE FUNCTION public.fertigation_rain_config(p_config uuid, p_at timestamp with time zone, p_forecast boolean)
 RETURNS double precision
 LANGUAGE plpgsql
 STABLE
 SET search_path TO 'pg_catalog', 'public'
AS $function$
DECLARE c public.fertigation_config%ROWTYPE; v double precision; issued timestamptz; n integer;
BEGIN
 SELECT * INTO c FROM public.fertigation_config WHERE id=p_config;
 IF p_forecast THEN
 SELECT max(issued_at) INTO issued FROM public.weather_forecast_snapshots WHERE plot_id=c.plot_id
 AND source=c.weather_source AND model=c.weather_model AND issued_at<=p_at;
 IF issued IS NULL OR issued<p_at-make_interval(hours=>c.forecast_max_age_hours) THEN RETURN NULL; END IF;
 SELECT count(*),sum(precipitation_mm) INTO n,v FROM public.weather_forecast_snapshots
 WHERE plot_id=c.plot_id AND source=c.weather_source AND model=c.weather_model AND issued_at=issued
 AND valid_time IN(SELECT date_trunc('hour',p_at)+i*interval '1 hour' FROM generate_series(1,12)i);
 IF n<>12 OR EXISTS(SELECT 1 FROM public.weather_forecast_snapshots WHERE plot_id=c.plot_id AND source=c.weather_source AND model=c.weather_model AND issued_at=issued
 AND valid_time IN(SELECT date_trunc('hour',p_at)+i*interval '1 hour' FROM generate_series(1,12)i)
 GROUP BY valid_time HAVING count(*)<>1 OR bool_and(public.fertigation_finite(precipitation_mm) AND precipitation_mm>=0) IS NOT TRUE) THEN RETURN NULL; END IF;
 ELSE
 SELECT count(*),sum(precipitation_mm) INTO n,v FROM public.weather_observed_hourly WHERE plot_id=c.plot_id AND source=c.observed_source
 AND time IN(SELECT date_trunc('hour',p_at)-i*interval '1 hour' FROM generate_series(0,23)i);
 IF n<>24 OR EXISTS(SELECT 1 FROM public.weather_observed_hourly WHERE plot_id=c.plot_id AND source=c.observed_source
 AND time IN(SELECT date_trunc('hour',p_at)-i*interval '1 hour' FROM generate_series(0,23)i)
 GROUP BY time HAVING count(*)<>1 OR bool_and(public.fertigation_finite(precipitation_mm) AND precipitation_mm>=0) IS NOT TRUE) THEN RETURN NULL; END IF;
 END IF;
 RETURN v;
END $function$;

grant execute on function public.fertigation_rain_config(uuid, timestamptz, boolean) to smile_ingest;

-- Supabase: fertigation_recommendations.model_id is_nullable = YES.
-- Stub tes membuatnya NOT NULL karena tabel itu awalnya untuk format v8.
alter table public.fertigation_recommendations
  alter column model_id drop not null;

-- ------------------------------------------------------------ tiruan auth.uid
-- Supabase menyediakan auth.uid() dari klaim JWT. Di Postgres lokal tidak ada,
-- jadi dibuat tiruan yang membaca request.jwt.claims seperti yang dipakai
-- set_config di tes. Hanya untuk skema uji.
create schema if not exists auth;
create or replace function auth.uid() returns uuid
language sql stable
as $$
  select nullif(
    coalesce(
      current_setting('request.jwt.claims', true)::jsonb ->> 'sub',
      nullif(current_setting('request.jwt.claim.sub', true), '')
    ), ''
  )::uuid
$$;

grant usage on schema auth to smile_ingest;
grant execute on function auth.uid() to smile_ingest;

CREATE OR REPLACE FUNCTION public.approve_fertigation_recommendation(p_recommendation_id uuid, p_action text, p_volume_ml double precision DEFAULT NULL::double precision, p_reason text DEFAULT NULL::text)
 RETURNS uuid
 LANGUAGE plpgsql
 SECURITY DEFINER
 SET search_path TO 'pg_catalog', 'public'
 SET lock_timeout TO '5s'
 SET statement_timeout TO '20s'
AS $function$
DECLARE
  uid uuid:=auth.uid();
  r public.fertigation_recommendations%ROWTYPE;
  d public.fertigation_decisions%ROWTYPE;
  c public.fertigation_config%ROWTYPE;
  n public.node_actuator_config%ROWTYPE;
  s record;
  vol double precision;
  target double precision;
  ratio double precision;
  dur integer;
  used bigint;
  cmd uuid;
  rain double precision;
  forecast double precision;
BEGIN
  IF uid IS NULL THEN RAISE EXCEPTION 'Harus login' USING ERRCODE='42501'; END IF;
  IF p_action IS NULL OR p_action NOT IN('approve','modify','reject') THEN RAISE EXCEPTION 'Aksi tidak valid'; END IF;
  SELECT * INTO r FROM public.fertigation_recommendations WHERE id=p_recommendation_id FOR UPDATE;
  IF NOT FOUND THEN RAISE EXCEPTION 'Rekomendasi tidak ditemukan'; END IF;
  IF NOT EXISTS(SELECT 1 FROM public.plots WHERE id=r.plot_id AND user_id=uid) THEN RAISE EXCEPTION 'Bukan pemilik petak' USING ERRCODE='42501'; END IF;
  IF r.approval_status<>'pending' OR EXISTS(SELECT 1 FROM public.actuator_commands WHERE fertigation_recommendation_id=r.id) THEN RAISE EXCEPTION 'Sudah diputuskan/terikat command'; END IF;
  IF p_action='reject' THEN UPDATE public.fertigation_recommendations SET approval_status='rejected',approved_by=uid,approved_at=now() WHERE id=r.id; RETURN NULL; END IF;
  SELECT * INTO d FROM public.fertigation_decisions WHERE id=r.decision_id;
  SELECT * INTO c FROM public.fertigation_config WHERE id=d.config_id;
  IF c.id IS NULL OR d.origin<>'real' OR d.node_id IS DISTINCT FROM c.node_id OR d.plot_id IS DISTINCT FROM c.plot_id OR r.plot_id IS DISTINCT FROM c.plot_id
  OR d.decision_timestamp>now() OR c.valid_from>d.decision_timestamp OR d.decision_timestamp<now()-make_interval(hours=>c.recommendation_valid_hours)
  OR r.recommendation_timestamp<d.decision_timestamp OR r.recommendation_timestamp>now()
  OR r.valid_until IS NULL OR r.valid_until<=now() OR r.valid_until>d.decision_timestamp+make_interval(hours=>c.recommendation_valid_hours)
  OR d.g1_pass IS NOT TRUE OR d.g2_pass IS NOT TRUE OR (d.g3_pass IS NOT TRUE AND NOT(c.operation_mode='manual_initial' AND d.outcome='recommend_uncalibrated'))
  OR d.outcome NOT IN('recommend','recommend_uncalibrated') THEN RAISE EXCEPTION 'Keputusan/gate/TTL tidak valid'; END IF;
  IF (c.operation_mode='calibrated' AND d.outcome<>'recommend') OR c.operation_mode NOT IN('calibrated','manual_initial')
  OR NOT public.fertigation_finite(c.ec_base_uscm) OR c.ec_base_uscm<=0
  OR NOT public.fertigation_finite(c.ec_max_factor) OR c.ec_max_factor<=1
  OR NOT c.parameters_approved OR c.rain_observed_max_mm IS NULL OR c.rain_forecast_max_mm IS NULL
  OR NOT public.fertigation_finite(c.v_dasar_ml) OR NOT public.fertigation_finite(c.v_maks_ml)
  OR c.nutrient_batch_id IS NULL OR r.nutrient_batch_id IS DISTINCT FROM c.nutrient_batch_id
  OR NOT EXISTS(SELECT 1 FROM public.nutrient_batches WHERE id=c.nutrient_batch_id AND node_id=c.node_id AND is_active)
  OR NOT EXISTS(SELECT 1 FROM public.nodes WHERE id=c.node_id AND plot_id=c.plot_id AND status::text='active') THEN RAISE EXCEPTION 'Konfigurasi/batch/node belum siap'; END IF;
  SELECT * INTO n FROM public.node_actuator_config WHERE node_id=c.node_id FOR UPDATE;
  IF NOT FOUND OR NOT n.has_fertigation OR NOT public.fertigation_finite(n.dose_flow_ml_per_s) OR n.dose_flow_ml_per_s<=0 THEN RAISE EXCEPTION 'Pompa tidak siap'; END IF;
  SELECT * INTO s FROM public.fertigation_ec_adj_config(c.id,now());
  rain:=public.fertigation_rain_config(c.id,now(),false); forecast:=public.fertigation_rain_config(c.id,now(),true);
  IF s.theta_valid IS NOT TRUE OR rain IS NULL OR forecast IS NULL OR rain>c.rain_observed_max_mm OR forecast>c.rain_forecast_max_mm THEN RAISE EXCEPTION 'Sensor/hujan terkini tidak lolos'; END IF;
  IF d.decision_source IS DISTINCT FROM c.decision_source OR r.decision_source IS DISTINCT FROM d.decision_source THEN RAISE EXCEPTION 'Sumber keputusan tidak cocok'; END IF;
  IF c.operation_mode='manual_initial' THEN
    IF c.decision_source<>'rule' OR d.outcome<>'recommend_uncalibrated' THEN RAISE EXCEPTION 'Mode uji manual eksplisit diperlukan'; END IF;
    target:=least(c.v_dasar_ml,c.v_maks_ml);
  ELSE
    IF NOT public.fertigation_finite(c.k_ec_per_ml) OR c.k_ec_per_ml<=0 THEN RAISE EXCEPTION 'k wajib terkalibrasi'; END IF;
    IF c.decision_source='rf' THEN
      IF r.model_id IS NULL OR d.model_id IS DISTINCT FROM r.model_id
      OR NOT EXISTS(SELECT 1 FROM public.model_registries WHERE id=d.model_id AND is_active)
      OR NOT public.fertigation_finite(d.r_rf) OR NOT public.fertigation_finite(d.rf_spread)
      OR c.rf_spread_max IS NULL OR d.rf_spread<0 OR d.rf_spread>c.rf_spread_max THEN RAISE EXCEPTION 'RF tidak layak'; END IF;
      RAISE EXCEPTION 'RF ditahan sementara: proses readiness baru belum tersedia' USING ERRCODE='55000';
    ELSE ratio:=(c.ec_base_uscm+c.k_ec_per_ml*c.v_dasar_ml-s.ec_adj_uscm)/(c.k_ec_per_ml*c.v_dasar_ml); END IF;
    IF NOT public.fertigation_finite(ratio) OR ratio<c.r_min THEN RAISE EXCEPTION 'Tidak perlu dosis'; END IF;
    target:=least(least(ratio,c.r_max)*c.v_dasar_ml,c.v_maks_ml);
  END IF;
  IF p_action='modify' AND (NOT public.fertigation_finite(p_volume_ml) OR nullif(trim(p_reason),'') IS NULL) THEN RAISE EXCEPTION 'Modifikasi butuh volume dan alasan'; END IF;
  vol:=CASE WHEN p_action='approve' THEN r.volume_pump_ml ELSE p_volume_ml END;
  IF NOT public.fertigation_finite(vol) OR vol<=0 OR vol>least(c.r_max*c.v_dasar_ml,c.v_maks_ml)
  OR (p_action='approve' AND abs(vol-target)>0.000001) THEN RAISE EXCEPTION 'Volume tidak sesuai rumus/batas'; END IF;
  IF c.operation_mode<>'manual_initial' AND s.ec_adj_uscm+c.k_ec_per_ml*vol>c.ec_base_uscm+c.ec_max_factor*c.k_ec_per_ml*c.v_dasar_ml THEN RAISE EXCEPTION 'G3 prediksi EC maksimum'; END IF;
  dur:=floor(vol/n.dose_flow_ml_per_s)::integer;
  IF dur<1 OR dur>n.max_run_s THEN RAISE EXCEPTION 'Durasi tidak aman'; END IF;
  SELECT coalesce(sum(greatest(coalesce(dose_s,0),coalesce(actual_dose_s,0))),0) INTO used FROM public.actuator_commands
  WHERE node_id=c.node_id AND command='fertigate' AND (created_at>=(date_trunc('day',now() AT TIME ZONE 'Asia/Jakarta') AT TIME ZONE 'Asia/Jakarta')
  OR greatest(started_at,finished_at)>=(date_trunc('day',now() AT TIME ZONE 'Asia/Jakarta') AT TIME ZONE 'Asia/Jakarta') OR status IN('pending','sent','running'));
  IF used+dur>n.max_dose_day_s THEN RAISE EXCEPTION 'Kuota harian habis'; END IF;
  IF EXISTS(SELECT 1 FROM public.actuator_commands WHERE node_id=c.node_id AND command='fertigate'
  AND (status IN('pending','sent','running') OR greatest(created_at,started_at,finished_at)+make_interval(secs=>coalesce(dose_s,0)+n.min_gap_s)>now())) THEN RAISE EXCEPTION 'Jeda minimum/busy'; END IF;
  INSERT INTO public.actuator_commands(node_id,plot_id,command,dose_s,trigger,fertigation_recommendation_id,reason,nutrient_batch_id,status,created_by,expires_at)
  VALUES(c.node_id,c.plot_id,'fertigate',dur,'manual',r.id,coalesce(p_reason,'Disetujui petani'),c.nutrient_batch_id,'pending',uid,least(r.valid_until,now()+interval '10 minutes')) RETURNING id INTO cmd;
  UPDATE public.fertigation_recommendations SET approval_status=CASE WHEN p_action='modify' THEN 'modified' ELSE 'approved' END,
  approved_by=uid,approved_at=now(),approved_volume_ml=dur*n.dose_flow_ml_per_s,
  modification_reason=CASE WHEN p_action='modify' THEN p_reason END,dispatch_note=format('Durasi %s s; volume nominal %s mL; permintaan %s mL',dur,dur*n.dose_flow_ml_per_s,vol) WHERE id=r.id;
  RETURN cmd;
END $function$;

grant execute on function public.approve_fertigation_recommendation(uuid, text, double precision, text) to smile_ingest;

-- ---------------------------------------------------------------- hak akses
grant select on public.calibrated_sensor_raw_readings to smile_ingest;
grant execute on function public.fertigation_finite(double precision) to smile_ingest;
grant execute on function public.fertigation_ec_adj_config(uuid, timestamptz) to smile_ingest;
grant execute on function public.fertigation_expire_recommendations() to smile_ingest;
