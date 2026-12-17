import json
import logging
import os
from typing import Any, Dict, Iterable, List, Tuple

import asyncpg

logger = logging.getLogger("netdash.schema")

DYNAMIC_CONFIG_DDL = """
CREATE TABLE IF NOT EXISTS device_registry (
    id         SERIAL PRIMARY KEY,
    ip_address TEXT NOT NULL UNIQUE,
    first_seen TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    last_seen  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE INDEX IF NOT EXISTS idx_device_registry_ip
    ON device_registry (ip_address);

ALTER TABLE device_registry ADD COLUMN IF NOT EXISTS custom_name TEXT;
ALTER TABLE device_registry ADD COLUMN IF NOT EXISTS custom_location TEXT;
ALTER TABLE device_registry ADD COLUMN IF NOT EXISTS custom_device_type TEXT;
ALTER TABLE device_registry ADD COLUMN IF NOT EXISTS notes TEXT;

CREATE TABLE IF NOT EXISTS app_settings (
    key        TEXT PRIMARY KEY,
    value      JSONB NOT NULL DEFAULT '{}'::jsonb,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS snmp_profiles (
    id            SERIAL PRIMARY KEY,
    name          TEXT NOT NULL UNIQUE,
    version       TEXT NOT NULL DEFAULT 'v2c',
    port          INT NOT NULL DEFAULT 161,
    community     TEXT DEFAULT 'public',
    v3_user       TEXT DEFAULT '',
    v3_auth_proto TEXT DEFAULT 'SHA',
    v3_auth_key   TEXT DEFAULT '',
    v3_priv_proto TEXT DEFAULT 'AES',
    v3_priv_key   TEXT DEFAULT '',
    poll_interval INT NOT NULL DEFAULT 60,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS snmp_targets_config (
    id         SERIAL PRIMARY KEY,
    device_ip  TEXT NOT NULL UNIQUE,
    label      TEXT DEFAULT '',
    profile_id INT REFERENCES snmp_profiles(id) ON DELETE SET NULL,
    enabled    BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS icmp_targets_config (
    id                SERIAL PRIMARY KEY,
    device_ip         TEXT NOT NULL UNIQUE,
    label             TEXT DEFAULT '',
    poll_interval     INT NOT NULL DEFAULT 30,
    enabled           BOOLEAN NOT NULL DEFAULT TRUE,
    resolved_hostname TEXT,
    is_reachable      BOOLEAN DEFAULT FALSE,
    last_rtt_ms       DOUBLE PRECISION,
    packet_loss_pct   DOUBLE PRECISION DEFAULT 0,
    status_since      TIMESTAMPTZ,
    last_polled       TIMESTAMPTZ,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS scan_subnets_config (
    id          SERIAL PRIMARY KEY,
    subnet_cidr TEXT NOT NULL UNIQUE,
    label       TEXT DEFAULT '',
    vlan_id     INT,
    enabled     BOOLEAN NOT NULL DEFAULT TRUE,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS unifi_controllers_config (
    id            SERIAL PRIMARY KEY,
    name          TEXT NOT NULL DEFAULT 'UDM Pro',
    host          TEXT NOT NULL UNIQUE,
    api_key       TEXT NOT NULL DEFAULT '',
    site_name     TEXT NOT NULL DEFAULT 'default',
    verify_ssl    BOOLEAN NOT NULL DEFAULT FALSE,
    poll_interval INT NOT NULL DEFAULT 30,
    enabled       BOOLEAN NOT NULL DEFAULT TRUE,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

-- Extend snmp_devices with Vendor MIB matching & hardware telemetry columns
ALTER TABLE snmp_devices ADD COLUMN IF NOT EXISTS vendor_name TEXT;
ALTER TABLE snmp_devices ADD COLUMN IF NOT EXISTS device_category TEXT;
ALTER TABLE snmp_devices ADD COLUMN IF NOT EXISTS matched_mibs JSONB DEFAULT '[]'::jsonb;
ALTER TABLE snmp_devices ADD COLUMN IF NOT EXISTS hardware_model TEXT;
ALTER TABLE snmp_devices ADD COLUMN IF NOT EXISTS serial_number TEXT;
ALTER TABLE snmp_devices ADD COLUMN IF NOT EXISTS firmware_version TEXT;
ALTER TABLE snmp_devices ADD COLUMN IF NOT EXISTS sys_contact TEXT;
ALTER TABLE snmp_devices ADD COLUMN IF NOT EXISTS temp_celsius DOUBLE PRECISION;
ALTER TABLE snmp_devices ADD COLUMN IF NOT EXISTS extended_metrics JSONB DEFAULT '{}'::jsonb;
ALTER TABLE snmp_devices ADD COLUMN IF NOT EXISTS mac_address TEXT;
ALTER TABLE snmp_devices ADD COLUMN IF NOT EXISTS subnet_cidr TEXT;
ALTER TABLE snmp_devices ADD COLUMN IF NOT EXISTS first_polled TIMESTAMPTZ DEFAULT NOW();

-- Extend unifi_devices with serial_number & lan_ip for accurate L3 correlation
ALTER TABLE unifi_devices ADD COLUMN IF NOT EXISTS serial_number TEXT;
ALTER TABLE unifi_devices ADD COLUMN IF NOT EXISTS lan_ip TEXT;

CREATE TABLE IF NOT EXISTS unifi_dpi_applications (
    site_name     TEXT NOT NULL DEFAULT 'default',
    app_key       TEXT NOT NULL,
    app_id        INT,
    cat_id        INT,
    app_name      TEXT NOT NULL,
    category_name TEXT NOT NULL DEFAULT 'Other',
    rx_bytes      BIGINT NOT NULL DEFAULT 0,
    tx_bytes      BIGINT NOT NULL DEFAULT 0,
    total_bytes   BIGINT NOT NULL DEFAULT 0,
    known_clients INT NOT NULL DEFAULT 0,
    source        TEXT NOT NULL DEFAULT 'sitedpi',
    last_seen     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (site_name, app_key)
);

CREATE INDEX IF NOT EXISTS idx_unifi_dpi_apps_total
    ON unifi_dpi_applications (total_bytes DESC);

CREATE TABLE IF NOT EXISTS custom_mibs (
    id             SERIAL PRIMARY KEY,
    module_name    TEXT NOT NULL UNIQUE,
    filename       TEXT NOT NULL,
    organization   TEXT DEFAULT '',
    description    TEXT DEFAULT '',
    enterprise_pen TEXT DEFAULT '',
    object_count   INT DEFAULT 0,
    objects        JSONB DEFAULT '[]'::jsonb,
    uploaded_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS snmp_poll_metrics (
    time                 TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    device_ip            TEXT NOT NULL,
    success              BOOLEAN NOT NULL DEFAULT TRUE,
    poll_duration_ms     DOUBLE PRECISION NOT NULL DEFAULT 0,
    oid_walks            INT NOT NULL DEFAULT 0,
    oids_collected       INT NOT NULL DEFAULT 0,
    interfaces_ingested  INT NOT NULL DEFAULT 0,
    responding_mib_count INT NOT NULL DEFAULT 0,
    snmp_version         TEXT DEFAULT 'v2c',
    error_message        TEXT DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_snmp_poll_metrics_time
    ON snmp_poll_metrics (time DESC);
CREATE INDEX IF NOT EXISTS idx_snmp_poll_metrics_dev_time
    ON snmp_poll_metrics (device_ip, time DESC);

CREATE TABLE IF NOT EXISTS ups_metrics_raw (
    time                  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    device_ip             TEXT NOT NULL,
    battery_charge_pct    DOUBLE PRECISION,
    output_load_pct       DOUBLE PRECISION,
    runtime_remaining_sec INT,
    input_voltage_v       DOUBLE PRECISION,
    output_voltage_v      DOUBLE PRECISION,
    output_watts          DOUBLE PRECISION,
    battery_temp_c        DOUBLE PRECISION,
    output_status         TEXT DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_ups_metrics_raw_dev_time
    ON ups_metrics_raw (device_ip, time DESC);

CREATE TABLE IF NOT EXISTS wireless_metrics_raw (
    time                  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    device_ip             TEXT NOT NULL,
    total_clients         INT,
    avg_channel_util_pct  DOUBLE PRECISION,
    max_channel_util_pct  DOUBLE PRECISION,
    avg_self_rx_pct       DOUBLE PRECISION,
    avg_self_tx_pct       DOUBLE PRECISION,
    avg_interference_pct  DOUBLE PRECISION,
    avg_noise_floor_dbm   DOUBLE PRECISION,
    avg_ccq_pct           DOUBLE PRECISION,
    avg_signal_dbm        DOUBLE PRECISION,
    rx_bps                DOUBLE PRECISION,
    tx_bps                DOUBLE PRECISION
);

CREATE INDEX IF NOT EXISTS idx_wireless_metrics_raw_dev_time
    ON wireless_metrics_raw (device_ip, time DESC);

CREATE TABLE IF NOT EXISTS device_system_metrics_raw (
    time                TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    device_ip           TEXT NOT NULL,
    cpu_usage_pct       DOUBLE PRECISION,
    mem_usage_pct       DOUBLE PRECISION,
    mem_used_bytes      BIGINT,
    mem_total_bytes     BIGINT,
    storage_usage_pct   DOUBLE PRECISION,
    storage_used_bytes  BIGINT,
    storage_total_bytes BIGINT,
    temp_celsius        DOUBLE PRECISION,
    load_1m             DOUBLE PRECISION,
    volume_metrics      JSONB DEFAULT '[]'::jsonb,
    cpu_core_metrics    JSONB DEFAULT '[]'::jsonb
);

ALTER TABLE device_system_metrics_raw
    ADD COLUMN IF NOT EXISTS cpu_core_metrics JSONB DEFAULT '[]'::jsonb;

CREATE INDEX IF NOT EXISTS idx_device_system_metrics_dev_time
    ON device_system_metrics_raw (device_ip, time DESC);

CREATE TABLE IF NOT EXISTS icmp_metrics_raw (
    time            TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    device_ip       TEXT NOT NULL,
    is_reachable    BOOLEAN NOT NULL DEFAULT FALSE,
    rtt_ms          DOUBLE PRECISION,
    packet_loss_pct DOUBLE PRECISION NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_icmp_metrics_raw_dev_time
    ON icmp_metrics_raw (device_ip, time DESC);

-- Extend snmp_metrics_raw with per-port packet counters, PPS rates, and error/discard deltas
ALTER TABLE snmp_metrics_raw ADD COLUMN IF NOT EXISTS in_ucast_pkts BIGINT DEFAULT 0;
ALTER TABLE snmp_metrics_raw ADD COLUMN IF NOT EXISTS out_ucast_pkts BIGINT DEFAULT 0;
ALTER TABLE snmp_metrics_raw ADD COLUMN IF NOT EXISTS in_non_ucast_pkts BIGINT DEFAULT 0;
ALTER TABLE snmp_metrics_raw ADD COLUMN IF NOT EXISTS out_non_ucast_pkts BIGINT DEFAULT 0;
ALTER TABLE snmp_metrics_raw ADD COLUMN IF NOT EXISTS in_pps DOUBLE PRECISION DEFAULT 0;
ALTER TABLE snmp_metrics_raw ADD COLUMN IF NOT EXISTS out_pps DOUBLE PRECISION DEFAULT 0;
ALTER TABLE snmp_metrics_raw ADD COLUMN IF NOT EXISTS in_errors_delta BIGINT DEFAULT 0;
ALTER TABLE snmp_metrics_raw ADD COLUMN IF NOT EXISTS out_errors_delta BIGINT DEFAULT 0;
ALTER TABLE snmp_metrics_raw ADD COLUMN IF NOT EXISTS in_discards_delta BIGINT DEFAULT 0;
ALTER TABLE snmp_metrics_raw ADD COLUMN IF NOT EXISTS out_discards_delta BIGINT DEFAULT 0;
"""


