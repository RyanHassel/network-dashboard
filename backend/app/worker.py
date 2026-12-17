import asyncio
import importlib.metadata
import json
import logging
import os
import platform
import re
import signal
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Set, Tuple

import asyncpg
import httpx
import redis.asyncio as aioredis

from app.db_schema import ensure_dynamic_config_tables, run_startup_maintenance
from app.icmp_poller import ICMPPoller, ping_once
from app.scanner import SubnetScanner
from app.snmp_poller import SNMPPoller
from app.unifi import UniFiCollector

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger("netdash.worker")

DATABASE_URL = os.getenv(
    "DATABASE_URL",
    "postgresql://netdash:changeme_strong_db_password@timescaledb:5432/netdash",
)
REDIS_URL = os.getenv("REDIS_URL", "redis://redis:6379/0")

UNIFI_POLL_INTERVAL = max(10, int(os.getenv("UNIFI_POLL_INTERVAL", "30") or 30))
SNMP_POLL_INTERVAL = max(15, int(os.getenv("SNMP_POLL_INTERVAL", "60") or 60))
ICMP_POLL_INTERVAL = max(10, int(os.getenv("ICMP_POLL_INTERVAL", "30") or 30))
SUBNET_SCAN_MINUTES = max(1, int(os.getenv("SUBNET_SCAN_MINUTES", "15") or 15))
LIVE_TRAFFIC_INTERVAL = max(0.5, min(10.0, float(os.getenv("LIVE_TRAFFIC_INTERVAL", "1") or 1)))


def _pkg_version(name: str, default: str = "unknown") -> str:
    try:
        return importlib.metadata.version(name)
    except Exception:
        return default


async def _detect_nmap_version() -> str:
    try:
        proc = await asyncio.create_subprocess_exec(
            "nmap",
            "--version",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=5.0)
        first_line = out.decode("utf-8", errors="ignore").splitlines()[0]
        match = re.search(r"(\d+\.\d+(?:\.\d+)?)", first_line)
        return match.group(1) if match else first_line.strip()
    except Exception:
        return "unknown"


async def publish_event(redis_client: aioredis.Redis, event_type: str, data: object) -> None:
    payload = json.dumps(
        {
            "type": event_type,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "data": data,
        }
    )
    try:
        await redis_client.publish("netdash:live", payload)
    except Exception as exc:
        logger.debug("Redis publish failed: %s", exc)


async def heartbeat_loop(
    redis_client: aioredis.Redis,
    worker_state: Dict[str, Any],
    stop_event: asyncio.Event,
) -> None:
    """Publishes worker status, versions, and loop health to Redis every 10s."""
    while not stop_event.is_set():
        try:
            payload = {
                **worker_state,
                "last_heartbeat": datetime.now(timezone.utc).isoformat(),
            }
            await redis_client.set("netdash:worker:heartbeat", json.dumps(payload), ex=45)
        except Exception as exc:
            logger.debug("Worker heartbeat write failed: %s", exc)

        done, pending = await asyncio.wait(
            [asyncio.create_task(stop_event.wait())],
            timeout=10,
            return_when=asyncio.FIRST_COMPLETED,
        )
        for task in pending:
            task.cancel()


async def unifi_loop(
    collector: UniFiCollector,
    pool: asyncpg.Pool,
    redis_client: aioredis.Redis,
    worker_state: Dict[str, Any],
    stop_event: asyncio.Event,
    unifi_trigger: asyncio.Event,
) -> None:
    logger.info("Starting optional UniFi telemetry loop (interval=%ds)", UNIFI_POLL_INTERVAL)
    loop_info = worker_state["loops"]["unifi_collector"]
    while not stop_event.is_set():
        unifi_trigger.clear()
        try:
            summary = await collector.poll_and_store(pool)
            loop_info["status"] = "running"
            loop_info["last_run"] = datetime.now(timezone.utc).isoformat()
            loop_info["detail"] = "Controller polled" if summary else "No UniFi controller configured"
            if summary:
                await publish_event(redis_client, "unifi_update", summary)
        except Exception as exc:
            logger.error("Error in UniFi loop: %s", exc)
            loop_info["status"] = "error"
            loop_info["last_run"] = datetime.now(timezone.utc).isoformat()
            loop_info["detail"] = str(exc)[:160]

        done, pending = await asyncio.wait(
            [
                asyncio.create_task(stop_event.wait()),
                asyncio.create_task(unifi_trigger.wait()),
            ],
            timeout=UNIFI_POLL_INTERVAL,
            return_when=asyncio.FIRST_COMPLETED,
        )
        for task in pending:
            task.cancel()