_DEVICE_ID_LOCK_KEY = 7842101


def _compute_compacted_id_updates(rows: List[Tuple[int, str]]) -> List[Tuple[int, int]]:
    """Returns (old_id, new_id) pairs to compact jumped device_registry IDs without shifting earlier IDs."""
    updates: List[Tuple[int, int]] = []
    expected = 0
    for row_id, _ip in rows:
        expected += 1
        if int(row_id) > expected:
            updates.append((int(row_id), expected))
    return updates


async def ensure_device_ids(
    conn: asyncpg.Connection,
    ips: Iterable[str],
    touch_last_seen: bool = False,
) -> Dict[str, int]:
    """Ensures every IP has a persistent, sequential (+1) ID in device_registry and returns {ip: id}."""
    cleaned: List[str] = []
    seen: set = set()
    for raw in ips:
        ip_str = str(raw or "").strip()
        if not ip_str or ip_str in seen:
            continue
        seen.add(ip_str)
        cleaned.append(ip_str)

    if not cleaned:
        return {}

    rows = await conn.fetch(
        "SELECT id, ip_address FROM device_registry WHERE ip_address = ANY($1::text[])",
        cleaned,
    )
    id_map: Dict[str, int] = {str(r["ip_address"]): int(r["id"]) for r in rows}

    if touch_last_seen:
        existing_ips = [ip for ip in cleaned if ip in id_map]
        if existing_ips:
            await conn.execute(
                "UPDATE device_registry SET last_seen = NOW() WHERE ip_address = ANY($1::text[])",
                existing_ips,
            )

    missing = [ip for ip in cleaned if ip not in id_map]
    if missing:
        async with conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock($1)", _DEVICE_ID_LOCK_KEY)
            recheck_rows = await conn.fetch(
                "SELECT id, ip_address FROM device_registry WHERE ip_address = ANY($1::text[])",
                missing,
            )
            for r in recheck_rows:
                id_map[str(r["ip_address"])] = int(r["id"])

            still_missing = [ip for ip in missing if ip not in id_map]
            if still_missing:
                next_id = int(
                    await conn.fetchval(
                        "SELECT COALESCE(MAX(id), 0) FROM device_registry"
                    )
                    or 0
                )
                for ip_str in still_missing:
                    next_id += 1
                    await conn.execute(
                        """
                        INSERT INTO device_registry (id, ip_address, first_seen, last_seen)
                        VALUES ($1, $2, NOW(), NOW())
                        ON CONFLICT (ip_address) DO NOTHING
                        """,
                        next_id,
                        ip_str,
                    )
                    id_map[ip_str] = next_id

                await conn.execute(
                    """
                    SELECT setval(
                        pg_get_serial_sequence('device_registry', 'id'),
                        COALESCE((SELECT MAX(id) FROM device_registry), 1),
                        (SELECT COUNT(*) > 0 FROM device_registry)
                    )
                    """
                )

    return id_map