async def snmp_loop(
    poller: SNMPPoller,
    pool: asyncpg.Pool,
    redis_client: aioredis.Redis,
    worker_state: Dict[str, Any],
    stop_event: asyncio.Event,
    snmp_trigger: asyncio.Event,
) -> None:
    logger.info("Starting dynamic SNMP poller loop (interval=%ds)", SNMP_POLL_INTERVAL)
    loop_info = worker_state["loops"]["snmp_poller"]
    first_run = True
    while not stop_event.is_set():
        snmp_trigger.clear()
        try:
            force_flag = first_run or bool(await redis_client.getdel("snmp:force_rematch"))
            first_run = False
            results = await poller.poll_all(pool, redis_client, force_rematch=force_flag)
            loop_info["status"] = "running"
            loop_info["last_run"] = datetime.now(timezone.utc).isoformat()
            loop_info["detail"] = f"{len(results)} device(s) polled" if results else "Idle (no active targets)"
            if results:
                await publish_event(redis_client, "snmp_update", results)
        except Exception as exc:
            logger.error("Error in SNMP loop: %s", exc)
            loop_info["status"] = "error"
            loop_info["last_run"] = datetime.now(timezone.utc).isoformat()
            loop_info["detail"] = str(exc)[:160]

        done, pending = await asyncio.wait(
            [
                asyncio.create_task(stop_event.wait()),
                asyncio.create_task(snmp_trigger.wait()),
            ],
            timeout=SNMP_POLL_INTERVAL,
            return_when=asyncio.FIRST_COMPLETED,
        )
        for task in pending:
            task.cancel()


async def icmp_loop(
    poller: ICMPPoller,
    pool: asyncpg.Pool,
    redis_client: aioredis.Redis,
    worker_state: Dict[str, Any],
    stop_event: asyncio.Event,
    icmp_trigger: asyncio.Event,
) -> None:
    logger.info("Starting ICMP ping poller loop (interval=%ds)", ICMP_POLL_INTERVAL)
    loop_info = worker_state["loops"]["icmp_poller"]
    first_run = True
    while not stop_event.is_set():
        force_now = first_run or icmp_trigger.is_set()
        first_run = False
        icmp_trigger.clear()
        try:
            results = await poller.poll_all(pool, force=force_now)
            loop_info["status"] = "running"
            loop_info["last_run"] = datetime.now(timezone.utc).isoformat()
            if results:
                up_cnt = sum(1 for r in results if r.get("is_reachable"))
                loop_info["detail"] = f"{up_cnt}/{len(results)} ICMP host(s) reachable"
                await publish_event(redis_client, "icmp_update", results)
            elif not loop_info.get("detail") or loop_info.get("detail") == "Initializing":
                loop_info["detail"] = "Idle (no active ICMP hosts)"
        except Exception as exc:
            logger.error("Error in ICMP loop: %s", exc)
            loop_info["status"] = "error"
            loop_info["last_run"] = datetime.now(timezone.utc).isoformat()
            loop_info["detail"] = str(exc)[:160]

        done, pending = await asyncio.wait(
            [
                asyncio.create_task(stop_event.wait()),
                asyncio.create_task(icmp_trigger.wait()),
            ],
            timeout=ICMP_POLL_INTERVAL,
            return_when=asyncio.FIRST_COMPLETED,
        )
        for task in pending:
            task.cancel()