async def backfill_device_registry(conn: asyncpg.Connection) -> None:
    """Backfills device_registry with any unregistered devices in stable sequential order."""
    try:
        missing_rows = await conn.fetch(
            """
            WITH all_ips AS (
                SELECT host(ip_address) AS ip, COALESCE(first_seen, NOW()) AS fs
                FROM discovered_hosts
                UNION ALL
                SELECT device_ip AS ip, COALESCE(created_at, NOW()) AS fs
                FROM snmp_targets_config
                WHERE device_ip IS NOT NULL AND device_ip != ''
                UNION ALL
                SELECT device_ip AS ip, COALESCE(created_at, NOW()) AS fs
                FROM icmp_targets_config
                WHERE device_ip IS NOT NULL AND device_ip != ''
                UNION ALL
                SELECT device_ip AS ip, COALESCE(first_polled, last_polled, NOW()) AS fs
                FROM snmp_devices
                WHERE device_ip IS NOT NULL AND device_ip != ''
                UNION ALL
                SELECT lan_ip AS ip, COALESCE(last_seen, NOW()) AS fs
                FROM unifi_devices
                WHERE lan_ip IS NOT NULL AND lan_ip != ''
                UNION ALL
                SELECT ip_address AS ip, COALESCE(last_seen, NOW()) AS fs
                FROM unifi_devices
                WHERE ip_address IS NOT NULL AND ip_address != ''
                UNION ALL
                SELECT ip_address AS ip, COALESCE(last_seen, NOW()) AS fs
                FROM unifi_clients
                WHERE ip_address IS NOT NULL AND ip_address != ''
            )
            SELECT TRIM(a.ip) AS ip
            FROM all_ips a
            WHERE a.ip IS NOT NULL
              AND TRIM(a.ip) != ''
              AND NOT EXISTS (
                  SELECT 1 FROM device_registry d WHERE d.ip_address = TRIM(a.ip)
              )
            GROUP BY TRIM(a.ip)
            ORDER BY MIN(a.fs) ASC, TRIM(a.ip) ASC
            """
        )
        if missing_rows:
            await ensure_device_ids(
                conn,
                [str(r["ip"]) for r in missing_rows if r["ip"]],
                touch_last_seen=False,
            )
    except Exception as exc:
        logger.warning("device_registry backfill skipped: %s", exc)