async def scanner_loop(
    scanner: SubnetScanner,
    pool: asyncpg.Pool,
    redis_client: aioredis.Redis,
    worker_state: Dict[str, Any],
    stop_event: asyncio.Event,
    scan_trigger: asyncio.Event,
) -> None:
    logger.info("Starting dynamic Nmap subnet scanner loop (interval=%dm)", SUBNET_SCAN_MINUTES)
    loop_info = worker_state["loops"]["subnet_scanner"]
    while not stop_event.is_set():
        scan_trigger.clear()
        try:
            loop_info["status"] = "scanning"
            await publish_event(redis_client, "scanner_status", {"scanning": True})
            summaries = await scanner.scan_all_subnets(pool)
            loop_info["status"] = "running"
            loop_info["last_run"] = datetime.now(timezone.utc).isoformat()
            loop_info["detail"] = f"{len(summaries)} subnet(s) scanned" if summaries else "Idle (no subnets configured)"
            await publish_event(
                redis_client,
                "scanner_update",
                {"scanning": False, "summaries": summaries},
            )
        except Exception as exc:
            logger.error("Error in subnet scanner loop: %s", exc)
            loop_info["status"] = "error"
            loop_info["last_run"] = datetime.now(timezone.utc).isoformat()
            loop_info["detail"] = str(exc)[:160]

        done, pending = await asyncio.wait(
            [
                asyncio.create_task(stop_event.wait()),
                asyncio.create_task(scan_trigger.wait()),
            ],
            timeout=SUBNET_SCAN_MINUTES * 60,
            return_when=asyncio.FIRST_COMPLETED,
        )
        for task in pending:
            task.cancel()


async def wan_icmp_loop(
    pool: asyncpg.Pool,
    redis_client: aioredis.Redis,
    wan_icmp_cache: Dict[str, Any],
    stop_event: asyncio.Event,
) -> None:
    """Continuously measures ICMP latency to 1.1.1.1 and 8.8.8.8 every 15s and stores history."""
    logger.info("Starting WAN ICMP probe loop for 1.1.1.1 and 8.8.8.8 (interval=15s)")
    while not stop_event.is_set():
        tick_start = time.monotonic()
        try:
            (cf_ok, cf_rtt), (gg_ok, gg_rtt) = await asyncio.gather(
                ping_once("1.1.1.1"),
                ping_once("8.8.8.8"),
            )
            payload = {
                "1.1.1.1": {"ok": bool(cf_ok), "rtt_ms": cf_rtt},
                "8.8.8.8": {"ok": bool(gg_ok), "rtt_ms": gg_rtt},
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }
            wan_icmp_cache.clear()
            wan_icmp_cache.update(payload)
            try:
                async with pool.acquire() as conn:
                    await conn.executemany(
                        """
                        INSERT INTO icmp_metrics_raw (
                            time, device_ip, is_reachable, rtt_ms, packet_loss_pct
                        ) VALUES (NOW(), $1, $2, $3, $4)
                        """,
                        [
                            ("1.1.1.1", bool(cf_ok), cf_rtt, 0.0 if cf_ok else 100.0),
                            ("8.8.8.8", bool(gg_ok), gg_rtt, 0.0 if gg_ok else 100.0),
                        ],
                    )
            except Exception as exc:
                logger.debug("Failed to persist WAN ICMP samples: %s", exc)
            try:
                await redis_client.set("netdash:live:wan_icmp", json.dumps(payload), ex=90)
                await publish_event(redis_client, "wan_icmp_tick", payload)
            except Exception as exc:
                logger.debug("Failed to publish WAN ICMP probe: %s", exc)
        except Exception as exc:
            logger.debug("Error in wan_icmp_loop: %s", exc)

        elapsed = time.monotonic() - tick_start
        remaining = max(0.5, 15.0 - elapsed)
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=remaining)
        except asyncio.TimeoutError:
            pass