async def repair_jumped_device_ids(conn: asyncpg.Connection) -> None:
    """Compacts any sequence-jumped gaps in device_registry once and resyncs sequence."""
    try:
        marker = await conn.fetchval(
            "SELECT 1 FROM app_settings WHERE key = 'device_id_gap_repair_v1'"
        )
        if marker:
            return
        async with conn.transaction():
            await conn.execute("SELECT pg_advisory_xact_lock($1)", _DEVICE_ID_LOCK_KEY)
            marker2 = await conn.fetchval(
                "SELECT 1 FROM app_settings WHERE key = 'device_id_gap_repair_v1'"
            )
            if marker2:
                return
            rows = await conn.fetch(
                "SELECT id, ip_address FROM device_registry ORDER BY id ASC"
            )
            updates = _compute_compacted_id_updates(
                [(int(r["id"]), str(r["ip_address"])) for r in rows]
            )
            for old_id, new_id in updates:
                await conn.execute(
                    "UPDATE device_registry SET id = $1 WHERE id = $2",
                    new_id,
                    old_id,
                )
            await conn.execute(
                """
                SELECT setval(
                    pg_get_serial_sequence('device_registry', 'id'),
                    COALESCE((SELECT MAX(id) FROM device_registry), 1),
                    (SELECT COUNT(*) > 0 FROM device_registry)
                )
                """
            )
            await conn.execute(
                """
                INSERT INTO app_settings (key, value)
                VALUES ('device_id_gap_repair_v1', $1::jsonb)
                ON CONFLICT (key) DO NOTHING
                """,
                json.dumps({"repaired_count": len(updates)}),
            )
            if updates:
                logger.info(
                    "Compacted %d jumped device_registry ID(s) sequentially.",
                    len(updates),
                )
    except Exception as exc:
        logger.warning("device_registry ID compaction skipped: %s", exc)


async def ensure_dynamic_config_tables(
    pool: asyncpg.Pool,
    run_maintenance: bool = True,
) -> None:
    """Ensures dynamic configuration tables and default settings exist."""
    ddl_lock_id = 8419200
    async with pool.acquire() as conn:
        await conn.execute("SELECT pg_advisory_lock($1)", ddl_lock_id)
        try:
            await conn.execute(DYNAMIC_CONFIG_DDL)
            await backfill_device_registry(conn)
            await repair_jumped_device_ids(conn)

            for tbl, ret_days in (
                ("snmp_poll_metrics", 30),
                ("ups_metrics_raw", 180),
                ("wireless_metrics_raw", 180),
                ("device_system_metrics_raw", 180),
                ("icmp_metrics_raw", 90),
            ):
                try:
                    await conn.execute(
                        f"SELECT create_hypertable('{tbl}', 'time', chunk_time_interval => INTERVAL '1 day', if_not_exists => TRUE)"
                    )
                except Exception as exc:
                    logger.debug("create_hypertable(%s) note: %s", tbl, exc)
                try:
                    await conn.execute(
                        f"SELECT add_retention_policy('{tbl}', INTERVAL '{ret_days} days', if_not_exists => TRUE)"
                    )
                except Exception as exc:
                    logger.debug("add_retention_policy(%s) note: %s", tbl, exc)

            # Clean up stale IF-MIB-only wireless_telemetry entries lacking radios/vaps/stations
            try:
                await conn.execute(
                    """
                    UPDATE snmp_devices
                    SET extended_metrics = extended_metrics - 'wireless_telemetry'
                    WHERE extended_metrics ? 'wireless_telemetry'
                      AND jsonb_array_length(COALESCE(extended_metrics->'wireless_telemetry'->'radios', '[]'::jsonb)) = 0
                      AND jsonb_array_length(COALESCE(extended_metrics->'wireless_telemetry'->'vaps', '[]'::jsonb)) = 0
                      AND jsonb_array_length(COALESCE(extended_metrics->'wireless_telemetry'->'stations', '[]'::jsonb)) = 0
                    """
                )
            except Exception as exc:
                logger.debug("stale wireless_telemetry cleanup skipped: %s", exc)

            await conn.execute(
                """
                INSERT INTO app_settings (key, value)
                VALUES ('onboarding', $1::jsonb)
                ON CONFLICT (key) DO NOTHING
                """,
                json.dumps({"completed": False, "skipped": False}),
            )

            await conn.execute(
                """
                INSERT INTO app_settings (key, value)
                VALUES ('isp_settings', $1::jsonb)
                ON CONFLICT (key) DO NOTHING
                """,
                json.dumps({"isp_name": "", "download_mbps": 1000, "upload_mbps": 1000}),
            )

            count = await conn.fetchval("SELECT COUNT(*) FROM snmp_profiles")
            if not count:
                await conn.execute(
                    """
                    INSERT INTO snmp_profiles (name, version, port, community, poll_interval)
                    VALUES ('Default v2c (public)', 'v2c', 161, 'public', 60)
                    ON CONFLICT (name) DO NOTHING
                    """
                )

            env_unifi_host = (os.getenv("UNIFI_HOST") or "").strip()
            env_unifi_key = (os.getenv("UNIFI_API_KEY") or "").strip()
            if (
                env_unifi_host
                and env_unifi_key
                and not env_unifi_key.startswith("your_")
            ):
                ctrl_count = await conn.fetchval(
                    "SELECT COUNT(*) FROM unifi_controllers_config"
                )
                if not ctrl_count:
                    env_unifi_site = (os.getenv("UNIFI_SITE") or "default").strip() or "default"
                    env_verify_ssl = (
                        (os.getenv("UNIFI_VERIFY_SSL") or "false").strip().lower()
                        in ("1", "true", "yes", "on")
                    )
                    try:
                        env_poll_sec = max(
                            10, int(os.getenv("UNIFI_POLL_INTERVAL", "30") or 30)
                        )
                    except (TypeError, ValueError):
                        env_poll_sec = 30
                    await conn.execute(
                        """
                        INSERT INTO unifi_controllers_config (
                            name, host, api_key, site_name, verify_ssl, poll_interval, enabled
                        ) VALUES ($1, $2, $3, $4, $5, $6, TRUE)
                        ON CONFLICT (host) DO NOTHING
                        """,
                        "UDM Pro",
                        env_unifi_host,
                        env_unifi_key,
                        env_unifi_site,
                        env_verify_ssl,
                        env_poll_sec,
                    )
        finally:
            try:
                await conn.execute("SELECT pg_advisory_unlock($1)", ddl_lock_id)
            except Exception:
                pass

    if run_maintenance:
        await run_startup_maintenance(pool)