async def live_traffic_loop(
    unifi_collector: UniFiCollector,
    snmp_poller: SNMPPoller,
    pool: asyncpg.Pool,
    redis_client: aioredis.Redis,
    worker_state: Dict[str, Any],
    stop_event: asyncio.Event,
    live_reload_trigger: asyncio.Event,
    wan_icmp_cache: Optional[Dict[str, Any]] = None,
) -> None:
    """High-frequency traffic streamer publishing 2s live RX/TX samples to Redis + WebSocket."""
    logger.info("Starting live traffic streamer loop (interval=%.1fs)", LIVE_TRAFFIC_INTERVAL)
    loop_info = worker_state["loops"]["live_traffic_streamer"]

    unifi_controllers: List[Dict[str, Any]] = []
    snmp_targets: List[Dict[str, Any]] = []
    db_ignore_indices: Dict[str, Set[int]] = {}
    custom_graph_mode: bool = False
    custom_include_indices: Dict[str, Optional[Set[int]]] = {}
    graph_signature: str = ""
    client_map: Dict[int, httpx.AsyncClient] = {}
    config_signature: str = ""
    last_cfg_refresh = 0.0

    async def _refresh_targets() -> None:
        nonlocal unifi_controllers, snmp_targets, db_ignore_indices, config_signature
        nonlocal custom_graph_mode, custom_include_indices, graph_signature
        async with pool.acquire() as conn:
            u_rows = await conn.fetch(
                """
                SELECT id, name, host, api_key, site_name, verify_ssl
                FROM unifi_controllers_config
                WHERE enabled = TRUE AND host != '' AND api_key != ''
                ORDER BY id ASC
                """
            )
            s_rows = await conn.fetch(
                """
                SELECT t.device_ip, t.label,
                       COALESCE(p.version, 'v2c') AS version,
                       COALESCE(p.port, 161) AS port,
                       COALESCE(p.community, 'public') AS community,
                       COALESCE(p.v3_user, '') AS v3_user,
                       COALESCE(p.v3_auth_proto, 'SHA') AS v3_auth_proto,
                       COALESCE(p.v3_auth_key, '') AS v3_auth_key,
                       COALESCE(p.v3_priv_proto, 'AES') AS v3_priv_proto,
                       COALESCE(p.v3_priv_key, '') AS v3_priv_key
                FROM snmp_targets_config t
                LEFT JOIN snmp_profiles p ON p.id = t.profile_id
                WHERE t.enabled = TRUE
                ORDER BY t.id ASC
                LIMIT 200
                """
            )
            lo_rows = await conn.fetch(
                """
                SELECT DISTINCT device_ip, if_index
                FROM snmp_metrics_raw
                WHERE time > NOW() - INTERVAL '24 hours'
                  AND (
                      COALESCE(LOWER(if_name), '') IN ('lo', 'lo0', 'loopback', 'loopback0', 'null0')
                      OR COALESCE(LOWER(if_name), '') LIKE '%loopback%'
                      OR COALESCE(LOWER(if_descr), '') LIKE '%loopback%'
                  )
                """
            )
            raw_graph = await conn.fetchval(
                "SELECT value FROM app_settings WHERE key = 'overview_graph_settings'"
            )

        new_unifi = [dict(r) for r in u_rows]
        new_sig = json.dumps(
            [(c["id"], c["host"], c["api_key"], c["site_name"], c["verify_ssl"]) for c in new_unifi],
            sort_keys=True,
        )
        if new_sig != config_signature:
            for c in list(client_map.values()):
                try:
                    await c.aclose()
                except Exception:
                    pass
            client_map.clear()
            config_signature = new_sig

        parsed_graph: Dict[str, Any] = {}
        if isinstance(raw_graph, str):
            try:
                parsed_graph = json.loads(raw_graph)
            except Exception:
                parsed_graph = {}
        elif isinstance(raw_graph, dict):
            parsed_graph = dict(raw_graph)

        graph_mode = str(parsed_graph.get("mode") or "auto").strip().lower()
        new_custom_map: Dict[str, Optional[Set[int]]] = {}
        raw_sels = parsed_graph.get("selections")
        if isinstance(raw_sels, list):
            for entry in raw_sels:
                if not isinstance(entry, dict):
                    continue
                ip = str(entry.get("device_ip") or "").strip().split("/", 1)[0].strip()
                if not ip:
                    continue
                raw_idxs = entry.get("if_indices")
                if isinstance(raw_idxs, list) and len(raw_idxs) > 0:
                    valid_idxs: Set[int] = set()
                    for v in raw_idxs:
                        try:
                            iv = int(v)
                            if iv > 0:
                                valid_idxs.add(iv)
                        except Exception:
                            continue
                    new_custom_map[ip] = valid_idxs if valid_idxs else None
                else:
                    new_custom_map[ip] = None

        new_custom_mode = graph_mode == "custom" and len(new_custom_map) > 0
        new_graph_sig = json.dumps(
            {
                "mode": new_custom_mode,
                "map": {
                    ip: (sorted(v) if v is not None else None)
                    for ip, v in sorted(new_custom_map.items())
                },
            },
            sort_keys=True,
        )
        if new_graph_sig != graph_signature:
            snmp_poller.reset_live_cache()
            graph_signature = new_graph_sig

        unifi_controllers = new_unifi
        snmp_targets = [dict(r) for r in s_rows]
        ignores: Dict[str, Set[int]] = {}
        for r in lo_rows:
            ip = str(r["device_ip"])
            ignores.setdefault(ip, set()).add(int(r["if_index"]))
        db_ignore_indices = ignores
        custom_graph_mode = new_custom_mode
        custom_include_indices = new_custom_map

    try:
        while not stop_event.is_set():
            tick_start = time.monotonic()
            force_cfg = live_reload_trigger.is_set()
            if force_cfg:
                live_reload_trigger.clear()

            if force_cfg or (tick_start - last_cfg_refresh >= 30.0):
                try:
                    await _refresh_targets()
                    last_cfg_refresh = tick_start
                except Exception as exc:
                    logger.debug("Live traffic config refresh failed: %s", exc)

            try:
                sample = None
                if custom_graph_mode:
                    selected_targets = [
                        t
                        for t in snmp_targets
                        if str(t.get("device_ip") or "").strip() in custom_include_indices
                    ]
                    if selected_targets:
                        sample = await snmp_poller.poll_live_traffic(
                            selected_targets,
                            db_ignore_indices,
                            include_indices=custom_include_indices,
                        )
                        if sample is not None:
                            sample["source"] = "custom_snmp"
                else:
                    if unifi_controllers:
                        sample = await unifi_collector.poll_live_wan(unifi_controllers, client_map)
                    if sample is None and snmp_targets:
                        sample = await snmp_poller.poll_live_traffic(snmp_targets, db_ignore_indices)

                if sample is not None:
                    if wan_icmp_cache:
                        sample["wan_icmp"] = dict(wan_icmp_cache)
                        cf_probe = wan_icmp_cache.get("1.1.1.1") or {}
                        gg_probe = wan_icmp_cache.get("8.8.8.8") or {}
                        sample["cf_rtt_ms"] = (
                            cf_probe.get("rtt_ms") if cf_probe.get("ok") else None
                        )
                        sample["gg_rtt_ms"] = (
                            gg_probe.get("rtt_ms") if gg_probe.get("ok") else None
                        )
                    encoded = json.dumps(sample)
                    await redis_client.lpush("netdash:live:traffic", encoded)
                    await redis_client.ltrim("netdash:live:traffic", 0, 239)
                    await redis_client.expire("netdash:live:traffic", 600)
                    await publish_event(redis_client, "traffic_tick", sample)

                    loop_info["status"] = "running"
                    loop_info["last_run"] = sample["time"]
                    if sample.get("source") == "custom_snmp":
                        loop_info["detail"] = (
                            f"Streaming custom overview source ({sample.get('device_count', 0)} host(s)) every {LIVE_TRAFFIC_INTERVAL:g}s"
                        )
                    elif sample.get("source") == "unifi":
                        loop_info["detail"] = f"Streaming UniFi WAN every {LIVE_TRAFFIC_INTERVAL:g}s"
                    else:
                        loop_info["detail"] = (
                            f"Streaming {sample.get('device_count', 0)} SNMP host(s) every {LIVE_TRAFFIC_INTERVAL:g}s"
                        )
                else:
                    loop_info["status"] = "running"
                    loop_info["detail"] = (
                        "Priming live counters..."
                        if (
                            (custom_graph_mode and snmp_targets)
                            or (not custom_graph_mode and (unifi_controllers or snmp_targets))
                        )
                        else "Idle (no active traffic sources)"
                    )
            except Exception as exc:
                logger.error("Error in live traffic loop: %s", exc)
                loop_info["status"] = "error"
                loop_info["last_run"] = datetime.now(timezone.utc).isoformat()
                loop_info["detail"] = str(exc)[:160]

            elapsed = time.monotonic() - tick_start
            remaining = max(0.1, LIVE_TRAFFIC_INTERVAL - elapsed)
            done, pending = await asyncio.wait(
                [
                    asyncio.create_task(stop_event.wait()),
                    asyncio.create_task(live_reload_trigger.wait()),
                ],
                timeout=remaining,
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in pending:
                task.cancel()
    finally:
        for c in list(client_map.values()):
            try:
                await c.aclose()
            except Exception:
                pass
        client_map.clear()


async def command_listener_loop(
    redis_client: aioredis.Redis,
    snmp_poller: SNMPPoller,
    pool: asyncpg.Pool,
    scan_trigger: asyncio.Event,
    snmp_trigger: asyncio.Event,
    icmp_trigger: asyncio.Event,
    unifi_trigger: asyncio.Event,
    live_reload_trigger: asyncio.Event,
    stop_event: asyncio.Event,
) -> None:
    async def _run_targeted_poll(target_ip: str) -> None:
        payload: Dict[str, Any] = {
            "ok": False,
            "error": f"No SNMP response from {target_ip}. Verify SNMP is enabled on the device, UDP port/firewall allows access, and the assigned SNMP credential profile matches.",
        }
        try:
            res = await snmp_poller.poll_single_ip(target_ip, pool, redis_client)
            if res:
                sys_lbl = res.get("sys_name") or target_ip
                vendor_lbl = res.get("vendor_name") or "SNMP"
                iface_cnt = int(res.get("interfaces") or 0)
                poll_ms = float(res.get("poll_ms") or 0.0)
                detail = (
                    f"Polled {sys_lbl} ({vendor_lbl}, {iface_cnt} interfaces) in {poll_ms:.0f} ms."
                )
                payload = {
                    "ok": True,
                    "detail": detail,
                    "sys_name": res.get("sys_name"),
                    "vendor_name": res.get("vendor_name"),
                    "interfaces": iface_cnt,
                    "poll_ms": res.get("poll_ms"),
                }
                await publish_event(redis_client, "snmp_update", [res])
        except Exception as exc:
            logger.warning("Targeted SNMP poll failed for %s: %s", target_ip, exc)
            payload = {
                "ok": False,
                "error": f"SNMP poll error for {target_ip}: {exc}",
            }
        try:
            await redis_client.set(
                f"snmp:poll_done:{target_ip}",
                json.dumps(payload),
                ex=30,
            )
        except Exception:
            pass

    pubsub = redis_client.pubsub()
    await pubsub.subscribe("netdash:cmd")
    try:
        while not stop_event.is_set():
            msg = await pubsub.get_message(ignore_subscribe_messages=True, timeout=1.0)
            if msg and msg.get("data"):
                raw = msg["data"]
                if isinstance(raw, bytes):
                    raw = raw.decode("utf-8", errors="ignore")
                if raw.startswith("poll_device:"):
                    target_ip = raw.split(":", 1)[1].strip()
                    if target_ip:
                        asyncio.create_task(_run_targeted_poll(target_ip))
                if raw in ("scan_now", "reload_all"):
                    scan_trigger.set()
                if raw in ("snmp_now", "reload_all", "rematch_mibs"):
                    if raw == "rematch_mibs":
                        await redis_client.set("snmp:force_rematch", "1", ex=60)
                    snmp_trigger.set()
                if raw in ("icmp_now", "reload_config", "reload_all"):
                    icmp_trigger.set()
                if raw in ("unifi_now", "reload_all"):
                    unifi_trigger.set()
                if raw in ("snmp_now", "unifi_now", "reload_all", "live_reload"):
                    live_reload_trigger.set()
            await asyncio.sleep(0.2)
    finally:
        await pubsub.close()


async def main() -> None:
    stop_event = asyncio.Event()
    scan_trigger = asyncio.Event()
    snmp_trigger = asyncio.Event()
    icmp_trigger = asyncio.Event()
    unifi_trigger = asyncio.Event()
    live_reload_trigger = asyncio.Event()

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    pool = None
    for attempt in range(1, 20):
        try:
            pool = await asyncpg.create_pool(DATABASE_URL, min_size=2, max_size=10)
            break
        except Exception as exc:
            logger.warning("Waiting for TimescaleDB (%d/20): %s", attempt, exc)
            await asyncio.sleep(3)

    if pool is None:
        raise RuntimeError("Could not connect to TimescaleDB.")

    await ensure_dynamic_config_tables(pool, run_maintenance=False)
    maintenance_task = asyncio.create_task(run_startup_maintenance(pool))

    redis_client = aioredis.from_url(REDIS_URL, decode_responses=True)

    unifi_collector = UniFiCollector()
    snmp_poller = SNMPPoller()
    icmp_poller = ICMPPoller()
    subnet_scanner = SubnetScanner()

    worker_state: Dict[str, Any] = {
        "status": "running",
        "started_at": datetime.now(timezone.utc).isoformat(),
        "python_version": platform.python_version(),
        "pysnmp_version": _pkg_version("pysnmp"),
        "asyncpg_version": _pkg_version("asyncpg"),
        "redis_py_version": _pkg_version("redis"),
        "nmap_version": await _detect_nmap_version(),
        "loops": {
            "snmp_poller": {
                "status": "starting",
                "interval_sec": SNMP_POLL_INTERVAL,
                "last_run": None,
                "detail": "Initializing",
            },
            "icmp_poller": {
                "status": "starting",
                "interval_sec": ICMP_POLL_INTERVAL,
                "last_run": None,
                "detail": "Initializing",
            },
            "subnet_scanner": {
                "status": "starting",
                "interval_sec": SUBNET_SCAN_MINUTES * 60,
                "last_run": None,
                "detail": "Initializing",
            },
            "unifi_collector": {
                "status": "starting",
                "interval_sec": UNIFI_POLL_INTERVAL,
                "last_run": None,
                "detail": "Initializing",
            },
            "live_traffic_streamer": {
                "status": "starting",
                "interval_sec": LIVE_TRAFFIC_INTERVAL,
                "last_run": None,
                "detail": "Initializing",
            },
        },
    }

    wan_icmp_cache: Dict[str, Any] = {}

    await asyncio.gather(
        heartbeat_loop(redis_client, worker_state, stop_event),
        unifi_loop(unifi_collector, pool, redis_client, worker_state, stop_event, unifi_trigger),
        snmp_loop(snmp_poller, pool, redis_client, worker_state, stop_event, snmp_trigger),
        icmp_loop(icmp_poller, pool, redis_client, worker_state, stop_event, icmp_trigger),
        scanner_loop(subnet_scanner, pool, redis_client, worker_state, stop_event, scan_trigger),
        wan_icmp_loop(pool, redis_client, wan_icmp_cache, stop_event),
        live_traffic_loop(
            unifi_collector,
            snmp_poller,
            pool,
            redis_client,
            worker_state,
            stop_event,
            live_reload_trigger,
            wan_icmp_cache,
        ),
        command_listener_loop(
            redis_client,
            snmp_poller,
            pool,
            scan_trigger,
            snmp_trigger,
            icmp_trigger,
            unifi_trigger,
            live_reload_trigger,
            stop_event,
        ),
    )

    if not maintenance_task.done():
        maintenance_task.cancel()
        try:
            await maintenance_task
        except asyncio.CancelledError:
            pass
    await redis_client.aclose()
    await pool.close()


if __name__ == "__main__":
    asyncio.run(main())