async def run_startup_maintenance(pool: asyncpg.Pool) -> None:
    """Runs deferred startup cleanup and continuous aggregate verification in background."""
    try:
        await repair_implausible_snmp_spikes(pool)
    except Exception as exc:
        logger.warning("Background SNMP spike repair error: %s", exc)
    try:
        await ensure_continuous_aggregates_realtime(pool)
    except Exception as exc:
        logger.warning("Background continuous aggregate check error: %s", exc)


async def repair_implausible_snmp_spikes(
    pool: asyncpg.Pool, force_refresh: bool = False
) -> Dict[str, Any]:
    """Zeros out historical SNMP counter-drop/zero-baseline/rate-mismatch spike artifacts across all devices."""
    updated_rows = 0
    repaired_by_device: Dict[str, int] = {}
    lock_id = 8419202
    try:
        async with pool.acquire() as conn:
            marker_exists = bool(
                await conn.fetchval(
                    "SELECT 1 FROM app_settings WHERE key = 'snmp_spike_cleanup_v2'"
                )
            )
            if marker_exists and not force_refresh:
                return {"repaired_rows": 0, "repaired_devices": {}}

            acquired = bool(await conn.fetchval("SELECT pg_try_advisory_lock($1)", lock_id))
            if not acquired:
                return {"repaired_rows": 0, "repaired_devices": {}}
            try:
                marker_exists = bool(
                    await conn.fetchval(
                        "SELECT 1 FROM app_settings WHERE key = 'snmp_spike_cleanup_v2'"
                    )
                )
                if marker_exists and not force_refresh:
                    return {"repaired_rows": 0, "repaired_devices": {}}

                repaired_rows = await conn.fetch(
                    """
                    WITH if_caps AS (
                        SELECT device_ip,
                               if_index,
                               COALESCE(MAX(NULLIF(if_speed_bps, 0)), 0) AS known_if_speed
                        FROM snmp_metrics_raw
                        WHERE time > NOW() - INTERVAL '7 days'
                        GROUP BY device_ip, if_index
                    ),
                    dev_caps AS (
                        SELECT m.device_ip,
                               COALESCE(MAX(NULLIF(m.if_speed_bps, 0)), 0) AS known_dev_speed,
                               COALESCE(
                                   BOOL_OR(
                                       d.device_category ILIKE '%ups%'
                                       OR d.device_category ILIKE '%printer%'
                                       OR (d.extended_metrics ? 'ups_telemetry')
                                   ),
                                   FALSE
                               ) AS is_low_bw
                        FROM snmp_metrics_raw m
                        LEFT JOIN snmp_devices d ON d.device_ip = m.device_ip
                        WHERE m.time > NOW() - INTERVAL '7 days'
                        GROUP BY m.device_ip
                    ),
                    windowed AS (
                        SELECT time,
                               device_ip,
                               if_index,
                               if_speed_bps,
                               in_octets,
                               out_octets,
                               in_bps,
                               out_bps,
                               sys_uptime,
                               LAG(time) OVER (PARTITION BY device_ip, if_index ORDER BY time ASC) AS prev_time,
                               LAG(time, 2) OVER (PARTITION BY device_ip, if_index ORDER BY time ASC) AS prev2_time,
                               LAG(in_octets) OVER (PARTITION BY device_ip, if_index ORDER BY time ASC) AS prev_in_oct,
                               LAG(in_octets, 2) OVER (PARTITION BY device_ip, if_index ORDER BY time ASC) AS prev2_in_oct,
                               LAG(out_octets) OVER (PARTITION BY device_ip, if_index ORDER BY time ASC) AS prev_out_oct,
                               LAG(out_octets, 2) OVER (PARTITION BY device_ip, if_index ORDER BY time ASC) AS prev2_out_oct,
                               LAG(sys_uptime) OVER (PARTITION BY device_ip, if_index ORDER BY time ASC) AS prev_uptime,
                               MAX(in_octets) OVER (
                                   PARTITION BY device_ip, if_index
                                   ORDER BY time ASC
                                   ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING
                               ) AS prior_max_in_oct,
                               MAX(out_octets) OVER (
                                   PARTITION BY device_ip, if_index
                                   ORDER BY time ASC
                                   ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING
                               ) AS prior_max_out_oct
                        FROM snmp_metrics_raw
                        WHERE time > NOW() - INTERVAL '7 days'
                    ),
                    scored AS (
                        SELECT r.*,
                               CASE
                                   WHEN COALESCE(NULLIF(r.if_speed_bps, 0), NULLIF(ic.known_if_speed, 0), NULLIF(dc.known_dev_speed, 0), 0) > 0
                                       THEN LEAST(
                                           COALESCE(NULLIF(r.if_speed_bps, 0), NULLIF(ic.known_if_speed, 0), NULLIF(dc.known_dev_speed, 0), 0)::double precision * 1.15,
                                           40000000000.0
                                       )
                                   WHEN dc.is_low_bw THEN 115000000.0
                                   ELSE 10000000000.0
                               END AS row_cap_bps,
                               COALESCE(EXTRACT(EPOCH FROM (r.time - r.prev_time)), 0.0) AS dt_sec,
                               COALESCE(EXTRACT(EPOCH FROM (r.time - r.prev2_time)), 0.0) AS dt2_sec
                        FROM windowed r
                        JOIN if_caps ic ON ic.device_ip = r.device_ip AND ic.if_index = r.if_index
                        JOIN dev_caps dc ON dc.device_ip = r.device_ip
                        WHERE r.time > NOW() - INTERVAL '6 days'
                    ),
                    flagged AS (
                        SELECT s.time,
                               s.device_ip,
                               s.if_index,
                               (
                                   s.in_bps > s.row_cap_bps
                                   OR (s.prev_in_oct IS NULL AND s.in_bps > 0)
                                   OR (s.prev_in_oct = 0 AND s.in_bps > 0 AND (COALESCE(s.prior_max_in_oct, 0) > 0 OR s.in_bps > 5000000.0))
                                   OR (s.prev_in_oct IS NOT NULL AND s.in_octets <= s.prev_in_oct AND s.in_bps > 0)
                                   OR (COALESCE(s.prev_uptime, 0) > 0 AND COALESCE(s.sys_uptime, 0) > 0 AND s.sys_uptime < s.prev_uptime AND s.in_bps > 0)
                                   OR (
                                       s.dt_sec >= 5.0
                                       AND s.prev_in_oct > 0
                                       AND s.in_octets > s.prev_in_oct
                                       AND s.in_bps > 1000000.0
                                       AND s.in_bps > GREATEST(
                                           ((s.in_octets::double precision - s.prev_in_oct::double precision) * 8.0 / GREATEST(s.dt_sec, 5.0)) * 3.0,
                                           1000000.0
                                       )
                                   )
                                   OR (
                                       s.dt_sec > 0.0
                                       AND s.dt_sec < 5.0
                                       AND s.prev2_time IS NOT NULL
                                       AND s.dt2_sec >= 5.0
                                       AND s.prev2_in_oct > 0
                                       AND s.in_octets >= s.prev2_in_oct
                                       AND s.in_bps > 10000000.0
                                       AND s.in_bps > GREATEST(
                                           ((s.in_octets::double precision - s.prev2_in_oct::double precision) * 8.0 / GREATEST(s.dt2_sec, 5.0)) * 4.0,
                                           1000000.0
                                       )
                                   )
                               ) AS bad_in,
                               (
                                   s.out_bps > s.row_cap_bps
                                   OR (s.prev_out_oct IS NULL AND s.out_bps > 0)
                                   OR (s.prev_out_oct = 0 AND s.out_bps > 0 AND (COALESCE(s.prior_max_out_oct, 0) > 0 OR s.out_bps > 5000000.0))
                                   OR (s.prev_out_oct IS NOT NULL AND s.out_octets <= s.prev_out_oct AND s.out_bps > 0)
                                   OR (COALESCE(s.prev_uptime, 0) > 0 AND COALESCE(s.sys_uptime, 0) > 0 AND s.sys_uptime < s.prev_uptime AND s.out_bps > 0)
                                   OR (
                                       s.dt_sec >= 5.0
                                       AND s.prev_out_oct > 0
                                       AND s.out_octets > s.prev_out_oct
                                       AND s.out_bps > 1000000.0
                                       AND s.out_bps > GREATEST(
                                           ((s.out_octets::double precision - s.prev_out_oct::double precision) * 8.0 / GREATEST(s.dt_sec, 5.0)) * 3.0,
                                           1000000.0
                                       )
                                   )
                                   OR (
                                       s.dt_sec > 0.0
                                       AND s.dt_sec < 5.0
                                       AND s.prev2_time IS NOT NULL
                                       AND s.dt2_sec >= 5.0
                                       AND s.prev2_out_oct > 0
                                       AND s.out_octets >= s.prev2_out_oct
                                       AND s.out_bps > 10000000.0
                                       AND s.out_bps > GREATEST(
                                           ((s.out_octets::double precision - s.prev2_out_oct::double precision) * 8.0 / GREATEST(s.dt2_sec, 5.0)) * 4.0,
                                           1000000.0
                                       )
                                   )
                               ) AS bad_out
                        FROM scored s
                    )
                    UPDATE snmp_metrics_raw t
                    SET in_bps = CASE WHEN f.bad_in THEN 0 ELSE t.in_bps END,
                        out_bps = CASE WHEN f.bad_out THEN 0 ELSE t.out_bps END
                    FROM flagged f
                    WHERE t.time = f.time
                      AND t.device_ip = f.device_ip
                      AND t.if_index = f.if_index
                      AND (f.bad_in OR f.bad_out)
                    RETURNING t.device_ip
                    """
                )
                for row in repaired_rows:
                    dip = str(row["device_ip"])
                    repaired_by_device[dip] = repaired_by_device.get(dip, 0) + 1
                updated_rows = len(repaired_rows)

                if updated_rows > 0:
                    logger.info(
                        "Repaired %d implausible SNMP spike row(s) across %d device(s): %s",
                        updated_rows,
                        len(repaired_by_device),
                        repaired_by_device,
                    )

                if updated_rows > 0 or not marker_exists or force_refresh:
                    for view_name in ("snmp_metrics_hourly", "snmp_metrics_daily"):
                        try:
                            await conn.execute(
                                f"CALL refresh_continuous_aggregate('{view_name}', NOW() - INTERVAL '7 days', NOW())"
                            )
                        except Exception as exc:
                            logger.debug("Skipping refresh of %s during spike cleanup: %s", view_name, exc)

                    await conn.execute(
                        """
                        INSERT INTO app_settings (key, value)
                        VALUES ('snmp_spike_cleanup_v2', $1::jsonb)
                        ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = NOW()
                        """,
                        json.dumps({"repaired_rows": updated_rows, "repaired_devices": repaired_by_device}),
                    )
            finally:
                try:
                    await conn.execute("SELECT pg_advisory_unlock($1)", lock_id)
                except Exception:
                    pass
    except Exception as exc:
        logger.warning("SNMP spike cleanup skipped: %s", exc)
    return {"repaired_rows": updated_rows, "repaired_devices": repaired_by_device}


async def ensure_continuous_aggregates_realtime(pool: asyncpg.Pool) -> None:
    """Enables real-time aggregation and valid refresh windows for SNMP continuous aggregates."""
    lock_id = 8419201
    try:
        async with pool.acquire() as conn:
            acquired = bool(await conn.fetchval("SELECT pg_try_advisory_lock($1)", lock_id))
            if not acquired:
                return
            try:
                for view_name in ("snmp_metrics_hourly", "snmp_metrics_daily"):
                    try:
                        await conn.execute(
                            f"ALTER MATERIALIZED VIEW {view_name} SET (timescaledb.materialized_only = false)"
                        )
                    except Exception as exc:
                        logger.debug("Skipping materialized_only update for %s: %s", view_name, exc)

                policy_done = bool(
                    await conn.fetchval("SELECT 1 FROM app_settings WHERE key = 'cagg_policy_v2'")
                )
                if policy_done:
                    return

                view_specs = (
                    ("snmp_metrics_hourly", "7 days", "1 hour", "15 minutes"),
                    ("snmp_metrics_daily", "30 days", "1 day", "1 hour"),
                )
                for view_name, start_off, end_off, sched in view_specs:
                    try:
                        await conn.execute(
                            f"SELECT remove_continuous_aggregate_policy('{view_name}', if_exists => TRUE)"
                        )
                    except Exception as exc:
                        logger.debug("Skipping remove policy for %s: %s", view_name, exc)
                    try:
                        await conn.execute(
                            f"""
                            SELECT add_continuous_aggregate_policy(
                                '{view_name}',
                                start_offset => INTERVAL '{start_off}',
                                end_offset   => INTERVAL '{end_off}',
                                schedule_interval => INTERVAL '{sched}',
                                if_not_exists => TRUE
                            )
                            """
                        )
                    except Exception as exc:
                        logger.warning("Could not update policy for %s: %s", view_name, exc)
                    try:
                        await conn.execute(
                            f"CALL refresh_continuous_aggregate('{view_name}', NOW() - INTERVAL '30 days', NOW() - INTERVAL '{end_off}')"
                        )
                    except Exception as exc:
                        logger.warning("Could not refresh continuous aggregate %s: %s", view_name, exc)

                await conn.execute(
                    """
                    INSERT INTO app_settings (key, value)
                    VALUES ('cagg_policy_v2', '{"realtime": true, "hourly_end_offset": "1 hour", "daily_end_offset": "1 day"}'::jsonb)
                    ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = NOW()
                    """
                )
            finally:
                try:
                    await conn.execute("SELECT pg_advisory_unlock($1)", lock_id)
                except Exception:
                    pass
    except Exception as exc:
        logger.warning("Continuous aggregate setup skipped: %s", exc)
