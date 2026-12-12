import asyncio
from datetime import datetime, timezone
import ipaddress
import json
import logging
import os
import re
import time
from typing import Any, Dict, List, Optional, Set, Tuple

import asyncpg
import redis.asyncio as aioredis

from app.db_schema import ensure_device_ids
from app.mib_catalog import match_device_vendor_profile

logger = logging.getLogger("netdash.snmp")

# Standard MIB-II / IF-MIB OIDs
OID_IF_DESCR = "1.3.6.1.2.1.2.2.1.2"
OID_IF_TYPE = "1.3.6.1.2.1.2.2.1.3"
OID_IF_MTU = "1.3.6.1.2.1.2.2.1.4"
OID_IF_SPEED = "1.3.6.1.2.1.2.2.1.5"
OID_IF_PHYS_ADDR = "1.3.6.1.2.1.2.2.1.6"
OID_IF_ADMIN_STATUS = "1.3.6.1.2.1.2.2.1.7"
OID_IF_OPER_STATUS = "1.3.6.1.2.1.2.2.1.8"
OID_IF_LAST_CHANGE = "1.3.6.1.2.1.2.2.1.9"
OID_IF_IN_OCTETS = "1.3.6.1.2.1.2.2.1.10"
OID_IF_IN_UCAST_PKTS = "1.3.6.1.2.1.2.2.1.11"
OID_IF_IN_DISCARDS = "1.3.6.1.2.1.2.2.1.13"
OID_IF_IN_ERRORS = "1.3.6.1.2.1.2.2.1.14"
OID_IF_OUT_OCTETS = "1.3.6.1.2.1.2.2.1.16"
OID_IF_OUT_UCAST_PKTS = "1.3.6.1.2.1.2.2.1.17"
OID_IF_OUT_DISCARDS = "1.3.6.1.2.1.2.2.1.19"
OID_IF_OUT_ERRORS = "1.3.6.1.2.1.2.2.1.20"
OID_DOT3_DUPLEX = "1.3.6.1.2.1.10.7.2.1.19"
OID_IP_ADDR_TABLE = "1.3.6.1.2.1.4.20.1"
OID_BRIDGE_MAC = "1.3.6.1.2.1.17.1.1.0"

OID_IF_NAME = "1.3.6.1.2.1.31.1.1.1.1"
OID_IF_HC_IN_OCTETS = "1.3.6.1.2.1.31.1.1.1.6"
OID_IF_HC_IN_UCAST_PKTS = "1.3.6.1.2.1.31.1.1.1.7"
OID_IF_HC_IN_MCAST_PKTS = "1.3.6.1.2.1.31.1.1.1.8"
OID_IF_HC_IN_BCAST_PKTS = "1.3.6.1.2.1.31.1.1.1.9"
OID_IF_HC_OUT_OCTETS = "1.3.6.1.2.1.31.1.1.1.10"
OID_IF_HC_OUT_UCAST_PKTS = "1.3.6.1.2.1.31.1.1.1.11"
OID_IF_HC_OUT_MCAST_PKTS = "1.3.6.1.2.1.31.1.1.1.12"
OID_IF_HC_OUT_BCAST_PKTS = "1.3.6.1.2.1.31.1.1.1.13"
OID_IF_HIGH_SPEED = "1.3.6.1.2.1.31.1.1.1.15"
OID_IF_ALIAS = "1.3.6.1.2.1.31.1.1.1.18"

# Universal Enrichment MIBs
OID_HR_PROC_LOAD = "1.3.6.1.2.1.25.3.3.1.2"
OID_HR_STORAGE = "1.3.6.1.2.1.25.2.3.1"
OID_HR_SYSTEM = "1.3.6.1.2.1.25.1"
OID_ENT_PHYSICAL = "1.3.6.1.2.1.47.1.1.1.1"
OID_LLDP_LOC_CHASSIS = "1.0.8802.1.1.2.1.3.2.0"
OID_LLDP_REM = "1.0.8802.1.1.2.1.4.1.1"

# UCD-SNMP-MIB (Linux, Proxmox, Ubiquiti, Synology, TrueNAS, QNAP)
OID_UCD_MEMORY = "1.3.6.1.4.1.2021.4"
OID_UCD_DISK = "1.3.6.1.4.1.2021.9.1"
OID_UCD_LOAD = "1.3.6.1.4.1.2021.10.1.3"
OID_UCD_CPU = "1.3.6.1.4.1.2021.11"
OID_LM_SENSORS = "1.3.6.1.4.1.2021.13.16"


def _to_float(val: Optional[str], default: float = 0.0) -> float:
    if not val:
        return default
    clean = val.strip().split()[0].replace('"', "")
    try:
        return float(clean)
    except ValueError:
        return default


def _to_int(val: Optional[str], default: int = 0) -> int:
    if not val:
        return default
    clean = val.strip().split()[0].replace('"', "")
    try:
        return int(float(clean))
    except ValueError:
        return default


def _parse_counter_int(val: Optional[str]) -> Optional[int]:
    """Parses a non-negative SNMP counter reading; returns None for errors/missing/negative text."""
    if not val:
        return None
    s = val.strip().replace('"', "")
    if not s or "No Such" in s or "End of MIB" in s or "Wrong Type" in s:
        return None
    token = s.split()[0]
    try:
        parsed = int(float(token))
        return parsed if parsed >= 0 else None
    except ValueError:
        return None


def _is_loopback_interface(name: str, descr: str = "") -> bool:
    """Identifies loopback or null virtual interfaces by SNMP ifName or ifDescr."""
    for raw in (name, descr):
        s = (raw or "").strip().lower()
        if not s:
            continue
        if s in ("lo", "lo0", "loopback", "loopback0", "null0") or s.startswith("lo0") or "loopback" in s:
            return True
    return False


_IF_TYPE_LABELS: Dict[int, str] = {
    1: "Other",
    6: "Ethernet",
    24: "Loopback",
    32: "Frame Relay",
    53: "Virtual / VLAN",
    62: "Fast Ethernet",
    69: "Fast Ethernet FX",
    71: "IEEE 802.11 Wireless",
    117: "Gigabit Ethernet",
    131: "Tunnel",
    135: "Layer 2 VLAN",
    136: "Layer 3 IP VLAN",
    161: "Link Aggregation (LAG)",
    209: "Bridge",
    258: "VMware Virtual NIC",
}


def _if_type_label(if_type: int) -> str:
    """Returns a readable interface media/protocol label for an IANA ifType number."""
    if if_type <= 0:
        return "Unknown"
    return _IF_TYPE_LABELS.get(if_type, f"Type #{if_type}")


def _compute_safe_rate_bps(
    delta_octets: int,
    dt: float,
    speed_bps: int,
    prev_octets: int,
    max_fallback_bps: float = 40_000_000_000.0,
    min_dt: float = 1.0,
) -> float:
    """Computes validated interface bps from an octet counter delta, rejecting spike artifacts."""
    if delta_octets <= 0 or dt < min_dt:
        return 0.0
    rate_bps = (delta_octets * 8.0) / dt
    # Guard against cumulative lifetime octets dumping when baseline starts/resets at 0
    if prev_octets == 0 and rate_bps > 5_000_000.0:
        logger.debug("Ignoring implausible zero-baseline SNMP rate jump: %.2f bps", rate_bps)
        return 0.0
    max_bps = min(speed_bps * 1.15, 40_000_000_000.0) if speed_bps > 0 else max_fallback_bps
    if rate_bps > max_bps:
        logger.debug("Ignoring implausible SNMP rate %.2f bps > ceiling %.2f bps", rate_bps, max_bps)
        return 0.0
    return round(rate_bps, 2)


def _parse_timeticks(raw: Optional[str]) -> int:
    """Parses Net-SNMP numeric ticks, Timeticks: (N), D:H:MM:SS.cc, or H:MM:SS.cc into centiseconds."""
    if not raw:
        return 0
    s = raw.strip().strip('"')
    if not s or "No Such" in s:
        return 0
    # Plain numeric integer/float (e.g. from -Ot)
    if re.fullmatch(r"\d+(?:\.\d+)?", s):
        return int(float(s))
    # Explicit "Timeticks: (123456) 0:20:34.56"
    m_ticks = re.search(r"\((\d+)\)", s)
    if m_ticks:
        return int(m_ticks.group(1))
    # D:H:MM:SS(.cc) or H:MM:SS(.cc)
    m_hms = re.match(r"^(?:(\d+):)?(\d+):(\d+):(\d+(?:\.\d+)?)(?:\s|$)", s)
    if m_hms:
        days = int(m_hms.group(1) or 0)
        hours = int(m_hms.group(2))
        mins = int(m_hms.group(3))
        secs = float(m_hms.group(4))
        total_secs = days * 86400 + hours * 3600 + mins * 60 + secs
        return int(round(total_secs * 100))
    return 0


def _normalize_mac(raw: Optional[str]) -> Optional[str]:
    """Normalizes SNMP MAC strings into lowercase colon-delimited aa:bb:cc:dd:ee:ff."""
    if not raw:
        return None
    s = raw.strip().strip('"')
    for prefix in ("Hex-STRING:", "STRING:"):
        if s.lower().startswith(prefix.lower()):
            s = s[len(prefix) :].strip()
    if not s or "No Such" in s:
        return None

    tokens = [t for t in re.split(r"[:\-\s.]+", s) if t]
    if len(tokens) == 6 and all(re.fullmatch(r"[0-9a-fA-F]{1,2}", t) for t in tokens):
        octets = [t.zfill(2).lower() for t in tokens]
    else:
        hex_only = re.sub(r"[^0-9a-fA-F]", "", s)
        if len(hex_only) != 12:
            return None
        octets = [hex_only[i : i + 2].lower() for i in range(0, 12, 2)]

    mac = ":".join(octets)
    if mac in ("00:00:00:00:00:00", "ff:ff:ff:ff:ff:ff"):
        return None
    # Reject multicast/group MACs (LSB of first octet == 1)
    if int(octets[0], 16) & 1:
        return None
    return mac


def _parse_cisco_ucs_telemetry(
    ucs_rack: Dict[str, str],
    ucs_proc: Dict[str, str],
    ucs_proc_env: Dict[str, str],
    ucs_mb_temp: Dict[str, str],
    ucs_mb_power: Dict[str, str],
    ucs_disks: Dict[str, str],
    ucs_luns: Dict[str, str],
    ucs_fans: Dict[str, str],
    ucs_psus: Dict[str, str],
    ucs_mem: Optional[Dict[str, str]] = None,
    ucs_psu_in: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    """Parses CISCO-UNIFIED-COMPUTING-MIB (1.3.6.1.4.1.9.9.719.1.*) tables for Cisco UCS servers."""
    hardware_model = ""
    serial_number = ""
    temp_celsius: Optional[float] = None
    mem_pct: Optional[float] = None
    memory_details: Dict[str, Any] = {}
    cpu_details: Dict[str, Any] = {}
    storage_volumes: List[Dict[str, Any]] = []
    sensors: List[Dict[str, Any]] = []
    vendor_scalars: Dict[str, Any] = {}
    has_data = False

    def _group_by_inst(tbl: Optional[Dict[str, str]]) -> Dict[str, Dict[str, str]]:
        grouped: Dict[str, Dict[str, str]] = {}
        for k, v in (tbl or {}).items():
            if "." not in k:
                continue
            col, inst = k.split(".", 1)
            grouped.setdefault(inst, {})[col] = str(v).strip()
        return grouped

    def _sorted_insts(grouped: Dict[str, Dict[str, str]]) -> List[str]:
        return sorted(grouped.keys(), key=lambda s: tuple(int(p) if p.isdigit() else 999999 for p in s.split(".")))

    def _valid_temp(raw: Optional[str]) -> Optional[float]:
        val = _to_float(raw, -1.0)
        if 0.0 < val < 150.0:
            return round(val, 1)
        return None

    # 1. Rack Unit Identity, CPU counts, Memory capacity (cucsComputeRackUnitTable)
    if ucs_rack:
        has_data = True
        rack_rows = _group_by_inst(ucs_rack)
        for inst in _sorted_insts(rack_rows):
            row = rack_rows[inst]
            if not hardware_model and row.get("32"):
                hardware_model = row["32"]
            if not serial_number and row.get("47"):
                serial_number = row["47"]
            part_number = (row.get("58") or "").strip()
            if part_number and "Part Number" not in vendor_scalars:
                vendor_scalars["Part Number"] = part_number
            num_cpus = _to_int(row.get("37"), 0)
            if num_cpus > 0:
                num_cores = _to_int(row.get("35") or row.get("34"), 0)
            else:
                num_cores = _to_int(row.get("34") or row.get("35"), 0)
                if row.get("34") and row.get("35") and row.get("34") != row.get("35"):
                    num_cpus = _to_int(row.get("35"), 0)
            num_threads = _to_int(row.get("39") or row.get("38"), 0)
            if num_cores > 0:
                cpu_details["core_count"] = num_cores
                vendor_scalars["CPU Cores"] = num_cores
            if num_cpus > 0:
                cpu_details["socket_count"] = num_cpus
                vendor_scalars["CPU Sockets"] = num_cpus
            if num_threads > 0:
                cpu_details["thread_count"] = num_threads
                vendor_scalars["CPU Threads"] = num_threads
            total_mem_mb = _to_int(row.get("49") or row.get("51"), 0)
            avail_mem_mb = _to_int(row.get("9") or row.get("7"), 0)
            if total_mem_mb > 0:
                total_bytes = total_mem_mb * 1024 * 1024
                avail_bytes = (
                    min(total_bytes, avail_mem_mb * 1024 * 1024)
                    if avail_mem_mb > 0
                    else total_bytes
                )
                used_bytes = (
                    max(0, total_bytes - avail_bytes)
                    if 0 < avail_mem_mb < total_mem_mb
                    else 0
                )
                usage_pct = round((used_bytes / total_bytes) * 100.0, 1) if total_bytes > 0 else 0.0
                mem_pct = usage_pct
                memory_details = {
                    "total_bytes": total_bytes,
                    "used_bytes": used_bytes,
                    "avail_bytes": avail_bytes,
                    "usage_pct": usage_pct,
                }
            if hardware_model or serial_number or total_mem_mb > 0:
                break

    # 1b. DIMM Inventory (cucsMemoryUnitTable)
    if ucs_mem:
        has_data = True
        mem_rows = _group_by_inst(ucs_mem)
        dimm_count = 0
        dimm_total_mb = 0
        dimm_clock = 0
        for inst in _sorted_insts(mem_rows):
            row = mem_rows[inst]
            presence = (row.get("15") or "").strip().lower()
            if presence in ("11", "missing", "unequipped"):
                continue
            cap_mb = _to_int(row.get("6"), 0)
            if cap_mb <= 0:
                continue
            dimm_count += 1
            dimm_total_mb += cap_mb
            if dimm_clock <= 0:
                spd = _to_int(row.get("7"), 0)
                if spd > 0:
                    dimm_clock = spd
        if dimm_count > 0:
            gb_val = round(dimm_total_mb / 1024.0, 1)
            gb_txt = f"{int(gb_val)}" if gb_val == int(gb_val) else f"{gb_val}"
            clock_txt = f" @ {dimm_clock} MHz" if dimm_clock > 0 else ""
            vendor_scalars["Installed DIMMs"] = f"{dimm_count} DIMMs ({gb_txt} GB{clock_txt})"
            if not memory_details and dimm_total_mb > 0:
                total_bytes = dimm_total_mb * 1024 * 1024
                mem_pct = 0.0
                memory_details = {
                    "total_bytes": total_bytes,
                    "used_bytes": 0,
                    "avail_bytes": total_bytes,
                    "usage_pct": 0.0,
                }

    # 2. Processor Inventory (cucsProcessorUnitTable)
    if ucs_proc:
        has_data = True
        proc_rows = _group_by_inst(ucs_proc)
        cpu_models: List[str] = []
        total_proc_cores = 0
        total_proc_threads = 0
        for inst in _sorted_insts(proc_rows):
            row = proc_rows[inst]
            m_str = (row.get("10") or "").strip()
            if m_str and m_str not in cpu_models:
                cpu_models.append(m_str)
            c_cnt = _to_int(row.get("5"), 0)
            t_cnt = _to_int(row.get("19"), 0)
            if c_cnt > 0:
                total_proc_cores += c_cnt
            if t_cnt > 0:
                total_proc_threads += t_cnt
            if "CPU Speed" not in vendor_scalars:
                spd = _to_int(row.get("17"), 0)
                if spd > 0:
                    vendor_scalars["CPU Speed"] = f"{spd} MHz"
        if cpu_models:
            vendor_scalars["Processor"] = cpu_models[0]
            cpu_details["model"] = cpu_models[0]
        if total_proc_cores > 0 and "core_count" not in cpu_details:
            cpu_details["core_count"] = total_proc_cores
            vendor_scalars["CPU Cores"] = total_proc_cores
        if total_proc_threads > 0 and "thread_count" not in cpu_details:
            cpu_details["thread_count"] = total_proc_threads
            vendor_scalars["CPU Threads"] = total_proc_threads

    # 3. CPU Temperatures (cucsProcessorEnvStatsTable)
    if ucs_proc_env:
        has_data = True
        penv_rows = _group_by_inst(ucs_proc_env)
        for idx, inst in enumerate(_sorted_insts(penv_rows)):
            t_val = _valid_temp(penv_rows[inst].get("10"))
            if t_val is not None:
                if temp_celsius is None:
                    temp_celsius = t_val
                sensors.append(
                    {
                        "name": f"CPU {idx + 1} Temp",
                        "category": "Temperature",
                        "value": f"{t_val:.1f} °C",
                        "status": "warning" if t_val >= 85.0 else "ok",
                    }
                )

    # 4. Motherboard Temperatures (cucsComputeRackUnitMbTempStatsTable)
    if ucs_mb_temp:
        has_data = True
        mb_rows = _group_by_inst(ucs_mb_temp)
        mb_cols = (
            ("4", "Board Ambient"),
            ("10", "Board Front"),
            ("14", "IOH 1 Temp"),
            ("18", "IOH 2 Temp"),
            ("22", "Board Rear"),
        )
        for inst in _sorted_insts(mb_rows):
            row = mb_rows[inst]
            for col, label in mb_cols:
                t_val = _valid_temp(row.get(col))
                if t_val is not None:
                    if temp_celsius is None:
                        temp_celsius = t_val
                    sensors.append(
                        {
                            "name": label,
                            "category": "Temperature",
                            "value": f"{t_val:.1f} °C",
                            "status": "warning" if t_val >= 75.0 else "ok",
                        }
                    )

    # 5. Motherboard Power Draw (cucsComputeMbPowerStatsTable)
    if ucs_mb_power:
        has_data = True
        pwr_rows = _group_by_inst(ucs_mb_power)
        for inst in _sorted_insts(pwr_rows):
            row = pwr_rows[inst]
            watts = _to_float(row.get("4"), -1.0)
            amps = _to_float(row.get("12"), -1.0)
            volts = _to_float(row.get("16"), -1.0)
            if 0.0 < watts < 10000.0:
                vendor_scalars["Power Draw"] = f"{watts:.0f} W"
                sensors.append(
                    {
                        "name": "System Power Consumed",
                        "category": "Power",
                        "value": f"{watts:.0f} W",
                        "status": "ok",
                    }
                )
            if 0.0 < volts < 1000.0:
                sensors.append(
                    {
                        "name": "Input Voltage",
                        "category": "Power",
                        "value": f"{volts:.1f} V",
                        "status": "ok",
                    }
                )
            if 0.0 < amps < 100.0:
                sensors.append(
                    {
                        "name": "Input Current",
                        "category": "Power",
                        "value": f"{amps:.2f} A",
                        "status": "ok",
                    }
                )
            break

    # 6. Storage Local LUNs & Physical Disks
    lun_volumes: List[Dict[str, Any]] = []
    if ucs_luns:
        has_data = True
        lun_rows = _group_by_inst(ucs_luns)
        for idx, inst in enumerate(_sorted_insts(lun_rows)):
            row = lun_rows[inst]
            size_mb = _to_int(row.get("20"), 0)
            if size_mb <= 0:
                continue
            lun_id = (row.get("10") or str(idx)).strip()
            lun_name = (row.get("13") or "").strip()
            mount = lun_name or f"Virtual Drive {lun_id}"
            lun_volumes.append(
                {
                    "mount": mount,
                    "total_bytes": size_mb * 1024 * 1024,
                    "used_bytes": 0,
                    "usage_pct": 0.0,
                }
            )

    disk_volumes: List[Dict[str, Any]] = []
    if ucs_disks:
        has_data = True
        disk_rows = _group_by_inst(ucs_disks)
        for idx, inst in enumerate(_sorted_insts(disk_rows)):
            row = disk_rows[inst]
            presence = (row.get("27") or "").strip().lower()
            if presence in ("11", "missing", "unequipped"):
                continue
            size_mb = _to_int(row.get("31"), 0)
            if size_mb <= 0:
                continue
            disk_id = (row.get("16") or str(idx + 1)).strip()
            disk_model = (row.get("22") or "").strip()
            mount = f"Disk {disk_id}" + (f" ({disk_model})" if disk_model else "")
            disk_volumes.append(
                {
                    "mount": mount,
                    "total_bytes": size_mb * 1024 * 1024,
                    "used_bytes": 0,
                    "usage_pct": 0.0,
                }
            )
            cap_str = (
                f"{size_mb / 1024 / 1024:.2f} TB"
                if size_mb >= 1024 * 1024
                else f"{size_mb / 1024:.0f} GB"
            )
            sensors.append(
                {
                    "name": f"Drive Bay {disk_id}",
                    "category": "Storage",
                    "value": f"{cap_str}" + (f" ({disk_model})" if disk_model else ""),
                    "status": "ok",
                }
            )

    storage_volumes = lun_volumes if lun_volumes else disk_volumes

    # 7. Chassis Fans (cucsEquipmentFanStatsTable)
    if ucs_fans:
        has_data = True
        fan_rows = _group_by_inst(ucs_fans)
        for idx, inst in enumerate(_sorted_insts(fan_rows)):
            rpm = _to_float(fan_rows[inst].get("6"), -1.0)
            if 0.0 < rpm < 50000.0:
                sensors.append(
                    {
                        "name": f"Chassis Fan {idx + 1}",
                        "category": "Fan",
                        "value": f"{rpm:.0f} RPM",
                        "status": "ok",
                    }
                )

    # 8. Power Supply Units (cucsEquipmentPsuStatsTable & cucsEquipmentPsuInputStatsTable)
    if ucs_psus:
        has_data = True
        psu_rows = _group_by_inst(ucs_psus)
        for idx, inst in enumerate(_sorted_insts(psu_rows)):
            row = psu_rows[inst]
            psu_out = _to_float(row.get("16") or row.get("14"), -1.0)
            psu_temp = _valid_temp(row.get("4"))
            if 0.0 < psu_out < 10000.0:
                sensors.append(
                    {
                        "name": f"PSU {idx + 1} Output",
                        "category": "Power",
                        "value": f"{psu_out:.0f} W",
                        "status": "ok",
                    }
                )
            if psu_temp is not None:
                if temp_celsius is None:
                    temp_celsius = psu_temp
                sensors.append(
                    {
                        "name": f"PSU {idx + 1} Temp",
                        "category": "Temperature",
                        "value": f"{psu_temp:.1f} °C",
                        "status": "warning" if psu_temp >= 75.0 else "ok",
                    }
                )

    if ucs_psu_in:
        has_data = True
        pin_rows = _group_by_inst(ucs_psu_in)
        for idx, inst in enumerate(_sorted_insts(pin_rows)):
            row = pin_rows[inst]
            psu_in_w = _to_float(row.get("10"), -1.0)
            psu_in_v = _to_float(row.get("14"), -1.0)
            if 0.0 < psu_in_w < 10000.0:
                sensors.append(
                    {
                        "name": f"PSU {idx + 1} Input Power",
                        "category": "Power",
                        "value": f"{psu_in_w:.0f} W",
                        "status": "ok",
                    }
                )
            if 50.0 <= psu_in_v <= 500.0:
                sensors.append(
                    {
                        "name": f"PSU {idx + 1} Input Voltage",
                        "category": "Power",
                        "value": f"{psu_in_v:.1f} V",
                        "status": "ok",
                    }
                )

    return {
        "has_data": has_data,
        "hardware_model": hardware_model,
        "serial_number": serial_number,
        "temp_celsius": temp_celsius,
        "mem_pct": mem_pct,
        "memory_details": memory_details,
        "cpu_details": cpu_details,
        "storage_volumes": storage_volumes,
        "sensors": sensors,
        "vendor_scalars": vendor_scalars,
    }


def _parse_sys_descr_metadata(sys_descr: str, vendor_key: str) -> Dict[str, str]:
    """Extracts hardware model, firmware version, serial, and OS/kernel fallback info from sysDescr."""
    descr = (sys_descr or "").strip()
    out = {"hardware_model": "", "firmware_version": "", "serial_number": "", "os_kernel": ""}
    if not descr:
        return out

    if vendor_key == "ubiquiti" or any(
        kw in descr.lower()
        for kw in ("ubiquiti", "unifi", "ubnt", "edgeos", "udm", "usw", "uap", "u6", "u7")
    ):
        # Match UniFi model names: UDM-Pro, USW-Pro-24-PoE, UAP-nanoHD, U6+, U6 Pro, U7 Pro Max, etc.
        m_unifi = re.search(
            r"(?<!\w)((?:UDM|UCG|UXG|USG|USW|USL|UAP|U6\+?|U7\+?|UK|UNVR|UCK|UWB)"
            r"(?:-[A-Za-z0-9+]+|\s+(?!v?\d+\.\d+)(?:Pro|Max|Enterprise|Mesh|Lite|LR|IW|Ultra|Wall|In-Wall|Outdoor|Flex|nanoHD|FlexHD|BeaconHD|HD|AC|XG|SE|Plus|Base|Extender))*)"
            r"(?:\s+v?(\d+\.\d+(?:\.\d+)+))?",
            descr,
        )
        if m_unifi:
            out["hardware_model"] = m_unifi.group(1)
            if m_unifi.group(2):
                out["firmware_version"] = m_unifi.group(2)
        else:
            m_edge = re.search(r"\bEdge(?:Router|Switch|OS)[^,\n]*?\b(v?\d+\.\d+\.\d+[^\s,]*)", descr, re.I)
            if m_edge:
                out["firmware_version"] = m_edge.group(1)
            m_model = re.search(r"\b(Edge(?:Router|Switch)[A-Za-z0-9-]*)\b", descr, re.I)
            if m_model:
                out["hardware_model"] = m_model.group(1)

    elif vendor_key == "mikrotik":
        m_mt = re.search(r"\bRouterOS\s+([A-Za-z0-9+._/-]+)", descr, re.I)
        if m_mt:
            out["hardware_model"] = m_mt.group(1)

    elif vendor_key in ("cisco", "cisco_ucs"):
        m_cs = re.search(r"\bVersion\s+([0-9A-Za-z()._-]+)", descr, re.I)
        if m_cs:
            out["firmware_version"] = m_cs.group(1).rstrip(",")
        m_cmod = re.search(
            r"\b("
            r"WS-C\d+[A-Za-z0-9-]*"
            r"|C(?:1\d{3}|2\d{3}|3\d{3}|4\d{3}|6\d{3}|8\d{3}|9\d{3})[A-Za-z0-9-]*"
            r"|ISR\d+[A-Za-z0-9/-]*"
            r"|ASR\d+[A-Za-z0-9/-]*"
            r"|ASA\d+[A-Za-z0-9-]*"
            r"|FPR-?\d+[A-Za-z0-9-]*"
            r"|N\dK-[A-Za-z0-9-]+"
            r"|SG\d{3}[A-Za-z0-9-]*"
            r"|CBS\d{3}[A-Za-z0-9-]*"
            r"|SX\d{3}[A-Za-z0-9-]*"
            r"|SF\d{3}[A-Za-z0-9-]*"
            r"|RV\d{3}[A-Za-z0-9-]*"
            r"|UCSC?-[A-Za-z0-9-]+"
            r"|UCS-[A-Za-z0-9-]+"
            r"|Nexus\s*\d+[A-Za-z0-9-]*"
            r"|Catalyst\s+\d+[A-Za-z0-9-]*"
            r")\b",
            descr,
            re.I,
        )
        if m_cmod:
            out["hardware_model"] = m_cmod.group(1)

    elif vendor_key in ("apc", "cyberpower", "eaton", "ups") or any(
        kw in descr.lower() for kw in ("apc ", "smart-ups", "back-ups", "ap96")
    ):
        m_mn = re.search(r"\bMN:([^\s)]+)", descr)
        m_pf = re.search(r"\bPF:([^\s)]+)", descr)
        m_sn = re.search(r"\bSN:([^\s)]+)", descr)
        if m_mn:
            out["hardware_model"] = m_mn.group(1).strip()
        else:
            m_ups = re.search(r"\b((?:Smart|Back)-UPS(?:\s+[A-Za-z0-9-]+){0,3})", descr, re.I)
            if m_ups:
                out["hardware_model"] = m_ups.group(1).strip()
        if m_pf:
            out["firmware_version"] = m_pf.group(1).strip()
        if m_sn:
            out["serial_number"] = m_sn.group(1).strip()

    # Extract Linux kernel + architecture from sysDescr regardless of vendor
    m_linux = re.search(
        r"\bLinux\s+(?:[A-Za-z][A-Za-z0-9._-]*\s+)?(\d+\.\d+\.\d+[^\s,]*)(?:\s+(al\d+|aarch64|arm64|armv7l|x86_64|amd64|mips(?:64)?))?",
        descr,
    )
    if m_linux:
        kernel = m_linux.group(1)
        arch = m_linux.group(2)
        out["os_kernel"] = f"Linux {kernel} ({arch})" if arch else f"Linux {kernel}"

    return out


def _extract_ip_and_mac(
    target: str,
    ip_addr_table: Dict[str, str],
    if_phys: Dict[str, str],
    if_names: Dict[str, str],
    if_oper: Dict[str, str],
    lldp_loc_chassis: str = "",
    bridge_mac: str = "",
) -> Tuple[str, str, List[Dict[str, Any]]]:
    """Resolves primary device MAC, target subnet CIDR, and non-loopback IPv4 addresses."""
    ips_seen: Set[str] = set()
    for k in ip_addr_table.keys():
        if "." in k and k.split(".", 1)[0] in ("1", "2", "3"):
            ips_seen.add(k.split(".", 1)[1])

    ip_addresses: List[Dict[str, Any]] = []
    target_subnet_cidr = ""
    target_if_idx = 0

    for ip_str in ips_seen:
        try:
            ip_obj = ipaddress.IPv4Address(ip_str)
        except ValueError:
            continue
        if ip_obj.is_loopback:
            continue

        mask = (ip_addr_table.get(f"3.{ip_str}") or "").strip()
        if_idx = _to_int(ip_addr_table.get(f"2.{ip_str}"), 0)
        if_name = (if_names.get(str(if_idx)) or "").strip()
        mac_for_if = _normalize_mac(if_phys.get(str(if_idx))) or ""

        cidr = ""
        if mask:
            try:
                net_obj = ipaddress.IPv4Network(f"{ip_str}/{mask}", strict=False)
                cidr = str(net_obj)
            except ValueError:
                cidr = ""

        if ip_str == target:
            target_subnet_cidr = cidr
            target_if_idx = if_idx

        ip_addresses.append(
            {
                "ip": ip_str,
                "netmask": mask,
                "cidr": cidr,
                "if_index": if_idx,
                "if_name": if_name,
                "mac_address": mac_for_if,
            }
        )

    ip_addresses.sort(key=lambda item: int(ipaddress.IPv4Address(item["ip"])))

    if not target_subnet_cidr:
        try:
            target_ip_obj = ipaddress.IPv4Address(target)
            for item in ip_addresses:
                if item["cidr"] and target_ip_obj in ipaddress.IPv4Network(item["cidr"], strict=False):
                    target_subnet_cidr = item["cidr"]
                    if not target_if_idx:
                        target_if_idx = int(item["if_index"] or 0)
                    break
        except ValueError:
            pass

    def _is_loopback_name(idx_str: str) -> bool:
        nm = (if_names.get(idx_str) or "").strip().lower()
        return nm in ("lo", "loopback", "null0")

    primary_mac: Optional[str] = None
    if target_if_idx > 0 and not _is_loopback_name(str(target_if_idx)):
        primary_mac = _normalize_mac(if_phys.get(str(target_if_idx)))

    sorted_if_keys = sorted(if_phys.keys(), key=lambda x: int(x) if x.isdigit() else 999999)
    if not primary_mac:
        for k in sorted_if_keys:
            if _is_loopback_name(k):
                continue
            oper_raw = (if_oper.get(k) or "").strip().lower()
            is_up = _to_int(oper_raw, 2) == 1 or oper_raw.startswith("up")
            if is_up:
                candidate = _normalize_mac(if_phys.get(k))
                if candidate:
                    primary_mac = candidate
                    break

    if not primary_mac:
        for k in sorted_if_keys:
            if _is_loopback_name(k):
                continue
            candidate = _normalize_mac(if_phys.get(k))
            if candidate:
                primary_mac = candidate
                break

    if not primary_mac:
        primary_mac = _normalize_mac(lldp_loc_chassis) or _normalize_mac(bridge_mac)

    return (primary_mac or "", target_subnet_cidr, ip_addresses)


def _parse_lm_sensors(lm_data: Dict[str, str]) -> Tuple[Optional[float], List[Dict[str, Any]]]:
    """Parses temperature, fan RPM, and voltage sensors from LM-SENSORS-MIB (1.3.6.1.4.1.2021.13.16)."""
    sensors: List[Dict[str, Any]] = []
    temp_celsius: Optional[float] = None
    if not lm_data:
        return (temp_celsius, sensors)

    # Support both .13.16 (keys 2.1.2.<idx>) and direct .2.1 (keys 2.<idx>) formats
    def _collect_table(sub_prefix: str, short_mode: bool = False) -> Dict[str, Tuple[str, str]]:
        name_pfx = "2." if short_mode else f"{sub_prefix}.2."
        val_pfx = "3." if short_mode else f"{sub_prefix}.3."
        indices = {
            k[len(name_pfx) :]
            for k in lm_data.keys()
            if k.startswith(name_pfx) and k[len(name_pfx) :]
        }
        rows: Dict[str, Tuple[str, str]] = {}
        for idx in sorted(indices, key=lambda x: int(x) if x.isdigit() else 999999):
            rows[idx] = (lm_data.get(f"{name_pfx}{idx}", ""), lm_data.get(f"{val_pfx}{idx}", ""))
        return rows

    temp_rows = _collect_table("2.1") or (
        _collect_table("2.1", short_mode=True) if any(k.startswith("2.") and not k.startswith("2.1.") for k in lm_data) else {}
    )
    for t_idx, (t_name, raw_val) in temp_rows.items():
        raw_mdeg = _to_float(raw_val, 0.0)
        deg_c = round(raw_mdeg / 1000.0, 1) if raw_mdeg > 200 else round(raw_mdeg, 1)
        if 0 < deg_c < 150:
            if temp_celsius is None:
                temp_celsius = deg_c
            sensors.append(
                {
                    "name": t_name or f"Temp #{t_idx}",
                    "category": "Temperature",
                    "value": f"{deg_c} °C",
                    "status": "warning" if deg_c >= 80 else "ok",
                }
            )

    for f_idx, (f_name, raw_val) in _collect_table("3.1").items():
        rpm = _to_int(raw_val, -1)
        if rpm >= 0:
            sensors.append(
                {
                    "name": f_name or f"Fan #{f_idx}",
                    "category": "Fan",
                    "value": f"{rpm} RPM",
                    "status": "warning" if rpm == 0 else "ok",
                }
            )

    for v_idx, (v_name, raw_val) in _collect_table("4.1").items():
        mv = _to_float(raw_val, -1.0)
        if mv >= 0:
            volts = round(mv / 1000.0, 2)
            sensors.append(
                {
                    "name": v_name or f"Voltage #{v_idx}",
                    "category": "Voltage",
                    "value": f"{volts:.2f} V",
                    "status": "ok",
                }
            )

    return (temp_celsius, sensors)


_APC_OUTPUT_STATUS_MAP: Dict[int, str] = {
    1: "Unknown",
    2: "On Line",
    3: "On Battery",
    4: "On Smart Boost",
    5: "Timed Sleeping",
    6: "Software Bypass",
    7: "Off",
    8: "Rebooting",
    9: "Switched Bypass",
    10: "Hardware Failure Bypass",
    11: "Sleeping Until Power Return",
    12: "On Smart Trim",
    13: "Eco Mode",
    14: "Hot Standby",
    15: "On Battery Test",
}

_RFC_OUTPUT_SOURCE_MAP: Dict[int, str] = {
    1: "Other",
    2: "None (Off)",
    3: "On Line",
    4: "Bypass",
    5: "On Battery",
    6: "On Smart Boost",
    7: "On Smart Trim",
}

_APC_BATT_STATUS_MAP: Dict[int, str] = {
    1: "Unknown",
    2: "Normal",
    3: "Low",
    4: "Fault",
}

_RFC_BATT_STATUS_MAP: Dict[int, str] = {
    1: "Unknown",
    2: "Normal",
    3: "Low",
    4: "Depleted",
}

_APC_TRANSFER_REASON_MAP: Dict[int, str] = {
    1: "No Transfer",
    2: "High Line Voltage",
    3: "Brownout",
    4: "Blackout",
    5: "Small Momentary Sag",
    6: "Deep Momentary Sag",
    7: "Small Momentary Spike",
    8: "Large Momentary Spike",
    9: "Self-Test",
    10: "Rate of Voltage Change",
}

_APC_TEST_RESULT_MAP: Dict[int, str] = {
    1: "Passed",
    2: "Failed",
    3: "Invalid",
    4: "In Progress",
}

_APC_CALIBRATION_RESULT_MAP: Dict[int, str] = {
    1: "Passed",
    2: "Invalid",
    3: "In Progress",
}


def _parse_ups_telemetry(
    apc_ident: Dict[str, str],
    apc_batt: Dict[str, str],
    apc_in: Dict[str, str],
    apc_out: Dict[str, str],
    apc_test: Dict[str, str],
    std_ups: Dict[str, str],
) -> Dict[str, Any]:
    """Parses APC PowerNet-UPS-MIB (.318.1.1.1.{1,2,3,4,7}) and RFC 1628 UPS-MIB (.33.1) telemetry."""

    def _first_valid(candidates: List[Tuple[Optional[str], float]], min_val: float = 0.0) -> Optional[float]:
        for raw, scale in candidates:
            if raw is None or str(raw).strip() == "":
                continue
            val = _to_float(raw, -99999.0)
            if val >= min_val:
                return round(val * scale, 1)
        return None

    def _first_str(*vals: Optional[str]) -> str:
        for v in vals:
            s = str(v or "").strip()
            if s and "No Such" not in s:
                return s
        return ""

    hardware_model = _first_str(apc_ident.get("1.1.0"), std_ups.get("1.2.0"))
    firmware_version = _first_str(
        apc_ident.get("2.1.0"), std_ups.get("1.3.0"), std_ups.get("1.4.0")
    )
    serial_number = _first_str(apc_ident.get("2.3.0"))
    sku = _first_str(apc_ident.get("2.5.0"))
    manufacture_date = _first_str(apc_ident.get("2.2.0"))

    # Operating status
    out_status_code = _to_int(apc_out.get("1.1.0"), 0)
    output_status = ""
    on_battery = False
    if out_status_code > 0:
        output_status = _APC_OUTPUT_STATUS_MAP.get(out_status_code, f"Status #{out_status_code}")
        on_battery = out_status_code in (3, 15)
    elif std_ups.get("4.1.0"):
        rfc_code = _to_int(std_ups.get("4.1.0"), 0)
        output_status = _RFC_OUTPUT_SOURCE_MAP.get(rfc_code, f"Source #{rfc_code}")
        on_battery = rfc_code == 5

    # Battery metrics
    batt_status_code = _to_int(apc_batt.get("1.1.0"), 0)
    battery_status = ""
    if batt_status_code > 0:
        battery_status = _APC_BATT_STATUS_MAP.get(batt_status_code, f"Status #{batt_status_code}")
    elif std_ups.get("2.1.0"):
        rfc_batt = _to_int(std_ups.get("2.1.0"), 0)
        battery_status = _RFC_BATT_STATUS_MAP.get(rfc_batt, f"Status #{rfc_batt}")

    replace_code = _to_int(apc_batt.get("2.4.0"), 0)
    battery_replace_needed = replace_code == 2

    battery_charge_pct = _first_valid(
        [(apc_batt.get("3.1.0"), 0.1), (apc_batt.get("2.1.0"), 1.0), (std_ups.get("2.4.0"), 1.0)]
    )
    battery_temp_c = _first_valid(
        [(apc_batt.get("3.2.0"), 0.1), (apc_batt.get("2.2.0"), 1.0), (std_ups.get("2.7.0"), 1.0)],
        min_val=0.1,
    )

    runtime_remaining_sec: Optional[int] = None
    if apc_batt.get("2.3.0") is not None:
        ticks = _parse_timeticks(apc_batt.get("2.3.0"))
        if ticks > 0 or str(apc_batt.get("2.3.0")).strip().isdigit():
            runtime_remaining_sec = ticks // 100
    if runtime_remaining_sec is None and std_ups.get("2.3.0") is not None:
        mins = _to_int(std_ups.get("2.3.0"), -1)
        if mins >= 0:
            runtime_remaining_sec = mins * 60

    time_on_battery_sec = 0
    if apc_batt.get("1.2.0") is not None:
        time_on_battery_sec = _parse_timeticks(apc_batt.get("1.2.0")) // 100
    elif std_ups.get("2.2.0") is not None:
        time_on_battery_sec = max(0, _to_int(std_ups.get("2.2.0"), 0))

    battery_voltage_v = _first_valid(
        [(apc_batt.get("3.4.0"), 0.1), (apc_batt.get("2.8.0"), 1.0), (std_ups.get("2.5.0"), 0.1)]
    )
    battery_nominal_voltage_v = _first_valid([(apc_batt.get("2.7.0"), 1.0)], min_val=1.0)
    last_replace_date = _first_str(apc_batt.get("1.3.0"))
    external_battery_packs = (
        _to_int(apc_batt.get("2.5.0"), 0) if apc_batt.get("2.5.0") is not None else None
    )
    bad_battery_packs = (
        _to_int(apc_batt.get("2.6.0"), 0) if apc_batt.get("2.6.0") is not None else None
    )

    # Utility input
    input_voltage_v = _first_valid(
        [(apc_in.get("3.1.0"), 0.1), (apc_in.get("2.1.0"), 1.0), (std_ups.get("3.3.1.3.1"), 1.0)]
    )
    input_max_voltage_v = _first_valid([(apc_in.get("3.2.0"), 0.1), (apc_in.get("2.2.0"), 1.0)])
    input_min_voltage_v = _first_valid([(apc_in.get("3.3.0"), 0.1), (apc_in.get("2.3.0"), 1.0)])
    input_frequency_hz = _first_valid(
        [(apc_in.get("3.4.0"), 0.1), (apc_in.get("2.4.0"), 1.0), (std_ups.get("3.3.1.2.1"), 0.1)]
    )
    transfer_code = _to_int(apc_in.get("2.5.0"), 0)
    last_transfer_reason = (
        _APC_TRANSFER_REASON_MAP.get(transfer_code, f"Cause #{transfer_code}")
        if transfer_code > 0
        else ""
    )

    # Output power & load
    output_voltage_v = _first_valid(
        [(apc_out.get("3.1.0"), 0.1), (apc_out.get("2.1.0"), 1.0), (std_ups.get("4.4.1.2.1"), 1.0)]
    )
    output_frequency_hz = _first_valid(
        [(apc_out.get("3.2.0"), 0.1), (apc_out.get("2.2.0"), 1.0), (std_ups.get("4.2.0"), 0.1)]
    )
    output_load_pct = _first_valid(
        [(apc_out.get("3.3.0"), 0.1), (apc_out.get("2.3.0"), 1.0), (std_ups.get("4.4.1.5.1"), 1.0)]
    )
    output_current_a = _first_valid(
        [(apc_out.get("3.4.0"), 0.1), (apc_out.get("2.4.0"), 1.0), (std_ups.get("4.4.1.3.1"), 0.1)]
    )
    output_watts = _first_valid([(apc_out.get("2.8.0"), 1.0), (std_ups.get("4.4.1.4.1"), 1.0)])
    output_va = _first_valid([(apc_out.get("2.9.0"), 1.0)])
    raw_energy = _first_valid([(apc_out.get("2.10.0"), 1.0)], min_val=0.1)
    energy_kwh = raw_energy if raw_energy is not None and raw_energy > 0 else None

    # Diagnostics & alarms
    test_code = _to_int(apc_test.get("2.3.0"), 0)
    self_test_result = _APC_TEST_RESULT_MAP.get(test_code, "") if test_code > 0 else ""
    self_test_date = _first_str(apc_test.get("2.4.0"))
    cal_code = _to_int(apc_test.get("2.6.0"), 0)
    calibration_result = _APC_CALIBRATION_RESULT_MAP.get(cal_code, "") if cal_code > 0 else ""
    calibration_date = _first_str(apc_test.get("2.7.0"))
    alarms_present = _to_int(std_ups.get("6.1.0"), 0) if std_ups.get("6.1.0") is not None else 0

    return {
        "hardware_model": hardware_model,
        "firmware_version": firmware_version,
        "serial_number": serial_number,
        "sku": sku,
        "manufacture_date": manufacture_date,
        "output_status": output_status,
        "output_status_code": out_status_code,
        "on_battery": on_battery,
        "battery_status": battery_status,
        "battery_replace_needed": battery_replace_needed,
        "battery_charge_pct": battery_charge_pct,
        "battery_temp_c": battery_temp_c,
        "runtime_remaining_sec": runtime_remaining_sec,
        "time_on_battery_sec": time_on_battery_sec,
        "battery_voltage_v": battery_voltage_v,
        "battery_nominal_voltage_v": battery_nominal_voltage_v,
        "last_replace_date": last_replace_date,
        "external_battery_packs": external_battery_packs,
        "bad_battery_packs": bad_battery_packs,
        "input_voltage_v": input_voltage_v,
        "input_max_voltage_v": input_max_voltage_v,
        "input_min_voltage_v": input_min_voltage_v,
        "input_frequency_hz": input_frequency_hz,
        "last_transfer_reason": last_transfer_reason,
        "output_voltage_v": output_voltage_v,
        "output_frequency_hz": output_frequency_hz,
        "output_load_pct": output_load_pct,
        "output_current_a": output_current_a,
        "output_watts": output_watts,
        "output_va": output_va,
        "energy_kwh": energy_kwh,
        "self_test_result": self_test_result,
        "self_test_date": self_test_date,
        "calibration_result": calibration_result,
        "calibration_date": calibration_date,
        "alarms_present": alarms_present,
    }


def _parse_printer_supplies(prt_mib: Dict[str, str]) -> List[Dict[str, Any]]:
    """Extracts toner/drum/ink supply levels from Printer-MIB::prtMarkerSuppliesTable (11.1.1.*)."""
    supplies: List[Dict[str, Any]] = []
    if not prt_mib:
        return supplies
    indices = {
        k[len("11.1.1.6.") :]
        for k in prt_mib.keys()
        if k.startswith("11.1.1.6.") and k[len("11.1.1.6.") :]
    }
    for s_idx in sorted(indices):
        descr = (prt_mib.get(f"11.1.1.6.{s_idx}") or "").strip()
        if not descr:
            continue
        max_cap = _to_int(prt_mib.get(f"11.1.1.8.{s_idx}"), 0)
        level = _to_int(prt_mib.get(f"11.1.1.9.{s_idx}"), -1)
        pct: Optional[float] = None
        if max_cap > 0 and level >= 0:
            pct = round(min(100.0, max(0.0, (level / max_cap) * 100.0)), 1)
        supplies.append(
            {
                "name": descr,
                "level": level,
                "max_capacity": max_cap,
                "pct": pct,
            }
        )
    return supplies[:16]


def _opt_int(val: Optional[str]) -> Optional[int]:
    """Parses an optional integer SNMP scalar/column, returning None when absent or non-numeric."""
    if val is None:
        return None
    s = str(val).strip().strip('"')
    if not s or "No Such" in s or "End of MIB" in s or "Wrong Type" in s:
        return None
    token = s.split()[0]
    m_enum = re.search(r"\((-?\d+)\)", s)
    try:
        return int(float(token))
    except ValueError:
        if m_enum:
            return int(m_enum.group(1))
        return None


def _opt_float(val: Optional[str]) -> Optional[float]:
    """Parses an optional float SNMP scalar/column, returning None when absent or non-numeric."""
    if val is None:
        return None
    s = str(val).strip().strip('"')
    if not s or "No Such" in s or "End of MIB" in s or "Wrong Type" in s:
        return None
    token = s.split()[0]
    try:
        return float(token)
    except ValueError:
        return None


def _clamp_pct(val: Optional[float]) -> Optional[float]:
    """Validates a percentage value in 0..100, returning None for sentinel/out-of-range values."""
    if val is None or val < 0.0 or val > 100.0:
        return None
    return round(val, 1)


def _parse_truth_bool(val: Optional[str]) -> Optional[bool]:
    """Parses SMIv2 TruthValue (1=true, 2=false) or boolean string representations."""
    if val is None:
        return None
    s = str(val).strip().strip('"').lower()
    if not s or "no such" in s:
        return None
    if s in ("1", "true", "true(1)", "up", "up(1)", "enabled"):
        return True
    if s in ("2", "0", "false", "false(2)", "down", "down(2)", "disabled"):
        return False
    return None


def _decode_mac_from_oid_parts(parts: List[str]) -> Optional[str]:
    """Converts 6 decimal SNMP index octets into a validated unicast aa:bb:cc:dd:ee:ff MAC."""
    if len(parts) < 6:
        return None
    octets: List[str] = []
    for p in parts[:6]:
        if not p.isdigit():
            return None
        num = int(p)
        if num < 0 or num > 255:
            return None
        octets.append(f"{num:02x}")
    mac = ":".join(octets)
    if mac in ("00:00:00:00:00:00", "ff:ff:ff:ff:ff:ff"):
        return None
    if int(octets[0], 16) & 1:
        return None
    return mac


def _freq_to_channel(freq_mhz: Optional[int]) -> Optional[int]:
    """Converts an IEEE 802.11 center frequency in MHz to its channel number."""
    if freq_mhz is None or freq_mhz <= 0:
        return None
    if freq_mhz == 2484:
        return 14
    if 2412 <= freq_mhz <= 2472 and (freq_mhz - 2407) % 5 == 0:
        return (freq_mhz - 2407) // 5
    if 5000 <= freq_mhz <= 5925 and (freq_mhz - 5000) % 5 == 0:
        return (freq_mhz - 5000) // 5
    if freq_mhz == 5935:
        return 2
    if 5955 <= freq_mhz <= 7115 and (freq_mhz - 5950) % 5 == 0:
        return (freq_mhz - 5950) // 5
    return None


def _infer_wireless_band(
    radio_raw: str = "", channel: Optional[int] = None, freq_mhz: Optional[int] = None
) -> str:
    """Infers frequency band (2.4 GHz, 5 GHz, 6 GHz), evaluating radio_raw and freq_mhz before channel."""
    r = (radio_raw or "").strip().lower()
    if r:
        if any(tok in r for tok in ("6e", "6g", "6ghz", "6 ghz", "wifi6e")):
            return "6 GHz"
        if any(tok in r for tok in ("ng", "2.4", "2g", "2ghz", "2 ghz", "11b", "11g")):
            return "2.4 GHz"
        if any(tok in r for tok in ("na", "5g", "5ghz", "5 ghz", "11a", "11ac")):
            return "5 GHz"

    if freq_mhz is not None and freq_mhz > 0:
        if 2400 <= freq_mhz <= 2500:
            return "2.4 GHz"
        if 4900 <= freq_mhz <= 5925:
            return "5 GHz"
        if 5926 <= freq_mhz <= 7200:
            return "6 GHz"

    if channel is not None and channel > 0:
        if 1 <= channel <= 14:
            return "2.4 GHz"
        if 32 <= channel <= 177:
            return "5 GHz"

    return (radio_raw or "").strip() or "Wireless"


def _is_wireless_interface(if_type: int, name: str, descr: str = "") -> bool:
    """Identifies IEEE 802.11 / wireless radio interfaces from IF-MIB type, name, or description."""
    if _is_loopback_interface(name, descr):
        return False
    if if_type == 71:  # ieee80211
        return True
    nm = (name or "").strip().lower()
    if re.match(r"^(?:ath|wifi|ra|rai|rax|wlan|wl|dot11radio|vwire)\d+", nm):
        return True
    ds = (descr or "").strip().lower()
    if any(kw in ds for kw in ("802.11", "wireless", "wlan")):
        return True
    return False


def _has_wireless_ap_hint(sys_descr: str, sys_name: str = "") -> bool:
    """Checks sysDescr/sysName for dedicated wireless AP/bridge keywords."""
    combined = f"{sys_descr or ''} {sys_name or ''}".lower()
    return bool(
        re.search(
            r"(?:^|[^a-z0-9])(uap|u6(?:\+|[\s-]|$)|u7(?:\+|[\s-]|$)|nanohd|flexhd|beaconhd|iw-hd|uk-ultra|uwb|"
            r"airmax|nanobeam|powerbeam|litebeam|airfiber|access point|wireless ap|eap\d+|aironet|iap-\d+|ruckus)",
            combined,
        )
    )


def _table_indices(walk_map: Dict[str, str], col_prefixes: Tuple[str, ...]) -> List[str]:
    """Collects unique table row index suffixes sorted naturally."""
    idx_set: Set[str] = set()
    for k in walk_map.keys():
        if "." not in k:
            continue
        col, idx = k.split(".", 1)
        if idx and col in col_prefixes:
            idx_set.add(idx)

    def _sort_key(item: str) -> Tuple[int, Any]:
        parts = item.split(".")
        if all(p.isdigit() for p in parts):
            return (0, tuple(int(p) for p in parts))
        return (1, item)

    return sorted(idx_set, key=_sort_key)


def _parse_unifi_wireless(
    ubnt_radio: Dict[str, str],
    ubnt_vap: Dict[str, str],
    ubnt_sys: Dict[str, str],
) -> Optional[Dict[str, Any]]:
    """Parses UBNT-UniFi-MIB unifiRadioTable, unifiVapTable, and unifiApSystem."""
    if not ubnt_radio and not ubnt_vap:
        return None

    radios: List[Dict[str, Any]] = []
    for rid in _table_indices(ubnt_radio, ("1", "2", "3", "6")):
        r_name = (ubnt_radio.get(f"2.{rid}") or "").strip() or f"radio{rid}"
        r_code = (ubnt_radio.get(f"3.{rid}") or "").strip()
        rx_pkt = _parse_counter_int(ubnt_radio.get(f"4.{rid}"))
        tx_pkt = _parse_counter_int(ubnt_radio.get(f"5.{rid}"))
        cu_total = _clamp_pct(_opt_float(ubnt_radio.get(f"6.{rid}")))
        cu_rx = _clamp_pct(_opt_float(ubnt_radio.get(f"7.{rid}")))
        cu_tx = _clamp_pct(_opt_float(ubnt_radio.get(f"8.{rid}")))
        cu_other = _clamp_pct(_opt_float(ubnt_radio.get(f"9.{rid}")))
        radios.append(
            {
                "index": rid,
                "name": r_name,
                "radio_code": r_code,
                "band": _infer_wireless_band(r_code, None, None),
                "channel": None,
                "ext_channel": None,
                "freq_mhz": None,
                "channel_width_mhz": None,
                "tx_power_dbm": None,
                "clients": 0,
                "ssid_count": 0,
                "ssids": [],
                "is_up": True,
                "cu_total_pct": cu_total,
                "cu_self_rx_pct": cu_rx,
                "cu_self_tx_pct": cu_tx,
                "cu_other_bss_pct": cu_other,
                "noise_floor_dbm": None,
                "ccq_pct": None,
                "signal_dbm": None,
                "rx_packets": rx_pkt,
                "tx_packets": tx_pkt,
                "mode": "Access Point",
            }
        )

    vaps: List[Dict[str, Any]] = []
    for vid in _table_indices(ubnt_vap, ("1", "2", "4", "6", "7")):
        raw_essid = (ubnt_vap.get(f"6.{vid}") or "").strip()
        usage = (ubnt_vap.get(f"23.{vid}") or "user").strip().lower() or "user"
        if not raw_essid and usage != "vwire":
            continue
        essid = raw_essid or "Mesh Backhaul"
        bssid = _normalize_mac(ubnt_vap.get(f"2.{vid}")) or ""
        ccq_raw = _opt_float(ubnt_vap.get(f"3.{vid}"))
        ccq_pct: Optional[float] = None
        if ccq_raw is not None:
            if 100.0 < ccq_raw <= 1000.0:
                ccq_pct = round(ccq_raw / 10.0, 1)
            elif 0.0 < ccq_raw <= 100.0:
                ccq_pct = round(ccq_raw, 1)

        chan_raw = _opt_int(ubnt_vap.get(f"4.{vid}"))
        channel = chan_raw if chan_raw is not None and chan_raw > 0 else None
        ext_raw = _opt_int(ubnt_vap.get(f"5.{vid}"))
        ext_channel = ext_raw if ext_raw is not None and ext_raw > 0 else None
        if_name = (ubnt_vap.get(f"7.{vid}") or "").strip()
        clients = max(0, _to_int(ubnt_vap.get(f"8.{vid}"), 0))
        r_code = (ubnt_vap.get(f"9.{vid}") or "").strip()
        rx_bytes = _parse_counter_int(ubnt_vap.get(f"10.{vid}"))
        rx_crypts = _parse_counter_int(ubnt_vap.get(f"11.{vid}"))
        rx_dropped = _parse_counter_int(ubnt_vap.get(f"12.{vid}"))
        rx_errors = _parse_counter_int(ubnt_vap.get(f"13.{vid}"))
        rx_frags = _parse_counter_int(ubnt_vap.get(f"14.{vid}"))
        rx_packets = _parse_counter_int(ubnt_vap.get(f"15.{vid}"))
        tx_bytes = _parse_counter_int(ubnt_vap.get(f"16.{vid}"))
        tx_dropped = _parse_counter_int(ubnt_vap.get(f"17.{vid}"))
        tx_errors = _parse_counter_int(ubnt_vap.get(f"18.{vid}"))
        tx_packets = _parse_counter_int(ubnt_vap.get(f"19.{vid}"))
        tx_retries = _parse_counter_int(ubnt_vap.get(f"20.{vid}"))
        txp_raw = _opt_int(ubnt_vap.get(f"21.{vid}"))
        tx_power_dbm = txp_raw if (txp_raw is not None and 1 <= txp_raw <= 50) else None
        up_flag = _parse_truth_bool(ubnt_vap.get(f"22.{vid}"))
        is_up = True if up_flag is None else up_flag

        vaps.append(
            {
                "index": vid,
                "ssid": essid,
                "bssid": bssid,
                "interface_name": if_name,
                "if_index": None,
                "radio_code": r_code,
                "band": _infer_wireless_band(r_code, channel, None),
                "channel": channel,
                "ext_channel": ext_channel,
                "freq_mhz": None,
                "tx_power_dbm": tx_power_dbm,
                "clients": clients,
                "up": is_up,
                "usage": usage,
                "ccq_pct": ccq_pct,
                "rx_bytes": rx_bytes,
                "tx_bytes": tx_bytes,
                "rx_packets": rx_packets,
                "tx_packets": tx_packets,
                "rx_errors": rx_errors,
                "tx_errors": tx_errors,
                "rx_dropped": rx_dropped,
                "tx_dropped": tx_dropped,
                "rx_crypts": rx_crypts,
                "rx_frags": rx_frags,
                "tx_retries": tx_retries,
                "rx_bps": None,
                "tx_bps": None,
            }
        )

    if not radios and vaps:
        synth_groups: Dict[Tuple[str, str], List[Dict[str, Any]]] = {}
        for v in vaps:
            key = (v.get("radio_code") or "", v.get("band") or "Wireless")
            synth_groups.setdefault(key, []).append(v)
        for idx_num, ((r_code, band), group_vaps) in enumerate(synth_groups.items(), start=1):
            first_v = group_vaps[0]
            radios.append(
                {
                    "index": str(idx_num),
                    "name": first_v.get("interface_name") or (r_code or band),
                    "radio_code": r_code,
                    "band": band,
                    "channel": None,
                    "ext_channel": None,
                    "freq_mhz": None,
                    "channel_width_mhz": None,
                    "tx_power_dbm": None,
                    "clients": 0,
                    "ssid_count": 0,
                    "ssids": [],
                    "is_up": True,
                    "cu_total_pct": None,
                    "cu_self_rx_pct": None,
                    "cu_self_tx_pct": None,
                    "cu_other_bss_pct": None,
                    "noise_floor_dbm": None,
                    "ccq_pct": None,
                    "signal_dbm": None,
                    "rx_packets": None,
                    "tx_packets": None,
                    "mode": "Access Point",
                }
            )

    for rad in radios:
        matched_vaps = [
            v
            for v in vaps
            if (rad["radio_code"] and v.get("radio_code") == rad["radio_code"])
            or (not rad["radio_code"] and v.get("band") == rad["band"])
            or (rad["name"] and v.get("interface_name") == rad["name"])
        ]
        if matched_vaps:
            rad["clients"] = sum(int(v.get("clients") or 0) for v in matched_vaps)
            ssids_seen: List[str] = []
            for v in matched_vaps:
                if v["ssid"] and v["ssid"] not in ssids_seen:
                    ssids_seen.append(v["ssid"])
            rad["ssids"] = ssids_seen
            rad["ssid_count"] = len(ssids_seen)
            rad["is_up"] = any(bool(v.get("up", True)) for v in matched_vaps)
            for v in matched_vaps:
                if rad["channel"] is None and v.get("channel") is not None:
                    rad["channel"] = v["channel"]
                if rad["ext_channel"] is None and v.get("ext_channel") is not None:
                    rad["ext_channel"] = v["ext_channel"]
                if rad["tx_power_dbm"] is None and v.get("tx_power_dbm") is not None:
                    rad["tx_power_dbm"] = v["tx_power_dbm"]
            if rad["band"] in ("Wireless", "", None):
                rad["band"] = _infer_wireless_band(rad.get("radio_code", ""), rad.get("channel"), None)
            ccq_vals = [float(v["ccq_pct"]) for v in matched_vaps if v.get("ccq_pct") is not None]
            if ccq_vals and rad["ccq_pct"] is None:
                rad["ccq_pct"] = round(sum(ccq_vals) / len(ccq_vals), 1)

    if not radios and not vaps:
        return None

    isolated_raw = (ubnt_sys.get("2.0") or "").strip().lower()
    is_isolated: Optional[bool] = None
    if isolated_raw in ("1", "true", "true(1)"):
        is_isolated = True
    elif isolated_raw in ("2", "0", "false", "false(2)"):
        is_isolated = False

    return {
        "source_mibs": ["UBNT-UniFi-MIB"],
        "mode": "Access Point",
        "is_isolated": is_isolated,
        "radios": radios,
        "vaps": vaps,
        "stations": [],
    }


def _parse_airmax_wireless(
    air_radio: Dict[str, str],
    air_wlstat: Dict[str, str],
    air_sta: Dict[str, str],
) -> Optional[Dict[str, Any]]:
    """Parses UBNT-AirMAX-MIB ubntRadioTable, ubntWlStatTable, and ubntStaTable."""
    if not air_radio and not air_wlstat and not air_sta:
        return None

    mode_map = {1: "Station", 2: "Access Point", 3: "AP Repeater", 4: "AP WDS"}
    radios: List[Dict[str, Any]] = []
    for rid in _table_indices(air_radio, ("1", "2", "4", "6")):
        mode_code = _opt_int(air_radio.get(f"2.{rid}"))
        mode_str = mode_map.get(mode_code or 0, "Wireless Radio")
        freq = _opt_int(air_radio.get(f"4.{rid}"))
        if freq is not None and freq <= 0:
            freq = None
        tx_pwr = _opt_int(air_radio.get(f"6.{rid}"))
        if tx_pwr is not None and (tx_pwr < -20 or tx_pwr > 60):
            tx_pwr = None
        chan = _freq_to_channel(freq)
        radios.append(
            {
                "index": rid,
                "name": f"airMAX Radio {rid}",
                "radio_code": mode_str,
                "band": _infer_wireless_band("", chan, freq),
                "channel": chan,
                "ext_channel": None,
                "freq_mhz": freq,
                "channel_width_mhz": None,
                "tx_power_dbm": tx_pwr,
                "clients": 0,
                "ssid_count": 0,
                "ssids": [],
                "is_up": True,
                "cu_total_pct": None,
                "cu_self_rx_pct": None,
                "cu_self_tx_pct": None,
                "cu_other_bss_pct": None,
                "noise_floor_dbm": None,
                "ccq_pct": None,
                "signal_dbm": None,
                "rx_packets": None,
                "tx_packets": None,
                "mode": mode_str,
            }
        )

    vaps: List[Dict[str, Any]] = []
    for wid in _table_indices(air_wlstat, ("1", "3", "5", "7", "15")):
        ssid = (air_wlstat.get(f"1.{wid}") or "").strip()
        bssid = _normalize_mac(air_wlstat.get(f"3.{wid}")) or ""
        sig = _opt_int(air_wlstat.get(f"5.{wid}"))
        if sig is not None and sig == 0:
            sig = None
        ccq = _clamp_pct(_opt_float(air_wlstat.get(f"7.{wid}")))
        noise = _opt_int(air_wlstat.get(f"8.{wid}"))
        if noise is not None and noise >= 0:
            noise = None
        chan_width = _opt_int(air_wlstat.get(f"14.{wid}"))
        sta_count = max(0, _to_int(air_wlstat.get(f"15.{wid}"), 0))

        ref_radio = radios[0] if radios else None
        if ref_radio is not None:
            ref_radio["clients"] = max(int(ref_radio.get("clients") or 0), sta_count)
            if ssid and ssid not in ref_radio["ssids"]:
                ref_radio["ssids"].append(ssid)
                ref_radio["ssid_count"] = len(ref_radio["ssids"])
            if chan_width and chan_width > 0:
                ref_radio["channel_width_mhz"] = chan_width
            if noise is not None:
                ref_radio["noise_floor_dbm"] = noise
            if ccq is not None:
                ref_radio["ccq_pct"] = ccq
            if sig is not None:
                ref_radio["signal_dbm"] = sig

        if ssid or bssid or sta_count > 0:
            vaps.append(
                {
                    "index": wid,
                    "ssid": ssid or "airMAX Link",
                    "bssid": bssid,
                    "interface_name": "ath0",
                    "if_index": None,
                    "radio_code": ref_radio["radio_code"] if ref_radio else "airMAX",
                    "band": ref_radio["band"] if ref_radio else "5 GHz",
                    "channel": ref_radio["channel"] if ref_radio else None,
                    "ext_channel": None,
                    "freq_mhz": ref_radio["freq_mhz"] if ref_radio else None,
                    "tx_power_dbm": ref_radio["tx_power_dbm"] if ref_radio else None,
                    "clients": sta_count,
                    "up": True,
                    "usage": "user",
                    "ccq_pct": ccq,
                    "rx_bytes": None,
                    "tx_bytes": None,
                    "rx_packets": None,
                    "tx_packets": None,
                    "rx_errors": None,
                    "tx_errors": None,
                    "rx_dropped": None,
                    "tx_dropped": None,
                    "rx_crypts": None,
                    "rx_frags": None,
                    "tx_retries": None,
                    "rx_bps": None,
                    "tx_bps": None,
                }
            )

    stations: List[Dict[str, Any]] = []
    for sid in _table_indices(air_sta, ("1", "2", "3", "11", "12")):
        mac = _normalize_mac(air_sta.get(f"1.{sid}")) or _decode_mac_from_oid_parts(sid.split(".")) or ""
        name = (air_sta.get(f"2.{sid}") or "").strip()
        sig = _opt_int(air_sta.get(f"3.{sid}"))
        noise = _opt_int(air_sta.get(f"4.{sid}"))
        tx_rate = _opt_int(air_sta.get(f"11.{sid}"))
        rx_rate = _opt_int(air_sta.get(f"12.{sid}"))
        snr = (sig - noise) if (sig is not None and noise is not None and sig < 0 and noise < 0) else None
        if mac or name:
            stations.append(
                {
                    "mac": mac,
                    "name": name or mac,
                    "ip": "",
                    "ssid": vaps[0]["ssid"] if vaps else "",
                    "interface_name": "ath0",
                    "signal_dbm": sig,
                    "noise_dbm": noise,
                    "snr_db": snr,
                    "tx_rate_bps": tx_rate,
                    "rx_rate_bps": rx_rate,
                    "rx_bytes": None,
                    "tx_bytes": None,
                    "uptime_sec": None,
                }
            )

    if not radios and not vaps and not stations:
        return None

    if stations and vaps and vaps[0]["clients"] == 0:
        vaps[0]["clients"] = len(stations)
    if stations and radios and radios[0]["clients"] == 0:
        radios[0]["clients"] = len(stations)

    return {
        "source_mibs": ["UBNT-AirMAX-MIB"],
        "mode": (radios[0]["mode"] if radios else "Wireless Bridge"),
        "is_isolated": None,
        "radios": radios,
        "vaps": vaps,
        "stations": stations[:128],
    }


def _parse_mikrotik_wireless(
    mt_ap: Dict[str, str],
    mt_stat: Dict[str, str],
    mt_rtab: Dict[str, str],
    if_names: Optional[Dict[str, str]] = None,
) -> Optional[Dict[str, Any]]:
    """Parses MIKROTIK-MIB mtxrWlApTable, mtxrWlStatTable, and mtxrWlRtabTable."""
    if not mt_ap and not mt_stat and not mt_rtab:
        return None

    radios: List[Dict[str, Any]] = []
    vaps: List[Dict[str, Any]] = []
    mode_label = "Access Point"

    ap_ids = _table_indices(mt_ap, ("4", "5", "6", "7", "8"))
    for idx in ap_ids:
        if_idx_num = _opt_int(idx.split(".")[0]) if "." in idx or idx.isdigit() else None
        if_name = (if_names or {}).get(str(idx), "") or f"wlan{idx}"
        ssid = (mt_ap.get(f"4.{idx}") or "").strip()
        bssid = _normalize_mac(mt_ap.get(f"5.{idx}")) or ""
        clients = max(0, _to_int(mt_ap.get(f"6.{idx}"), 0))
        freq = _opt_int(mt_ap.get(f"7.{idx}"))
        band_raw = (mt_ap.get(f"8.{idx}") or "").strip()
        noise = _opt_int(mt_ap.get(f"9.{idx}"))
        if noise is not None and noise >= 0:
            noise = None
        ccq = _clamp_pct(_opt_float(mt_ap.get(f"10.{idx}")))
        chan = _freq_to_channel(freq)
        band = _infer_wireless_band(band_raw, chan, freq)

        radios.append(
            {
                "index": idx,
                "name": if_name,
                "radio_code": band_raw or band,
                "band": band,
                "channel": chan,
                "ext_channel": None,
                "freq_mhz": freq,
                "channel_width_mhz": None,
                "tx_power_dbm": None,
                "clients": clients,
                "ssid_count": 1 if ssid else 0,
                "ssids": [ssid] if ssid else [],
                "is_up": True,
                "cu_total_pct": None,
                "cu_self_rx_pct": None,
                "cu_self_tx_pct": None,
                "cu_other_bss_pct": None,
                "noise_floor_dbm": noise,
                "ccq_pct": ccq,
                "signal_dbm": None,
                "rx_packets": None,
                "tx_packets": None,
                "mode": "Access Point",
            }
        )
        vaps.append(
            {
                "index": idx,
                "ssid": ssid or if_name,
                "bssid": bssid,
                "interface_name": if_name,
                "if_index": if_idx_num,
                "radio_code": band_raw or band,
                "band": band,
                "channel": chan,
                "ext_channel": None,
                "freq_mhz": freq,
                "tx_power_dbm": None,
                "clients": clients,
                "up": True,
                "usage": "user",
                "ccq_pct": ccq,
                "rx_bytes": None,
                "tx_bytes": None,
                "rx_packets": None,
                "tx_packets": None,
                "rx_errors": None,
                "tx_errors": None,
                "rx_dropped": None,
                "tx_dropped": None,
                "rx_crypts": None,
                "rx_frags": None,
                "tx_retries": None,
                "rx_bps": None,
                "tx_bps": None,
            }
        )

    if not ap_ids and mt_stat:
        mode_label = "Station"
        for idx in _table_indices(mt_stat, ("4", "5", "6", "7", "8")):
            if_idx_num = _opt_int(idx.split(".")[0]) if "." in idx or idx.isdigit() else None
            if_name = (if_names or {}).get(str(idx), "") or f"wlan{idx}"
            sig = _opt_int(mt_stat.get(f"4.{idx}"))
            ssid = (mt_stat.get(f"5.{idx}") or "").strip()
            bssid = _normalize_mac(mt_stat.get(f"6.{idx}")) or ""
            freq = _opt_int(mt_stat.get(f"7.{idx}"))
            band_raw = (mt_stat.get(f"8.{idx}") or "").strip()
            tx_ccq = _clamp_pct(_opt_float(mt_stat.get(f"9.{idx}")))
            chan = _freq_to_channel(freq)
            band = _infer_wireless_band(band_raw, chan, freq)
            radios.append(
                {
                    "index": idx,
                    "name": if_name,
                    "radio_code": band_raw or band,
                    "band": band,
                    "channel": chan,
                    "ext_channel": None,
                    "freq_mhz": freq,
                    "channel_width_mhz": None,
                    "tx_power_dbm": None,
                    "clients": 1 if bssid else 0,
                    "ssid_count": 1 if ssid else 0,
                    "ssids": [ssid] if ssid else [],
                    "is_up": True,
                    "cu_total_pct": None,
                    "cu_self_rx_pct": None,
                    "cu_self_tx_pct": None,
                    "cu_other_bss_pct": None,
                    "noise_floor_dbm": None,
                    "ccq_pct": tx_ccq,
                    "signal_dbm": sig,
                    "rx_packets": None,
                    "tx_packets": None,
                    "mode": "Station",
                }
            )
            vaps.append(
                {
                    "index": idx,
                    "ssid": ssid or if_name,
                    "bssid": bssid,
                    "interface_name": if_name,
                    "if_index": if_idx_num,
                    "radio_code": band_raw or band,
                    "band": band,
                    "channel": chan,
                    "ext_channel": None,
                    "freq_mhz": freq,
                    "tx_power_dbm": None,
                    "clients": 1 if bssid else 0,
                    "up": True,
                    "usage": "user",
                    "ccq_pct": tx_ccq,
                    "rx_bytes": None,
                    "tx_bytes": None,
                    "rx_packets": None,
                    "tx_packets": None,
                    "rx_errors": None,
                    "tx_errors": None,
                    "rx_dropped": None,
                    "tx_dropped": None,
                    "rx_crypts": None,
                    "rx_frags": None,
                    "tx_retries": None,
                    "rx_bps": None,
                    "tx_bps": None,
                }
            )

    if_to_ssid = {
        str(v["if_index"]): v["ssid"]
        for v in vaps
        if v.get("if_index") is not None and v.get("ssid")
    }
    stations: List[Dict[str, Any]] = []
    for sid in _table_indices(mt_rtab, ("1", "2", "3", "4", "8", "9")):
        parts = sid.split(".")
        mac = _normalize_mac(mt_rtab.get(f"1.{sid}")) or _decode_mac_from_oid_parts(parts) or ""
        iface_col = mt_rtab.get(f"2.{sid}") or (parts[6] if len(parts) >= 7 else "")
        iface_name = (if_names or {}).get(str(iface_col), "") or (f"if{iface_col}" if iface_col else "")
        sig = _opt_int(mt_rtab.get(f"3.{sid}"))
        tx_b = _parse_counter_int(mt_rtab.get(f"4.{sid}"))
        rx_b = _parse_counter_int(mt_rtab.get(f"5.{sid}"))
        tx_rate = _opt_int(mt_rtab.get(f"8.{sid}"))
        rx_rate = _opt_int(mt_rtab.get(f"9.{sid}"))
        up_ticks = _parse_timeticks(mt_rtab.get(f"11.{sid}"))
        snr = _opt_int(mt_rtab.get(f"12.{sid}"))
        if mac:
            stations.append(
                {
                    "mac": mac,
                    "name": mac,
                    "ip": "",
                    "ssid": if_to_ssid.get(str(iface_col), ""),
                    "interface_name": iface_name,
                    "signal_dbm": sig,
                    "noise_dbm": None,
                    "snr_db": snr,
                    "tx_rate_bps": tx_rate,
                    "rx_rate_bps": rx_rate,
                    "rx_bytes": rx_b,
                    "tx_bytes": tx_b,
                    "uptime_sec": (up_ticks // 100) if up_ticks > 0 else None,
                }
            )

    if not radios and not vaps and not stations:
        return None

    return {
        "source_mibs": ["MIKROTIK-MIB"],
        "mode": mode_label,
        "is_isolated": None,
        "radios": radios,
        "vaps": vaps,
        "stations": stations[:128],
    }


def _parse_aruba_wireless(
    ai_radio: Dict[str, str],
    ai_wlan: Dict[str, str],
    ai_client: Dict[str, str],
) -> Optional[Dict[str, Any]]:
    """Parses Aruba Instant AI-AP-MIB radio, WLAN/SSID, and client tables."""
    if not ai_radio and not ai_wlan and not ai_client:
        return None

    radios: List[Dict[str, Any]] = []
    for rid in _table_indices(ai_radio, ("4", "5", "6", "7", "8")):
        chan = _opt_int(ai_radio.get(f"4.{rid}"))
        if chan is not None and chan <= 0:
            chan = None
        txp = _opt_int(ai_radio.get(f"5.{rid}"))
        noise = _opt_int(ai_radio.get(f"6.{rid}"))
        if noise is not None and noise >= 0:
            noise = None
        util64 = _clamp_pct(_opt_float(ai_radio.get(f"8.{rid}")))
        util4 = _clamp_pct(_opt_float(ai_radio.get(f"7.{rid}")))
        util = util64 if util64 is not None else util4
        band = _infer_wireless_band("", chan, None)
        radios.append(
            {
                "index": rid,
                "name": f"Radio {rid.split('.')[-1]}",
                "radio_code": band,
                "band": band,
                "channel": chan,
                "ext_channel": None,
                "freq_mhz": None,
                "channel_width_mhz": None,
                "tx_power_dbm": txp if (txp is not None and 1 <= txp <= 50) else None,
                "clients": 0,
                "ssid_count": 0,
                "ssids": [],
                "is_up": True,
                "cu_total_pct": util,
                "cu_self_rx_pct": None,
                "cu_self_tx_pct": None,
                "cu_other_bss_pct": None,
                "noise_floor_dbm": noise,
                "ccq_pct": None,
                "signal_dbm": None,
                "rx_packets": None,
                "tx_packets": None,
                "mode": "Access Point",
            }
        )

    stations: List[Dict[str, Any]] = []
    clients_by_bssid: Dict[str, int] = {}
    for cid in _table_indices(ai_client, ("1", "2", "3", "5", "7")):
        mac = _normalize_mac(ai_client.get(f"1.{cid}")) or _decode_mac_from_oid_parts(cid.split(".")) or ""
        bssid = _normalize_mac(ai_client.get(f"2.{cid}")) or ""
        ip_addr = (ai_client.get(f"3.{cid}") or "").strip()
        cname = (ai_client.get(f"5.{cid}") or "").strip()
        snr = _opt_int(ai_client.get(f"7.{cid}"))
        if bssid:
            clients_by_bssid[bssid] = clients_by_bssid.get(bssid, 0) + 1
        if mac:
            stations.append(
                {
                    "mac": mac,
                    "name": cname or mac,
                    "ip": ip_addr,
                    "ssid": bssid,
                    "interface_name": "",
                    "signal_dbm": None,
                    "noise_dbm": None,
                    "snr_db": snr,
                    "tx_rate_bps": None,
                    "rx_rate_bps": None,
                    "rx_bytes": None,
                    "tx_bytes": None,
                    "uptime_sec": None,
                }
            )

    vaps: List[Dict[str, Any]] = []
    bssid_to_essid: Dict[str, str] = {}
    for wid in _table_indices(ai_wlan, ("3", "4")):
        essid = (ai_wlan.get(f"3.{wid}") or "").strip()
        bssid = _normalize_mac(ai_wlan.get(f"4.{wid}")) or ""
        if essid:
            if bssid:
                bssid_to_essid[bssid] = essid
            vaps.append(
                {
                    "index": wid,
                    "ssid": essid,
                    "bssid": bssid,
                    "interface_name": "",
                    "if_index": None,
                    "radio_code": "",
                    "band": radios[0]["band"] if len(radios) == 1 else "Wireless",
                    "channel": radios[0]["channel"] if len(radios) == 1 else None,
                    "ext_channel": None,
                    "freq_mhz": None,
                    "tx_power_dbm": None,
                    "clients": clients_by_bssid.get(bssid, 0),
                    "up": True,
                    "usage": "user",
                    "ccq_pct": None,
                    "rx_bytes": None,
                    "tx_bytes": None,
                    "rx_packets": None,
                    "tx_packets": None,
                    "rx_errors": None,
                    "tx_errors": None,
                    "rx_dropped": None,
                    "tx_dropped": None,
                    "rx_crypts": None,
                    "rx_frags": None,
                    "tx_retries": None,
                    "rx_bps": None,
                    "tx_bps": None,
                }
            )

    for st in stations:
        if st["ssid"] in bssid_to_essid:
            st["ssid"] = bssid_to_essid[st["ssid"]]

    if len(radios) == 1 and vaps:
        radios[0]["ssids"] = list(dict.fromkeys(v["ssid"] for v in vaps if v.get("ssid")))
        radios[0]["ssid_count"] = len(radios[0]["ssids"])
        radios[0]["clients"] = max(len(stations), sum(int(v.get("clients") or 0) for v in vaps))

    if not radios and not vaps and not stations:
        return None

    return {
        "source_mibs": ["AI-AP-MIB"],
        "mode": "Access Point",
        "is_isolated": None,
        "radios": radios,
        "vaps": vaps,
        "stations": stations[:128],
    }


def _parse_ieee80211_wireless(
    dot11_ssid: Dict[str, str],
    dot11_mac: Dict[str, str],
    dot11_chan: Dict[str, str],
    if_names: Optional[Dict[str, str]] = None,
) -> Optional[Dict[str, Any]]:
    """Parses standard IEEE802dot11-MIB (1.2.840.10036) tables indexed by ifIndex."""
    indices = sorted(
        set(dot11_ssid.keys()) | set(dot11_mac.keys()) | set(dot11_chan.keys()),
        key=lambda x: int(x) if x.isdigit() else 999999,
    )
    if not indices:
        return None

    radios: List[Dict[str, Any]] = []
    vaps: List[Dict[str, Any]] = []
    for idx in indices:
        ssid = (dot11_ssid.get(idx) or "").strip()
        bssid = _normalize_mac(dot11_mac.get(idx)) or ""
        chan_raw = _opt_int(dot11_chan.get(idx))
        channel = chan_raw if (chan_raw is not None and chan_raw > 0) else None
        if_name = (if_names or {}).get(idx, "") or f"wlan{idx}"
        if not ssid and not bssid and channel is None:
            continue
        band = _infer_wireless_band("", channel, None)
        if_idx_num = int(idx) if idx.isdigit() else None
        radios.append(
            {
                "index": idx,
                "name": if_name,
                "radio_code": band,
                "band": band,
                "channel": channel,
                "ext_channel": None,
                "freq_mhz": None,
                "channel_width_mhz": None,
                "tx_power_dbm": None,
                "clients": 0,
                "ssid_count": 1 if ssid else 0,
                "ssids": [ssid] if ssid else [],
                "is_up": True,
                "cu_total_pct": None,
                "cu_self_rx_pct": None,
                "cu_self_tx_pct": None,
                "cu_other_bss_pct": None,
                "noise_floor_dbm": None,
                "ccq_pct": None,
                "signal_dbm": None,
                "rx_packets": None,
                "tx_packets": None,
                "mode": "IEEE 802.11",
            }
        )
        vaps.append(
            {
                "index": idx,
                "ssid": ssid or if_name,
                "bssid": bssid,
                "interface_name": if_name,
                "if_index": if_idx_num,
                "radio_code": band,
                "band": band,
                "channel": channel,
                "ext_channel": None,
                "freq_mhz": None,
                "tx_power_dbm": None,
                "clients": 0,
                "up": True,
                "usage": "user",
                "ccq_pct": None,
                "rx_bytes": None,
                "tx_bytes": None,
                "rx_packets": None,
                "tx_packets": None,
                "rx_errors": None,
                "tx_errors": None,
                "rx_dropped": None,
                "tx_dropped": None,
                "rx_crypts": None,
                "rx_frags": None,
                "tx_retries": None,
                "rx_bps": None,
                "tx_bps": None,
            }
        )

    if not radios and not vaps:
        return None

    return {
        "source_mibs": ["IEEE802dot11-MIB"],
        "mode": "IEEE 802.11",
        "is_isolated": None,
        "radios": radios,
        "vaps": vaps,
        "stations": [],
    }


def _finalize_wireless_telemetry(
    wireless_data: Optional[Dict[str, Any]],
    if_meta_list: List[Dict[str, Any]],
    wireless_if_list: List[Dict[str, Any]],
) -> Tuple[Optional[Dict[str, Any]], List[Dict[str, Any]]]:
    """Correlates wireless VAPs with IF-MIB rates, computes summary KPIs, and emits legacy wireless_radios."""
    if wireless_data is None:
        return (None, [])

    if not (
        wireless_data.get("radios")
        or wireless_data.get("vaps")
        or wireless_data.get("stations")
    ):
        return (None, [])

    by_name: Dict[str, Dict[str, Any]] = {}
    by_mac: Dict[str, Dict[str, Any]] = {}
    by_idx: Dict[int, Dict[str, Any]] = {}
    for ifm in if_meta_list:
        idx = int(ifm["if_index"])
        by_idx[idx] = ifm
        nm = str(ifm.get("if_name") or "").strip().lower()
        if nm and nm not in by_name:
            by_name[nm] = ifm
        ds = str(ifm.get("if_descr") or "").strip().lower()
        if ds and ds not in by_name:
            by_name[ds] = ifm
        mac = str(ifm.get("mac_address") or "").strip().lower()
        if mac and mac not in by_mac:
            by_mac[mac] = ifm

    radios = list(wireless_data.get("radios") or [])
    vaps = list(wireless_data.get("vaps") or [])
    stations = list(wireless_data.get("stations") or [])

    matched_if_indices: Set[int] = set()
    for vap in vaps:
        ifm: Optional[Dict[str, Any]] = None
        if vap.get("if_index") is not None:
            ifm = by_idx.get(int(vap["if_index"]))
        if ifm is None and vap.get("interface_name"):
            ifm = by_name.get(str(vap["interface_name"]).strip().lower())
        if ifm is None and vap.get("bssid"):
            ifm = by_mac.get(str(vap["bssid"]).strip().lower())
        if ifm is not None:
            idx = int(ifm["if_index"])
            matched_if_indices.add(idx)
            vap["if_index"] = idx
            vap["rx_bps"] = float(ifm.get("in_bps") or 0.0)
            vap["tx_bps"] = float(ifm.get("out_bps") or 0.0)
            real_if_name = str(ifm.get("if_name") or "").strip()
            if real_if_name and (
                not vap.get("interface_name")
                or vap.get("interface_name") == f"wlan{vap.get('index')}"
            ):
                vap["interface_name"] = real_if_name
            if vap.get("rx_bytes") is None:
                vap["rx_bytes"] = int(ifm.get("in_octets") or 0)
            if vap.get("tx_bytes") is None:
                vap["tx_bytes"] = int(ifm.get("out_octets") or 0)
            if vap.get("rx_errors") is None:
                vap["rx_errors"] = int(ifm.get("in_errors") or 0)
            if vap.get("tx_errors") is None:
                vap["tx_errors"] = int(ifm.get("out_errors") or 0)

    for rad in radios:
        idx_str = str(rad.get("index") or "")
        if idx_str.isdigit() and int(idx_str) in by_idx:
            real_if = str(by_idx[int(idx_str)].get("if_name") or "").strip()
            if real_if and (not rad.get("name") or rad.get("name") == f"wlan{idx_str}"):
                rad["name"] = real_if
    for st in stations:
        ifn = str(st.get("interface_name") or "")
        if ifn.startswith("if") and ifn[2:].isdigit():
            st_idx = int(ifn[2:])
            if st_idx in by_idx and by_idx[st_idx].get("if_name"):
                st["interface_name"] = str(by_idx[st_idx]["if_name"])

    # Deduplicated aggregate wireless traffic across unique wireless / matched interfaces
    rate_if_indices: Set[int] = set(matched_if_indices) | {
        int(w["if_index"]) for w in wireless_if_list
    }
    total_rx_bps = round(
        sum(float(by_idx[i].get("in_bps") or 0.0) for i in rate_if_indices if i in by_idx),
        2,
    )
    total_tx_bps = round(
        sum(float(by_idx[i].get("out_bps") or 0.0) for i in rate_if_indices if i in by_idx),
        2,
    )

    if vaps:
        total_clients = sum(int(v.get("clients") or 0) for v in vaps)
        if total_clients == 0 and stations:
            total_clients = len(stations)
    elif radios:
        total_clients = sum(int(r.get("clients") or 0) for r in radios)
        if total_clients == 0 and stations:
            total_clients = len(stations)
    else:
        total_clients = len(stations)

    active_radios = sum(1 for r in radios if r.get("is_up", True))
    active_vaps = [v for v in vaps if v.get("up", True)]
    unique_ssids = list(dict.fromkeys(v["ssid"] for v in active_vaps if v.get("ssid")))
    bands = list(
        dict.fromkeys(
            b
            for b in [r.get("band") for r in radios] + [v.get("band") for v in active_vaps]
            if b and b != "Wireless"
        )
    )

    clients_by_band: Dict[str, int] = {}
    client_src = vaps if vaps else radios
    for entry in client_src:
        b = str(entry.get("band") or "Wireless")
        c = int(entry.get("clients") or 0)
        if b in clients_by_band or c > 0:
            clients_by_band[b] = clients_by_band.get(b, 0) + c

    def _avg_numeric(items: List[Dict[str, Any]], key: str) -> Optional[float]:
        vals = [float(it[key]) for it in items if it.get(key) is not None]
        return round(sum(vals) / len(vals), 1) if vals else None

    cu_totals = [float(r["cu_total_pct"]) for r in radios if r.get("cu_total_pct") is not None]
    avg_cu_total = round(sum(cu_totals) / len(cu_totals), 1) if cu_totals else None
    max_cu_total = round(max(cu_totals), 1) if cu_totals else None
    avg_cu_rx = _avg_numeric(radios, "cu_self_rx_pct")
    avg_cu_tx = _avg_numeric(radios, "cu_self_tx_pct")
    avg_cu_other = _avg_numeric(radios, "cu_other_bss_pct")
    avg_noise = _avg_numeric(radios, "noise_floor_dbm")
    avg_ccq = _avg_numeric(radios, "ccq_pct") or _avg_numeric(vaps, "ccq_pct")
    avg_signal = _avg_numeric(radios, "signal_dbm") or _avg_numeric(stations, "signal_dbm")

    source_mibs = list(dict.fromkeys(wireless_data.get("source_mibs") or []))
    if wireless_if_list and "IF-MIB" not in source_mibs:
        source_mibs.append("IF-MIB")

    finalized: Dict[str, Any] = {
        "source_mibs": source_mibs,
        "mode": wireless_data.get("mode") or "Access Point",
        "is_isolated": wireless_data.get("is_isolated"),
        "summary": {
            "total_clients": total_clients,
            "active_radios": active_radios,
            "total_radios": len(radios),
            "active_ssids": len(active_vaps),
            "total_vaps": len(vaps),
            "unique_ssids": unique_ssids,
            "bands": bands,
            "clients_by_band": clients_by_band,
            "avg_channel_util_pct": avg_cu_total,
            "max_channel_util_pct": max_cu_total,
            "avg_self_rx_pct": avg_cu_rx,
            "avg_self_tx_pct": avg_cu_tx,
            "avg_interference_pct": avg_cu_other,
            "avg_noise_floor_dbm": avg_noise,
            "avg_ccq_pct": avg_ccq,
            "avg_signal_dbm": avg_signal,
            "total_rx_bps": total_rx_bps,
            "total_tx_bps": total_tx_bps,
            "wireless_if_count": len(wireless_if_list),
            "station_count": len(stations),
        },
        "radios": radios[:16],
        "vaps": vaps[:32],
        "stations": stations[:128],
        "wireless_interfaces": wireless_if_list[:24],
    }

    # Build backward-compatible wireless_radios list for legacy consumers
    legacy_radios: List[Dict[str, Any]] = []
    for v in vaps[:24]:
        legacy_radios.append(
            {
                "ssid": v["ssid"],
                "radio": v.get("band") or v.get("radio_code") or "WLAN",
                "channel": str(v["channel"]) if v.get("channel") is not None else "—",
                "stations": int(v.get("clients") or 0),
                "tx_power": (
                    f"{v['tx_power_dbm']} dBm" if v.get("tx_power_dbm") is not None else "Auto"
                ),
            }
        )
    if not legacy_radios:
        for r in radios[:24]:
            legacy_radios.append(
                {
                    "ssid": ", ".join(r.get("ssids") or []) or r.get("name") or "Radio",
                    "radio": r.get("band") or r.get("radio_code") or "WLAN",
                    "channel": str(r["channel"]) if r.get("channel") is not None else "—",
                    "stations": int(r.get("clients") or 0),
                    "tx_power": (
                        f"{r['tx_power_dbm']} dBm" if r.get("tx_power_dbm") is not None else "Auto"
                    ),
                }
            )

    return (finalized, legacy_radios)


def _compute_storage_summary(storage_volumes: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Computes deduplicated aggregate storage utilization and trimmed per-volume snapshots."""
    if not storage_volumes:
        return {
            "storage_usage_pct": None,
            "storage_used_bytes": None,
            "storage_total_bytes": None,
            "volume_metrics": [],
        }

    # Prefer shorter canonical mount paths first (e.g. '/' before '/var/lib/...') when deduplicating bind mounts
    ordered = sorted(
        [v for v in storage_volumes if isinstance(v, dict) and v.get("mount")],
        key=lambda v: (len(str(v.get("mount") or "")), str(v.get("mount") or "")),
    )
    seen_totals: Set[Tuple[int, int]] = set()
    sum_used = 0
    sum_total = 0
    vol_metrics: List[Dict[str, Any]] = []
    for vol in ordered:
        mount = str(vol.get("mount") or "").strip()
        tot_b = max(0, int(vol.get("total_bytes") or 0))
        usd_b = max(0, int(vol.get("used_bytes") or 0))
        pct_val = vol.get("usage_pct")
        if pct_val is None and tot_b > 0:
            pct_val = round((usd_b / tot_b) * 100.0, 1)
        vol_metrics.append(
            {
                "mount": mount,
                "usage_pct": round(float(pct_val or 0.0), 1),
                "used_bytes": usd_b,
                "total_bytes": tot_b,
            }
        )
        if tot_b > 0:
            sig = (tot_b, usd_b)
            if sig not in seen_totals:
                seen_totals.add(sig)
                sum_total += tot_b
                sum_used += usd_b

    agg_pct = round((sum_used / sum_total) * 100.0, 1) if sum_total > 0 else None
    return {
        "storage_usage_pct": agg_pct,
        "storage_used_bytes": sum_used if sum_total > 0 else None,
        "storage_total_bytes": sum_total if sum_total > 0 else None,
        "volume_metrics": vol_metrics[:16],
    }


class SNMPPoller:
    """Asynchronous SNMPv2c/v3 GETBULK collector with Vendor MIB fingerprinting & enrichment."""

    def __init__(self) -> None:
        self.default_version = os.getenv("SNMP_VERSION", "v2c").strip().lower()
        self.default_community = os.getenv("SNMP_COMMUNITY", "public").strip() or "public"
        self.default_port = int(os.getenv("SNMP_PORT", "161") or 161)
        # Isolated in-memory state for 2s live streaming (never shares Redis snmp:prev:* with 60s polls)
        self._live_prev_counters: Dict[Tuple[str, int], Dict[str, Any]] = {}
        self._live_device_rates: Dict[str, Tuple[float, float, float]] = {}
        self._live_ignore_indices: Dict[str, Set[int]] = {}
        self._live_if_speeds: Dict[Tuple[str, int], int] = {}
        self._live_dev_max_speed: Dict[str, float] = {}
        self._device_locks: Dict[str, asyncio.Lock] = {}
        self._static_if_cache: Dict[str, Tuple[float, Dict[str, Dict[str, str]]]] = {}

    @staticmethod
    def _build_auth_args(profile: Dict[str, Any]) -> List[str]:
        version = str(profile.get("version") or "v2c").strip().lower()
        community = str(profile.get("community") or "public").strip()
        v3_user = str(profile.get("v3_user") or "").strip()
        v3_auth_key = str(profile.get("v3_auth_key") or "").strip()
        v3_priv_key = str(profile.get("v3_priv_key") or "").strip()
        v3_auth_proto = str(profile.get("v3_auth_proto") or "SHA").strip().upper()
        v3_priv_proto = str(profile.get("v3_priv_proto") or "AES").strip().upper()

        if version == "v1":
            return ["-v1", "-c", community]
        if version == "v3" and v3_user:
            args = ["-v3", "-u", v3_user]
            if v3_auth_key and v3_priv_key:
                args.extend(
                    [
                        "-l",
                        "authPriv",
                        "-a",
                        v3_auth_proto,
                        "-A",
                        v3_auth_key,
                        "-x",
                        v3_priv_proto,
                        "-X",
                        v3_priv_key,
                    ]
                )
            elif v3_auth_key:
                args.extend(["-l", "authNoPriv", "-a", v3_auth_proto, "-A", v3_auth_key])
            else:
                args.extend(["-l", "noAuthNoPriv"])
            return args
        return ["-v2c", "-c", community]

    async def _snmp_walk_oid(
        self,
        target: str,
        port: int,
        auth_args: List[str],
        base_oid: str,
        timeout: float = 6.0,
        snmp_timeout: int = 2,
        retries: int = 1,
        sem: Optional[asyncio.Semaphore] = None,
        stats: Optional[Dict[str, int]] = None,
    ) -> Dict[str, str]:
        clean_base = base_oid.strip().lstrip(".")
        walker = "snmpwalk" if auth_args and auth_args[0] == "-v1" else "snmpbulkwalk"
        cmd = [
            walker,
            "-On",
            "-Oq",
            "-Ot",
            "-Oe",
            "-O0",
            "-OU",
            "-t",
            str(snmp_timeout),
            "-r",
            str(retries),
            *auth_args,
            f"{target}:{port}",
            clean_base,
        ]

        async def _exec() -> Dict[str, str]:
            if stats is not None:
                stats["walks"] = stats.get("walks", 0) + 1
            try:
                proc = await asyncio.create_subprocess_exec(
                    *cmd,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
                if proc.returncode != 0 and not stdout:
                    return {}
                result: Dict[str, str] = {}
                prefix = f".{clean_base}."
                for line in stdout.decode("utf-8", errors="ignore").splitlines():
                    line = line.strip()
                    if not line or "No Such" in line or "End of MIB" in line:
                        continue
                    parts = line.split(" ", 1)
                    if len(parts) != 2:
                        continue
                    oid_str, val_str = parts[0], parts[1].strip().strip('"')
                    if oid_str.startswith(prefix):
                        idx = oid_str[len(prefix) :]
                        result[idx] = val_str
                    elif oid_str == f".{clean_base}":
                        result["0"] = val_str
                if stats is not None and result:
                    stats["oids"] = stats.get("oids", 0) + len(result)
                return result
            except Exception as exc:
                logger.debug("SNMP walk failed on %s (%s): %s", target, clean_base, exc)
                return {}

        if sem is not None:
            async with sem:
                return await _exec()
        return await _exec()

    async def _collect_vendor_enrichment(
        self,
        target: str,
        port: int,
        auth_args: List[str],
        vendor_key: str,
        matched_mibs: List[str],
        sys_descr: str = "",
        sys_name: str = "",
        redis_client: Optional[aioredis.Redis] = None,
        sem: Optional[asyncio.Semaphore] = None,
        poll_stats: Optional[Dict[str, int]] = None,
    ) -> Dict[str, Any]:
        """Walks universal & vendor-matched MIB trees to extract hardware/OS/sensor/LLDP details."""
        (
            ent_phys,
            hr_storage,
            hr_sys,
            ucd_mem,
            ucd_load,
            ucd_cpu,
            ucd_disk,
            lm_sensors,
            lldp_rem,
            lldp_loc_chassis,
            bridge_mac,
        ) = await asyncio.gather(
            self._snmp_walk_oid(target, port, auth_args, OID_ENT_PHYSICAL, timeout=5.0, sem=sem, stats=poll_stats),
            self._snmp_walk_oid(target, port, auth_args, OID_HR_STORAGE, timeout=5.0, sem=sem, stats=poll_stats),
            self._snmp_walk_oid(target, port, auth_args, OID_HR_SYSTEM, timeout=4.0, sem=sem, stats=poll_stats),
            self._snmp_walk_oid(target, port, auth_args, OID_UCD_MEMORY, timeout=4.0, sem=sem, stats=poll_stats),
            self._snmp_walk_oid(target, port, auth_args, OID_UCD_LOAD, timeout=4.0, sem=sem, stats=poll_stats),
            self._snmp_walk_oid(target, port, auth_args, OID_UCD_CPU, timeout=4.0, sem=sem, stats=poll_stats),
            self._snmp_walk_oid(target, port, auth_args, OID_UCD_DISK, timeout=4.0, sem=sem, stats=poll_stats),
            self._snmp_walk_oid(target, port, auth_args, OID_LM_SENSORS, timeout=4.0, sem=sem, stats=poll_stats),
            self._snmp_walk_oid(target, port, auth_args, OID_LLDP_REM, timeout=5.0, sem=sem, stats=poll_stats),
            self._snmp_walk_oid(target, port, auth_args, OID_LLDP_LOC_CHASSIS, timeout=3.0, sem=sem, stats=poll_stats),
            self._snmp_walk_oid(target, port, auth_args, OID_BRIDGE_MAC, timeout=3.0, sem=sem, stats=poll_stats),
        )

        active_mibs = list(matched_mibs)
        responding_mibs: List[str] = []

        def _mark_mib(mib_name: str) -> None:
            if mib_name not in responding_mibs:
                responding_mibs.append(mib_name)
            if mib_name not in active_mibs:
                active_mibs.append(mib_name)

        hardware_model = ""
        serial_number = ""
        firmware_version = ""
        software_version = ""
        manufacturer = ""
        detected_vendor_name = ""
        detected_device_category = ""
        sensors: List[Dict[str, Any]] = []
        storage_volumes: List[Dict[str, Any]] = []
        lldp_neighbors: List[Dict[str, Any]] = []
        wireless_radios: List[Dict[str, Any]] = []
        wireless_telemetry: Optional[Dict[str, Any]] = None
        vendor_scalars: Dict[str, Any] = {}
        ups_telemetry: Optional[Dict[str, Any]] = None
        printer_supplies: List[Dict[str, Any]] = []
        temp_celsius: Optional[float] = None
        cpu_pct: Optional[float] = None
        mem_pct: Optional[float] = None
        hr_uptime_ticks = _parse_timeticks(hr_sys.get("1.0"))
        ubnt_uptime_ticks = 0
        lldp_chassis_mac = _normalize_mac(lldp_loc_chassis.get("0", "")) or ""
        bridge_mac_norm = _normalize_mac(bridge_mac.get("0", "")) or ""

        if bridge_mac:
            _mark_mib("BRIDGE-MIB")

        # 1. Parse ENTITY-MIB (entPhysicalTable)
        if ent_phys:
            _mark_mib("ENTITY-MIB")
            for k, val in ent_phys.items():
                if not val or val in ("", "0"):
                    continue
                if k.startswith("13.") and not hardware_model:
                    hardware_model = val
                elif k.startswith("11.") and not serial_number:
                    serial_number = val
                elif k.startswith("9.") and not firmware_version:
                    firmware_version = val
                elif k.startswith("10.") and not software_version:
                    software_version = val
                elif k.startswith("12.") and not manufacturer:
                    manufacturer = val

        # 2. Parse UCD-SNMP-MIB (Load Averages, Live Raw CPU Delta, RAM, Disks)
        if ucd_load or ucd_cpu or ucd_mem or ucd_disk:
            _mark_mib("UCD-SNMP-MIB")

        cpu_details: Dict[str, Any] = {}
        if ucd_load:
            cpu_details["load_1m"] = _to_float(ucd_load.get("1"))
            cpu_details["load_5m"] = _to_float(ucd_load.get("2"))
            cpu_details["load_15m"] = _to_float(ucd_load.get("3"))

        if ucd_cpu:
            raw_keys = ("50.0", "51.0", "52.0", "53.0", "54.0", "56.0", "61.0")
            curr_raw = {
                rk: _to_int(ucd_cpu.get(rk), -1) for rk in raw_keys if rk in ucd_cpu
            }
            curr_raw = {rk: rv for rk, rv in curr_raw.items() if rv >= 0}
            if "53.0" in curr_raw and len(curr_raw) >= 2 and redis_client is not None:
                cpu_redis_key = f"snmp:prev_cpu:{target}"
                try:
                    prev_raw_str = await redis_client.get(cpu_redis_key)
                    if prev_raw_str:
                        prev_raw = json.loads(prev_raw_str)
                        deltas: Dict[str, int] = {}
                        valid_delta = True
                        for rk, cur_v in curr_raw.items():
                            prev_v = int(prev_raw.get(rk, -1))
                            if prev_v < 0 or cur_v < prev_v:
                                valid_delta = False
                                break
                            deltas[rk] = cur_v - prev_v
                        d_total = sum(deltas.values()) if valid_delta else 0
                        if d_total > 0:
                            d_idle = deltas.get("53.0", 0)
                            d_user = deltas.get("50.0", 0) + deltas.get("51.0", 0)
                            d_sys = deltas.get("52.0", 0) + deltas.get("56.0", 0) + deltas.get("61.0", 0)
                            cpu_details["user_pct"] = round((d_user / d_total) * 100.0, 1)
                            cpu_details["system_pct"] = round((d_sys / d_total) * 100.0, 1)
                            cpu_details["idle_pct"] = round((d_idle / d_total) * 100.0, 1)
                            cpu_pct = round(max(0.0, min(100.0, ((d_total - d_idle) / d_total) * 100.0)), 1)
                    await redis_client.set(cpu_redis_key, json.dumps(curr_raw), ex=600)
                except Exception:
                    pass

            if cpu_pct is None:
                user_p = _to_float(ucd_cpu.get("9.0"))
                sys_p = _to_float(ucd_cpu.get("10.0"))
                idle_p = _to_float(ucd_cpu.get("11.0"))
                if idle_p > 0 or user_p > 0 or sys_p > 0:
                    cpu_details["user_pct"] = user_p
                    cpu_details["system_pct"] = sys_p
                    cpu_details["idle_pct"] = idle_p
                    cpu_pct = round(max(0.0, 100.0 - idle_p), 1)

        memory_details: Dict[str, Any] = {}
        if ucd_mem:
            tot_kb = _to_int(ucd_mem.get("5.0"))
            avail_kb = _to_int(ucd_mem.get("6.0"))
            buf_kb = _to_int(ucd_mem.get("14.0"))
            cache_kb = _to_int(ucd_mem.get("15.0"))
            swap_tot_kb = _to_int(ucd_mem.get("3.0"))
            swap_avail_kb = _to_int(ucd_mem.get("4.0"))
            if tot_kb > 0:
                used_kb = max(0, tot_kb - avail_kb - buf_kb - cache_kb)
                mem_pct = round((used_kb / tot_kb) * 100.0, 1)
                memory_details = {
                    "total_bytes": tot_kb * 1024,
                    "used_bytes": used_kb * 1024,
                    "avail_bytes": avail_kb * 1024,
                    "cached_bytes": (buf_kb + cache_kb) * 1024,
                    "swap_total_bytes": swap_tot_kb * 1024,
                    "swap_used_bytes": max(0, swap_tot_kb - swap_avail_kb) * 1024,
                    "usage_pct": mem_pct,
                }

        # 3. Parse HOST-RESOURCES-MIB (hrStorageTable & hrSystem)
        if hr_sys or hr_storage:
            _mark_mib("HOST-RESOURCES-MIB")
        if hr_sys:
            procs = _to_int(hr_sys.get("6.0"))
            users = _to_int(hr_sys.get("5.0"))
            if procs > 0:
                vendor_scalars["Running Processes"] = procs
            if users > 0:
                vendor_scalars["Logged-in Users"] = users

        if hr_storage:
            storage_indices = {
                k.split(".", 1)[1] for k in hr_storage.keys() if k.startswith("3.") and "." in k
            }
            for s_idx in sorted(storage_indices, key=lambda x: int(x) if x.isdigit() else 999):
                hr_type = (hr_storage.get(f"2.{s_idx}") or "").strip()
                descr = (hr_storage.get(f"3.{s_idx}") or "").strip()
                descr_l = descr.lower()
                unit_bytes = _to_int(hr_storage.get(f"4.{s_idx}"), 0)
                size_units = _to_int(hr_storage.get(f"5.{s_idx}"), 0)
                used_units = _to_int(hr_storage.get(f"6.{s_idx}"), 0)
                if not descr or unit_bytes <= 0 or size_units <= 0:
                    continue
                total_b = unit_bytes * size_units
                used_b = unit_bytes * used_units
                pct = round((used_b / total_b) * 100.0, 1) if total_b > 0 else 0.0
                if hr_type.endswith(".25.2.1.2") or descr_l in (
                    "physical memory",
                    "real memory",
                    "ram",
                    "main memory",
                ):
                    if mem_pct is None:
                        mem_pct = pct
                        memory_details = {
                            "total_bytes": total_b,
                            "used_bytes": used_b,
                            "avail_bytes": max(0, total_b - used_b),
                            "usage_pct": pct,
                        }
                    continue
                # Skip Virtual Memory, Buffers/Cache/Shared Memory, Swap, and pseudo filesystems
                if hr_type.endswith(".25.2.1.3"):
                    continue
                if hr_type.endswith(".25.2.1.1") and any(
                    tok in descr_l for tok in ("memory", "buffer", "cache", "shm")
                ):
                    continue
                if any(
                    tok in descr_l
                    for tok in ("memory", "buffers", "cached", "swap", "ram", "shm", "tmpfs")
                ):
                    continue
                if any(
                    descr.startswith(pfx)
                    for pfx in ("/dev", "/run", "/sys", "/proc", "/snap", "/tmp", "/var/tmp")
                ):
                    continue
                is_disk_type = hr_type.endswith((".25.2.1.4", ".25.2.1.9", ".25.2.1.10"))
                is_disk_descr = (
                    descr.startswith("/")
                    or ":\\" in descr
                    or any(
                        kw in descr_l
                        for kw in ("volume", "flash", "bootflash", "disk", "hdd", "ssd", "nvme", "nand")
                    )
                )
                if is_disk_type or is_disk_descr:
                    storage_volumes.append(
                        {
                            "mount": descr,
                            "total_bytes": total_b,
                            "used_bytes": used_b,
                            "usage_pct": pct,
                        }
                    )

        # Fallback to UCD-SNMP-MIB::dskTable when hrStorageTable yields no filesystems
        if not storage_volumes and ucd_disk:
            d_indices = {
                k.split(".", 1)[1] for k in ucd_disk.keys() if k.startswith("2.") and "." in k
            }
            for d_idx in sorted(d_indices, key=lambda x: int(x) if x.isdigit() else 999):
                mount = (ucd_disk.get(f"2.{d_idx}") or "").strip()
                if not mount or any(
                    mount.startswith(skip) for skip in ("/dev", "/run", "/sys", "/proc", "/snap")
                ):
                    continue
                tot_kb = _to_int(ucd_disk.get(f"6.{d_idx}"), 0)
                used_kb = _to_int(ucd_disk.get(f"8.{d_idx}"), 0)
                if tot_kb <= 0:
                    continue
                total_b = tot_kb * 1024
                used_b = used_kb * 1024
                pct = _to_float(ucd_disk.get(f"9.{d_idx}"), -1.0)
                if pct < 0:
                    pct = round((used_b / total_b) * 100.0, 1) if total_b > 0 else 0.0
                storage_volumes.append(
                    {
                        "mount": mount,
                        "total_bytes": total_b,
                        "used_bytes": used_b,
                        "usage_pct": round(pct, 1),
                    }
                )

        # 4. Parse LM-SENSORS-MIB temperatures, fans, and voltages
        if lm_sensors:
            _mark_mib("LM-SENSORS-MIB")
            lm_temp_c, lm_list = _parse_lm_sensors(lm_sensors)
            if lm_temp_c is not None and temp_celsius is None:
                temp_celsius = lm_temp_c
            sensors.extend(lm_list)

        # 5. Parse LLDP-MIB Neighbors
        if lldp_rem or lldp_loc_chassis:
            _mark_mib("LLDP-MIB")
        if lldp_rem:
            rem_keys = {
                k.split(".", 1)[1]
                for k in lldp_rem.keys()
                if "." in k and k.split(".", 1)[0] in ("5", "7", "8", "9", "10")
            }
            for rk in sorted(rem_keys):
                chassis_id = lldp_rem.get(f"5.{rk}", "")
                sys_n = (
                    lldp_rem.get(f"9.{rk}", "")
                    or _normalize_mac(chassis_id)
                    or chassis_id
                )
                port_id = lldp_rem.get(f"7.{rk}", "")
                port_desc = lldp_rem.get(f"8.{rk}", "")
                sys_desc = lldp_rem.get(f"10.{rk}", "")
                parts = rk.split(".")
                local_port = parts[1] if len(parts) >= 2 else rk
                if sys_n or port_id:
                    lldp_neighbors.append(
                        {
                            "local_port": local_port,
                            "neighbor_name": sys_n or "LLDP Neighbor",
                            "neighbor_port": port_id or port_desc or "—",
                            "neighbor_descr": (port_desc or sys_desc or "")[:100],
                        }
                    )

        # 6. Vendor-Specific Enterprise MIB Walks
        is_ups_hint = vendor_key in ("apc", "cyberpower", "eaton", "ups") or "ups" in f"{sys_descr} {sys_name}".lower()

        if vendor_key == "ubiquiti":
            ubnt_sys, ubnt_radio, ubnt_vap, frog_mem = await asyncio.gather(
                self._snmp_walk_oid(target, port, auth_args, "1.3.6.1.4.1.41112.1.6.3", timeout=3.0, sem=sem, stats=poll_stats),
                self._snmp_walk_oid(target, port, auth_args, "1.3.6.1.4.1.41112.1.6.1.1.1", timeout=3.0, sem=sem, stats=poll_stats),
                self._snmp_walk_oid(target, port, auth_args, "1.3.6.1.4.1.41112.1.6.1.2.1", timeout=4.0, sem=sem, stats=poll_stats),
                self._snmp_walk_oid(target, port, auth_args, "1.3.6.1.4.1.10002.1.1.1.1", timeout=3.0, sem=sem, stats=poll_stats),
            )
            if ubnt_sys or ubnt_radio or ubnt_vap:
                _mark_mib("UBNT-UniFi-MIB")
            if ubnt_sys:
                hardware_model = ubnt_sys.get("3.0") or hardware_model
                firmware_version = ubnt_sys.get("6.0") or firmware_version
                if ubnt_sys.get("5.0"):
                    ubnt_uptime_ticks = _to_int(ubnt_sys.get("5.0"), 0) * 100
            if frog_mem:
                _mark_mib("FROGFOOT-RESOURCES-MIB")
                if mem_pct is None:
                    tot_k = _to_int(frog_mem.get("1.0"))
                    free_k = _to_int(frog_mem.get("2.0"))
                    if tot_k > 0:
                        used_k = max(0, tot_k - free_k)
                        mem_pct = round((used_k / tot_k) * 100.0, 1)
                        memory_details = {
                            "total_bytes": tot_k * 1024,
                            "used_bytes": used_k * 1024,
                            "avail_bytes": free_k * 1024,
                            "usage_pct": mem_pct,
                        }
            wireless_telemetry = _parse_unifi_wireless(ubnt_radio, ubnt_vap, ubnt_sys)
            if wireless_telemetry is None and not ubnt_radio and not ubnt_vap:
                air_radio, air_wlstat, air_sta = await asyncio.gather(
                    self._snmp_walk_oid(target, port, auth_args, "1.3.6.1.4.1.41112.1.4.1.1", timeout=3.0, sem=sem, stats=poll_stats),
                    self._snmp_walk_oid(target, port, auth_args, "1.3.6.1.4.1.41112.1.4.5.1", timeout=3.0, sem=sem, stats=poll_stats),
                    self._snmp_walk_oid(target, port, auth_args, "1.3.6.1.4.1.41112.1.4.7.1", timeout=4.0, sem=sem, stats=poll_stats),
                )
                if air_radio or air_wlstat or air_sta:
                    _mark_mib("UBNT-AirMAX-MIB")
                    wireless_telemetry = _parse_airmax_wireless(air_radio, air_wlstat, air_sta)

        elif vendor_key == "mikrotik":
            mt_hl, mt_lic, mt_sys, mt_ap, mt_stat, mt_rtab = await asyncio.gather(
                self._snmp_walk_oid(target, port, auth_args, "1.3.6.1.4.1.14988.1.1.3", timeout=3.0, sem=sem, stats=poll_stats),
                self._snmp_walk_oid(target, port, auth_args, "1.3.6.1.4.1.14988.1.1.4", timeout=3.0, sem=sem, stats=poll_stats),
                self._snmp_walk_oid(target, port, auth_args, "1.3.6.1.4.1.14988.1.1.7", timeout=3.0, sem=sem, stats=poll_stats),
                self._snmp_walk_oid(target, port, auth_args, "1.3.6.1.4.1.14988.1.1.1.3.1", timeout=3.0, sem=sem, stats=poll_stats),
                self._snmp_walk_oid(target, port, auth_args, "1.3.6.1.4.1.14988.1.1.1.1.1", timeout=3.0, sem=sem, stats=poll_stats),
                self._snmp_walk_oid(target, port, auth_args, "1.3.6.1.4.1.14988.1.1.1.2.1", timeout=4.0, sem=sem, stats=poll_stats),
            )
            if mt_hl or mt_lic or mt_sys or mt_ap or mt_stat or mt_rtab:
                _mark_mib("MIKROTIK-MIB")
            if mt_lic:
                firmware_version = mt_lic.get("4.0") or firmware_version
            if mt_sys:
                serial_number = mt_sys.get("3.0") or serial_number
            if mt_hl:
                volt = _to_float(mt_hl.get("8.0"))
                b_temp = _to_float(mt_hl.get("10.0"))
                c_temp = _to_float(mt_hl.get("11.0"))
                pwr = _to_float(mt_hl.get("12.0"))
                if volt > 0:
                    sensors.append(
                        {"name": "Input Voltage", "category": "Voltage", "value": f"{volt / 10.0:.1f} V", "status": "ok"}
                    )
                if b_temp > 0:
                    deg = b_temp / 10.0 if b_temp > 120 else b_temp
                    temp_celsius = round(deg, 1)
                    sensors.append(
                        {"name": "Board Temperature", "category": "Temperature", "value": f"{deg:.1f} °C", "status": "ok"}
                    )
                if c_temp > 0:
                    deg = c_temp / 10.0 if c_temp > 120 else c_temp
                    temp_celsius = round(deg, 1)
                    sensors.append(
                        {"name": "CPU Temperature", "category": "Temperature", "value": f"{deg:.1f} °C", "status": "ok"}
                    )
                if pwr > 0:
                    sensors.append(
                        {"name": "Power Draw", "category": "Power", "value": f"{pwr / 10.0:.1f} W", "status": "ok"}
                    )
            wireless_telemetry = _parse_mikrotik_wireless(mt_ap, mt_stat, mt_rtab)

        elif vendor_key == "aruba":
            ai_radio, ai_wlan, ai_client = await asyncio.gather(
                self._snmp_walk_oid(target, port, auth_args, "1.3.6.1.4.1.14823.2.3.3.1.2.2.1", timeout=3.0, sem=sem, stats=poll_stats),
                self._snmp_walk_oid(target, port, auth_args, "1.3.6.1.4.1.14823.2.3.3.1.2.3.1", timeout=3.0, sem=sem, stats=poll_stats),
                self._snmp_walk_oid(target, port, auth_args, "1.3.6.1.4.1.14823.2.3.3.1.2.4.1", timeout=4.0, sem=sem, stats=poll_stats),
            )
            if ai_radio or ai_wlan or ai_client:
                _mark_mib("AI-AP-MIB")
                wireless_telemetry = _parse_aruba_wireless(ai_radio, ai_wlan, ai_client)

        elif vendor_key == "synology":
            syno_sys, syno_disk, syno_raid = await asyncio.gather(
                self._snmp_walk_oid(target, port, auth_args, "1.3.6.1.4.1.6574.1", timeout=3.0, sem=sem, stats=poll_stats),
                self._snmp_walk_oid(target, port, auth_args, "1.3.6.1.4.1.6574.2.1.1", timeout=3.0, sem=sem, stats=poll_stats),
                self._snmp_walk_oid(target, port, auth_args, "1.3.6.1.4.1.6574.3.1.1", timeout=3.0, sem=sem, stats=poll_stats),
            )
            if syno_sys:
                _mark_mib("SYNOLOGY-SYSTEM-MIB")
                t_val = _to_float(syno_sys.get("2.0"))
                if t_val > 0:
                    temp_celsius = t_val
                    sensors.append(
                        {"name": "NAS System Temp", "category": "Temperature", "value": f"{t_val:.0f} °C", "status": "ok"}
                    )
                hardware_model = syno_sys.get("5.1.0") or hardware_model
                serial_number = syno_sys.get("5.2.0") or serial_number
                firmware_version = syno_sys.get("5.3.0") or firmware_version
            if syno_disk:
                _mark_mib("SYNOLOGY-DISK-MIB")
                d_ids = {k.split(".", 1)[1] for k in syno_disk.keys() if k.startswith("2.") and "." in k}
                for did in sorted(d_ids):
                    d_name = syno_disk.get(f"2.{did}", f"Disk {did}")
                    d_model = syno_disk.get(f"3.{did}", "")
                    d_temp = _to_float(syno_disk.get(f"6.{did}"))
                    sensors.append(
                        {
                            "name": f"{d_name} ({d_model})".strip(),
                            "category": "Disk",
                            "value": f"{d_temp:.0f} °C" if d_temp > 0 else "Healthy",
                            "status": "ok",
                        }
                    )
            if syno_raid:
                _mark_mib("SYNOLOGY-RAID-MIB")
                r_ids = {k.split(".", 1)[1] for k in syno_raid.keys() if k.startswith("2.") and "." in k}
                for rid in sorted(r_ids):
                    r_name = syno_raid.get(f"2.{rid}", f"RAID {rid}")
                    r_stat = _to_int(syno_raid.get(f"3.{rid}"), 1)
                    sensors.append(
                        {
                            "name": r_name,
                            "category": "RAID",
                            "value": "Normal" if r_stat == 1 else f"State #{r_stat}",
                            "status": "ok" if r_stat == 1 else "warning",
                        }
                    )

        elif vendor_key in ("cisco", "cisco_ucs"):
            (
                c_cpu,
                c_mem,
                c_emem,
                c_env,
                c_sb,
            ) = await asyncio.gather(
                self._snmp_walk_oid(target, port, auth_args, "1.3.6.1.4.1.9.9.109.1.1.1.1", timeout=5.0, sem=sem, stats=poll_stats),
                self._snmp_walk_oid(target, port, auth_args, "1.3.6.1.4.1.9.9.48.1.1.1", timeout=5.0, sem=sem, stats=poll_stats),
                self._snmp_walk_oid(target, port, auth_args, "1.3.6.1.4.1.9.9.221.1.1.1.1", timeout=5.0, sem=sem, stats=poll_stats),
                self._snmp_walk_oid(target, port, auth_args, "1.3.6.1.4.1.9.9.13.1.3.1", timeout=5.0, sem=sem, stats=poll_stats),
                self._snmp_walk_oid(target, port, auth_args, "1.3.6.1.4.1.9.6.1.101.1", timeout=5.0, sem=sem, stats=poll_stats),
            )
            if c_cpu:
                _mark_mib("CISCO-PROCESS-MIB")
                c_cpu_by_idx: Dict[str, float] = {}
                for col_pfx in ("6.", "7.", "8.", "3.", "4.", "5."):
                    for k, v in sorted(c_cpu.items()):
                        if not k.startswith(col_pfx) or "." not in k:
                            continue
                        c_idx = k.split(".", 1)[1]
                        if c_idx in c_cpu_by_idx:
                            continue
                        val = _to_float(v, -1.0)
                        if 0.0 <= val <= 100.0:
                            c_cpu_by_idx[c_idx] = round(val, 1)
                    if c_cpu_by_idx:
                        break
                if c_cpu_by_idx:
                    ordered_cpus = sorted(
                        c_cpu_by_idx.items(),
                        key=lambda kv: (int(kv[0]) if kv[0].isdigit() else 999999, kv[0]),
                    )
                    if cpu_pct is None:
                        cpu_pct = round(sum(v for _, v in ordered_cpus) / len(ordered_cpus), 1)
                    if "cores" not in cpu_details:
                        cpu_details["cores"] = [
                            {"core": idx, "label": f"CPU {idx}", "usage_pct": val}
                            for idx, (_, val) in enumerate(ordered_cpus)
                        ]
                        cpu_details.setdefault("core_count", len(ordered_cpus))
                if mem_pct is None:
                    cpm_ids = {
                        k.split(".", 1)[1]
                        for k in c_cpu.keys()
                        if k.startswith("12.") and "." in k
                    }
                    cpm_used_kb = 0
                    cpm_free_kb = 0
                    for cid in cpm_ids:
                        cpm_used_kb += max(0, _to_int(c_cpu.get(f"12.{cid}"), 0))
                        cpm_free_kb += max(0, _to_int(c_cpu.get(f"13.{cid}"), 0))
                    cpm_tot_kb = cpm_used_kb + cpm_free_kb
                    if cpm_tot_kb > 0:
                        mem_pct = round((cpm_used_kb / cpm_tot_kb) * 100.0, 1)
                        memory_details = {
                            "total_bytes": cpm_tot_kb * 1024,
                            "used_bytes": cpm_used_kb * 1024,
                            "avail_bytes": cpm_free_kb * 1024,
                            "usage_pct": mem_pct,
                        }
            if c_sb:
                _mark_mib("CISCOSB-rndMng")
                if cpu_pct is None:
                    for sb_key in ("8.0", "7.0", "9.0"):
                        if sb_key in c_sb:
                            sb_val = _to_float(c_sb.get(sb_key), -1.0)
                            if 0.0 <= sb_val <= 100.0:
                                cpu_pct = round(sb_val, 1)
                                break
            if cpu_pct is None:
                old_cpu = await self._snmp_walk_oid(
                    target, port, auth_args, "1.3.6.1.4.1.9.2.1", timeout=3.0, sem=sem, stats=poll_stats
                )
                if old_cpu:
                    for ok_key in ("57.0", "58.0", "56.0"):
                        if ok_key in old_cpu:
                            ov = _to_float(old_cpu.get(ok_key), -1.0)
                            if 0.0 <= ov <= 100.0:
                                _mark_mib("OLD-CISCO-CPU-MIB")
                                cpu_pct = round(ov, 1)
                                break
            if c_mem and mem_pct is None:
                _mark_mib("CISCO-MEMORY-POOL-MIB")
                pool_ids = {k.split(".", 1)[1] for k in c_mem.keys() if k.startswith("5.") and "." in k}
                tot_used = 0
                tot_free = 0
                for pid in pool_ids:
                    tot_used += max(0, _to_int(c_mem.get(f"5.{pid}"), 0))
                    tot_free += max(0, _to_int(c_mem.get(f"6.{pid}"), 0))
                tot_pool = tot_used + tot_free
                if tot_pool > 0:
                    mem_pct = round((tot_used / tot_pool) * 100.0, 1)
                    memory_details = {
                        "total_bytes": tot_pool,
                        "used_bytes": tot_used,
                        "avail_bytes": tot_free,
                        "usage_pct": mem_pct,
                    }
            if c_emem and mem_pct is None:
                _mark_mib("CISCO-ENHANCED-MEMPOOL-MIB")
                emp_hc_ids = {
                    k.split(".", 1)[1]
                    for k in c_emem.keys()
                    if k.startswith("18.") and "." in k
                }
                emp_used = 0
                emp_free = 0
                for pid in emp_hc_ids:
                    emp_used += max(0, _to_int(c_emem.get(f"18.{pid}"), 0))
                    emp_free += max(0, _to_int(c_emem.get(f"20.{pid}"), 0))
                if emp_used + emp_free <= 0:
                    emp_ids = {
                        k.split(".", 1)[1]
                        for k in c_emem.keys()
                        if k.startswith("7.") and "." in k
                    }
                    for pid in emp_ids:
                        emp_used += max(0, _to_int(c_emem.get(f"7.{pid}"), 0))
                        emp_free += max(0, _to_int(c_emem.get(f"8.{pid}"), 0))
                emp_tot = emp_used + emp_free
                if emp_tot > 0:
                    mem_pct = round((emp_used / emp_tot) * 100.0, 1)
                    memory_details = {
                        "total_bytes": emp_tot,
                        "used_bytes": emp_used,
                        "avail_bytes": emp_free,
                        "usage_pct": mem_pct,
                    }
            if c_env:
                _mark_mib("CISCO-ENVMON-MIB")
                e_ids = {k.split(".", 1)[1] for k in c_env.keys() if k.startswith("2.") and "." in k}
                for eid in sorted(e_ids):
                    s_name = c_env.get(f"2.{eid}", f"Temp Sensor {eid}")
                    s_val = _to_float(c_env.get(f"3.{eid}"))
                    if s_val > 0:
                        if temp_celsius is None:
                            temp_celsius = s_val
                        sensors.append(
                            {"name": s_name, "category": "Temperature", "value": f"{s_val:.0f} °C", "status": "ok"}
                        )

        elif vendor_key == "fortinet":
            fg_sys = await self._snmp_walk_oid(
                target, port, auth_args, "1.3.6.1.4.1.12356.101.4.1", timeout=3.0, sem=sem, stats=poll_stats
            )
            if fg_sys:
                _mark_mib("FORTINET-FORTIGATE-MIB")
                firmware_version = fg_sys.get("1.0") or firmware_version
                cpu_pct = _to_float(fg_sys.get("3.0")) or cpu_pct
                mem_pct = _to_float(fg_sys.get("4.0")) or mem_pct
                ses = _to_int(fg_sys.get("8.0"))
                if ses > 0:
                    vendor_scalars["Active Firewall Sessions"] = ses

        elif is_ups_hint:
            apc_ident, apc_batt, apc_in, apc_out, apc_test, std_ups = await asyncio.gather(
                self._snmp_walk_oid(target, port, auth_args, "1.3.6.1.4.1.318.1.1.1.1", timeout=6.0, snmp_timeout=3, retries=2, sem=sem, stats=poll_stats),
                self._snmp_walk_oid(target, port, auth_args, "1.3.6.1.4.1.318.1.1.1.2", timeout=6.0, snmp_timeout=3, retries=2, sem=sem, stats=poll_stats),
                self._snmp_walk_oid(target, port, auth_args, "1.3.6.1.4.1.318.1.1.1.3", timeout=6.0, snmp_timeout=3, retries=2, sem=sem, stats=poll_stats),
                self._snmp_walk_oid(target, port, auth_args, "1.3.6.1.4.1.318.1.1.1.4", timeout=6.0, snmp_timeout=3, retries=2, sem=sem, stats=poll_stats),
                self._snmp_walk_oid(target, port, auth_args, "1.3.6.1.4.1.318.1.1.1.7", timeout=6.0, snmp_timeout=3, retries=2, sem=sem, stats=poll_stats),
                self._snmp_walk_oid(target, port, auth_args, "1.3.6.1.2.1.33.1", timeout=6.0, snmp_timeout=3, retries=2, sem=sem, stats=poll_stats),
            )
            if apc_ident or apc_batt or apc_in or apc_out or apc_test:
                _mark_mib("PowerNet-UPS-MIB")
            if std_ups:
                _mark_mib("UPS-MIB")

            if apc_ident or apc_batt or apc_in or apc_out or apc_test or std_ups:
                ups_telemetry = _parse_ups_telemetry(
                    apc_ident, apc_batt, apc_in, apc_out, apc_test, std_ups
                )
                hardware_model = ups_telemetry["hardware_model"] or hardware_model
                firmware_version = ups_telemetry["firmware_version"] or firmware_version
                serial_number = ups_telemetry["serial_number"] or serial_number
                if ups_telemetry["battery_temp_c"] is not None:
                    temp_celsius = ups_telemetry["battery_temp_c"]

                seen_sensors = {s.get("name") for s in sensors}
                def _add_ups_sensor(name: str, category: str, value: str, status: str = "ok") -> None:
                    if name not in seen_sensors:
                        seen_sensors.add(name)
                        sensors.append({"name": name, "category": category, "value": value, "status": status})

                if ups_telemetry["battery_charge_pct"] is not None:
                    b_val = ups_telemetry["battery_charge_pct"]
                    _add_ups_sensor("Battery Charge", "UPS", f"{b_val:g}%", "warning" if b_val < 50 else "ok")
                if ups_telemetry["battery_temp_c"] is not None:
                    bt = ups_telemetry["battery_temp_c"]
                    _add_ups_sensor("Battery Temp", "Temperature", f"{bt:g} °C", "warning" if bt >= 45 else "ok")
                if ups_telemetry["input_voltage_v"] is not None:
                    iv = ups_telemetry["input_voltage_v"]
                    _add_ups_sensor("Input Line Voltage", "Voltage", f"{iv:g} VAC", "warning" if iv < 95 else "ok")
                if ups_telemetry["output_voltage_v"] is not None:
                    ov = ups_telemetry["output_voltage_v"]
                    _add_ups_sensor("Output Voltage", "Voltage", f"{ov:g} VAC", "ok")
                if ups_telemetry["output_load_pct"] is not None:
                    ol = ups_telemetry["output_load_pct"]
                    _add_ups_sensor("UPS Output Load", "Load", f"{ol:g}%", "warning" if ol >= 80 else "ok")
                if ups_telemetry["output_watts"] is not None:
                    _add_ups_sensor("Output Power", "Power", f"{ups_telemetry['output_watts']:g} W", "ok")
                if ups_telemetry["battery_voltage_v"] is not None:
                    _add_ups_sensor("Battery Bus Voltage", "Voltage", f"{ups_telemetry['battery_voltage_v']:g} VDC", "ok")

                if ups_telemetry["output_status"]:
                    vendor_scalars["UPS Status"] = ups_telemetry["output_status"]
                if ups_telemetry["runtime_remaining_sec"] is not None:
                    rt_m = ups_telemetry["runtime_remaining_sec"] // 60
                    vendor_scalars["Estimated Runtime"] = f"{rt_m} mins"
                if ups_telemetry["time_on_battery_sec"] > 0:
                    vendor_scalars["Time on Battery"] = f"{ups_telemetry['time_on_battery_sec']}s"
                if ups_telemetry["last_transfer_reason"]:
                    vendor_scalars["Last Transfer Cause"] = ups_telemetry["last_transfer_reason"]
                if ups_telemetry["self_test_result"]:
                    vendor_scalars["Self-Test Result"] = ups_telemetry["self_test_result"]

        elif vendor_key == "printer":
            prt_mib = await self._snmp_walk_oid(
                target, port, auth_args, "1.3.6.1.2.1.43", timeout=4.0, sem=sem, stats=poll_stats
            )
            if prt_mib:
                _mark_mib("Printer-MIB")
                pages = _to_int(prt_mib.get("10.2.1.4.1.1"))
                if pages > 0:
                    vendor_scalars["Total Lifetime Pages Printed"] = pages
                serial_number = prt_mib.get("5.1.1.17.1") or serial_number
                printer_supplies = _parse_printer_supplies(prt_mib)

        # Probe Cisco UCS / CIMC MIBs even if device initially matched Linux Net-SNMP or generic PEN
        if vendor_key in ("cisco", "cisco_ucs", "linux", "generic"):
            ucs_rack = await self._snmp_walk_oid(
                target,
                port,
                auth_args,
                "1.3.6.1.4.1.9.9.719.1.9.35.1",
                timeout=6.0,
                snmp_timeout=3,
                retries=2,
                sem=sem,
                stats=poll_stats,
            )
            if ucs_rack or vendor_key == "cisco_ucs":
                (
                    ucs_proc,
                    ucs_proc_env,
                    ucs_mem,
                    ucs_mb_temp,
                    ucs_mb_power,
                    ucs_disks,
                    ucs_luns,
                    ucs_fans,
                    ucs_psus,
                    ucs_psu_in,
                ) = await asyncio.gather(
                    self._snmp_walk_oid(target, port, auth_args, "1.3.6.1.4.1.9.9.719.1.41.9.1", timeout=8.0, snmp_timeout=4, retries=2, sem=sem, stats=poll_stats),
                    self._snmp_walk_oid(target, port, auth_args, "1.3.6.1.4.1.9.9.719.1.41.2.1", timeout=8.0, snmp_timeout=4, retries=2, sem=sem, stats=poll_stats),
                    self._snmp_walk_oid(target, port, auth_args, "1.3.6.1.4.1.9.9.719.1.30.11.1", timeout=8.0, snmp_timeout=4, retries=2, sem=sem, stats=poll_stats),
                    self._snmp_walk_oid(target, port, auth_args, "1.3.6.1.4.1.9.9.719.1.9.44.1", timeout=8.0, snmp_timeout=4, retries=2, sem=sem, stats=poll_stats),
                    self._snmp_walk_oid(target, port, auth_args, "1.3.6.1.4.1.9.9.719.1.9.14.1", timeout=8.0, snmp_timeout=4, retries=2, sem=sem, stats=poll_stats),
                    self._snmp_walk_oid(target, port, auth_args, "1.3.6.1.4.1.9.9.719.1.45.4.1", timeout=8.0, snmp_timeout=4, retries=2, sem=sem, stats=poll_stats),
                    self._snmp_walk_oid(target, port, auth_args, "1.3.6.1.4.1.9.9.719.1.45.5.1", timeout=8.0, snmp_timeout=4, retries=2, sem=sem, stats=poll_stats),
                    self._snmp_walk_oid(target, port, auth_args, "1.3.6.1.4.1.9.9.719.1.15.16.1", timeout=8.0, snmp_timeout=4, retries=2, sem=sem, stats=poll_stats),
                    self._snmp_walk_oid(target, port, auth_args, "1.3.6.1.4.1.9.9.719.1.15.60.1", timeout=8.0, snmp_timeout=4, retries=2, sem=sem, stats=poll_stats),
                    self._snmp_walk_oid(target, port, auth_args, "1.3.6.1.4.1.9.9.719.1.15.58.1", timeout=8.0, snmp_timeout=4, retries=2, sem=sem, stats=poll_stats),
                )
                ucs_parsed = _parse_cisco_ucs_telemetry(
                    ucs_rack=ucs_rack,
                    ucs_proc=ucs_proc,
                    ucs_proc_env=ucs_proc_env,
                    ucs_mb_temp=ucs_mb_temp,
                    ucs_mb_power=ucs_mb_power,
                    ucs_disks=ucs_disks,
                    ucs_luns=ucs_luns,
                    ucs_fans=ucs_fans,
                    ucs_psus=ucs_psus,
                    ucs_mem=ucs_mem,
                    ucs_psu_in=ucs_psu_in,
                )
                if ucs_parsed["has_data"]:
                    _mark_mib("CISCO-UNIFIED-COMPUTING-MIB")
                    detected_vendor_name = "Cisco Systems"
                    detected_device_category = "Cisco UCS Rack / Blade Server"
                    if ucs_parsed["hardware_model"]:
                        hardware_model = hardware_model or ucs_parsed["hardware_model"]
                    if ucs_parsed["serial_number"]:
                        serial_number = serial_number or ucs_parsed["serial_number"]
                    if ucs_parsed["cpu_details"]:
                        for ck, cv in ucs_parsed["cpu_details"].items():
                            cpu_details.setdefault(ck, cv)
                    if mem_pct is None and ucs_parsed["mem_pct"] is not None:
                        mem_pct = ucs_parsed["mem_pct"]
                    if not memory_details and ucs_parsed["memory_details"]:
                        memory_details = ucs_parsed["memory_details"]
                    if not storage_volumes and ucs_parsed["storage_volumes"]:
                        storage_volumes.extend(ucs_parsed["storage_volumes"])
                    if temp_celsius is None and ucs_parsed["temp_celsius"] is not None:
                        temp_celsius = ucs_parsed["temp_celsius"]
                    sensors.extend(ucs_parsed["sensors"])
                    vendor_scalars.update(ucs_parsed["vendor_scalars"])

        # Apply sysDescr fallback extraction (UDM-Pro, switches, APs, APC NMC, Linux kernels, etc.)
        descr_meta = _parse_sys_descr_metadata(sys_descr, vendor_key)
        if not hardware_model and descr_meta["hardware_model"]:
            hardware_model = descr_meta["hardware_model"]
        if not firmware_version and not software_version and descr_meta["firmware_version"]:
            firmware_version = descr_meta["firmware_version"]
        if not serial_number and descr_meta["serial_number"]:
            serial_number = descr_meta["serial_number"]
        if descr_meta["os_kernel"]:
            vendor_scalars["OS / Kernel"] = descr_meta["os_kernel"]

        ext_payload: Dict[str, Any] = {
            "cpu_details": cpu_details,
            "memory_details": memory_details,
            "storage_volumes": storage_volumes[:24],
            "sensors": sensors[:32],
            "lldp_neighbors": lldp_neighbors[:32],
            "wireless_radios": wireless_radios[:16],
            "vendor_scalars": vendor_scalars,
        }
        if ups_telemetry is not None:
            ext_payload["ups_telemetry"] = ups_telemetry
        if printer_supplies:
            ext_payload["printer_supplies"] = printer_supplies
        if wireless_telemetry is not None:
            ext_payload["wireless_telemetry"] = wireless_telemetry

        return {
            "active_mibs": active_mibs,
            "responding_mibs": responding_mibs,
            "hardware_model": hardware_model,
            "serial_number": serial_number,
            "firmware_version": firmware_version or software_version,
            "manufacturer": manufacturer,
            "detected_vendor_name": detected_vendor_name,
            "detected_device_category": detected_device_category,
            "temp_celsius": temp_celsius,
            "cpu_pct": cpu_pct,
            "mem_pct": mem_pct,
            "hr_uptime_ticks": hr_uptime_ticks,
            "ubnt_uptime_ticks": ubnt_uptime_ticks,
            "lldp_chassis_mac": lldp_chassis_mac,
            "bridge_mac": bridge_mac_norm,
            "extended_metrics": ext_payload,
        }

    async def _poll_single_device(
        self,
        target_cfg: Dict[str, Any],
        pool: asyncpg.Pool,
        redis_client: aioredis.Redis,
        force_refresh: bool = False,
    ) -> Optional[Dict[str, Any]]:
        target = str(target_cfg["device_ip"]).strip()
        lock = self._device_locks.get(target)
        if lock is None:
            lock = asyncio.Lock()
            self._device_locks[target] = lock
        async with lock:
            return await self._poll_single_device_locked(
                target_cfg, pool, redis_client, force_refresh=force_refresh
            )

    async def _poll_single_device_locked(
        self,
        target_cfg: Dict[str, Any],
        pool: asyncpg.Pool,
        redis_client: aioredis.Redis,
        force_refresh: bool = False,
    ) -> Optional[Dict[str, Any]]:
        target = str(target_cfg["device_ip"]).strip()
        label = str(target_cfg.get("label") or "").strip()
        port = int(target_cfg.get("port") or self.default_port)
        snmp_version = str(target_cfg.get("version") or self.default_version).strip().lower()
        auth_args = self._build_auth_args(target_cfg)
        poll_stats: Dict[str, int] = {"walks": 0, "oids": 0}

        start_ts = time.perf_counter()
        sys_scalars = await self._snmp_walk_oid(
            target, port, auth_args, "1.3.6.1.2.1.1", stats=poll_stats
        )
        if not sys_scalars:
            fail_ms = round((time.perf_counter() - start_ts) * 1000.0, 2)
            async with pool.acquire() as conn:
                await conn.execute(
                    """
                    INSERT INTO snmp_devices (device_ip, sys_name, is_reachable, last_polled)
                    VALUES ($1, $2, FALSE, NOW())
                    ON CONFLICT (device_ip) DO UPDATE SET
                        sys_name = COALESCE(NULLIF($2, ''), snmp_devices.sys_name),
                        is_reachable = FALSE,
                        last_polled = NOW()
                    """,
                    target,
                    label or target,
                )
                await ensure_device_ids(conn, [target], touch_last_seen=False)
                try:
                    await conn.execute(
                        """
                        INSERT INTO snmp_poll_metrics (
                            time, device_ip, success, poll_duration_ms, oid_walks,
                            oids_collected, interfaces_ingested, responding_mib_count,
                            snmp_version, error_message
                        ) VALUES (NOW(), $1, FALSE, $2, $3, 0, 0, 0, $4, $5)
                        """,
                        target,
                        fail_ms,
                        poll_stats["walks"],
                        snmp_version,
                        "No SNMP response (timeout or auth mismatch)",
                    )
                except Exception:
                    pass
            return None

        sys_descr = sys_scalars.get("1.0", "")
        sys_obj_id = sys_scalars.get("2.0", "")
        snmpd_uptime_ticks = _parse_timeticks(sys_scalars.get("3.0"))
        sys_contact = sys_scalars.get("4.0", "")
        sys_name = label or sys_scalars.get("5.0", target) or target
        sys_location = sys_scalars.get("6.0", "")

        # Match device against Vendor MIB Catalog
        vendor_profile = match_device_vendor_profile(sys_obj_id, sys_descr, sys_name)
        vendor_name = vendor_profile["vendor_name"]
        device_category = vendor_profile["category"]
        base_mibs = vendor_profile["mibs"]

        # Bound per-device subprocess concurrency to avoid SNMP agent throttling/drops
        dev_sem = asyncio.Semaphore(6)

        async def _timed_walk(oid_prefix: str) -> Tuple[Dict[str, str], float]:
            data = await self._snmp_walk_oid(
                target, port, auth_args, oid_prefix, sem=dev_sem, stats=poll_stats
            )
            return data, time.time()

        cached_entry = self._static_if_cache.get(target)
        use_static_cache = (
            not force_refresh
            and cached_entry is not None
            and (time.monotonic() - cached_entry[0]) < 300.0
        )

        async def _cached_or_walk(cache_key: str, oid_prefix: str) -> Dict[str, str]:
            if use_static_cache and cached_entry is not None:
                return cached_entry[1].get(cache_key, {})
            return await self._snmp_walk_oid(
                target, port, auth_args, oid_prefix, sem=dev_sem, stats=poll_stats
            )

        # Walk interface tables, IP address table, HR processor load, and vendor enrichment MIBs
        (
            if_names,
            if_descrs,
            if_types,
            if_mtus,
            if_aliases,
            if_speeds,
            if_speed32,
            if_phys,
            if_admin,
            if_oper,
            if_last_chg,
            if_duplex,
            (hc_in, in_oct_ts),
            (hc_out, out_oct_ts),
            (hc_in_ucast, in_pkt_ts),
            (hc_out_ucast, out_pkt_ts),
            hc_in_mcast,
            hc_in_bcast,
            hc_out_mcast,
            hc_out_bcast,
            in_errs,
            out_errs,
            in_disc,
            out_disc,
            ip_addr_table,
            cpu_loads,
            enrichment,
        ) = await asyncio.gather(
            self._snmp_walk_oid(target, port, auth_args, OID_IF_NAME, sem=dev_sem, stats=poll_stats),
            _cached_or_walk("if_descrs", OID_IF_DESCR),
            _cached_or_walk("if_types", OID_IF_TYPE),
            _cached_or_walk("if_mtus", OID_IF_MTU),
            self._snmp_walk_oid(target, port, auth_args, OID_IF_ALIAS, sem=dev_sem, stats=poll_stats),
            self._snmp_walk_oid(target, port, auth_args, OID_IF_HIGH_SPEED, sem=dev_sem, stats=poll_stats),
            self._snmp_walk_oid(target, port, auth_args, OID_IF_SPEED, sem=dev_sem, stats=poll_stats),
            _cached_or_walk("if_phys", OID_IF_PHYS_ADDR),
            self._snmp_walk_oid(target, port, auth_args, OID_IF_ADMIN_STATUS, sem=dev_sem, stats=poll_stats),
            self._snmp_walk_oid(target, port, auth_args, OID_IF_OPER_STATUS, sem=dev_sem, stats=poll_stats),
            self._snmp_walk_oid(target, port, auth_args, OID_IF_LAST_CHANGE, sem=dev_sem, stats=poll_stats),
            _cached_or_walk("if_duplex", OID_DOT3_DUPLEX),
            _timed_walk(OID_IF_HC_IN_OCTETS),
            _timed_walk(OID_IF_HC_OUT_OCTETS),
            _timed_walk(OID_IF_HC_IN_UCAST_PKTS),
            _timed_walk(OID_IF_HC_OUT_UCAST_PKTS),
            self._snmp_walk_oid(target, port, auth_args, OID_IF_HC_IN_MCAST_PKTS, sem=dev_sem, stats=poll_stats),
            self._snmp_walk_oid(target, port, auth_args, OID_IF_HC_IN_BCAST_PKTS, sem=dev_sem, stats=poll_stats),
            self._snmp_walk_oid(target, port, auth_args, OID_IF_HC_OUT_MCAST_PKTS, sem=dev_sem, stats=poll_stats),
            self._snmp_walk_oid(target, port, auth_args, OID_IF_HC_OUT_BCAST_PKTS, sem=dev_sem, stats=poll_stats),
            self._snmp_walk_oid(target, port, auth_args, OID_IF_IN_ERRORS, sem=dev_sem, stats=poll_stats),
            self._snmp_walk_oid(target, port, auth_args, OID_IF_OUT_ERRORS, sem=dev_sem, stats=poll_stats),
            self._snmp_walk_oid(target, port, auth_args, OID_IF_IN_DISCARDS, sem=dev_sem, stats=poll_stats),
            self._snmp_walk_oid(target, port, auth_args, OID_IF_OUT_DISCARDS, sem=dev_sem, stats=poll_stats),
            self._snmp_walk_oid(target, port, auth_args, OID_IP_ADDR_TABLE, sem=dev_sem, stats=poll_stats),
            self._snmp_walk_oid(target, port, auth_args, OID_HR_PROC_LOAD, sem=dev_sem, stats=poll_stats),
            self._collect_vendor_enrichment(
                target,
                port,
                auth_args,
                vendor_profile["key"],
                base_mibs,
                sys_descr=sys_descr,
                sys_name=sys_name,
                redis_client=redis_client,
                sem=dev_sem,
                poll_stats=poll_stats,
            ),
        )
        if not use_static_cache and (if_descrs or if_types or if_phys):
            self._static_if_cache[target] = (
                time.monotonic(),
                {
                    "if_descrs": if_descrs,
                    "if_types": if_types,
                    "if_mtus": if_mtus,
                    "if_phys": if_phys,
                    "if_duplex": if_duplex,
                },
            )

        if enrichment.get("detected_vendor_name"):
            vendor_name = enrichment["detected_vendor_name"]
            device_category = enrichment.get("detected_device_category") or device_category

        # Fallback to 32-bit IF-MIB counters when 64-bit HC counters are unavailable
        used_counter_bits = 64
        if not hc_in and not hc_out:
            (hc_in, in_oct_ts), (hc_out, out_oct_ts) = await asyncio.gather(
                _timed_walk(OID_IF_IN_OCTETS),
                _timed_walk(OID_IF_OUT_OCTETS),
            )
            if hc_in or hc_out:
                used_counter_bits = 32

        used_pkt_bits = 64
        if not hc_in_ucast and not hc_out_ucast:
            (hc_in_ucast, in_pkt_ts), (hc_out_ucast, out_pkt_ts) = await asyncio.gather(
                _timed_walk(OID_IF_IN_UCAST_PKTS),
                _timed_walk(OID_IF_OUT_UCAST_PKTS),
            )
            if hc_in_ucast or hc_out_ucast:
                used_pkt_bits = 32

        hr_uptime_ticks = int(enrichment.get("hr_uptime_ticks") or 0)
        ubnt_uptime_ticks = int(enrichment.get("ubnt_uptime_ticks") or 0)
        if hr_uptime_ticks > 0:
            sys_uptime = hr_uptime_ticks
        elif ubnt_uptime_ticks > 0:
            sys_uptime = ubnt_uptime_ticks
        else:
            sys_uptime = snmpd_uptime_ticks

        if hr_uptime_ticks > 0 and snmpd_uptime_ticks > 0 and abs(hr_uptime_ticks - snmpd_uptime_ticks) > 60000:
            sec = snmpd_uptime_ticks // 100
            d, h, m = sec // 86400, (sec % 86400) // 3600, (sec % 3600) // 60
            if d > 0:
                agent_up_str = f"{d}d {h}h"
            elif h > 0:
                agent_up_str = f"{h}h {m}m"
            else:
                agent_up_str = f"{m}m"
            enrichment["extended_metrics"]["vendor_scalars"]["SNMP Agent Uptime"] = agent_up_str

        mac_address, subnet_cidr, ip_addresses = _extract_ip_and_mac(
            target,
            ip_addr_table,
            if_phys,
            if_names or if_descrs,
            if_oper,
            enrichment.get("lldp_chassis_mac", ""),
            enrichment.get("bridge_mac", ""),
        )

        responding_mibs: List[str] = ["SNMPv2-MIB"]
        if if_names or if_descrs or hc_in or if_phys:
            responding_mibs.append("IF-MIB")
        if ip_addr_table:
            responding_mibs.append("IP-MIB")
        if cpu_loads and "HOST-RESOURCES-MIB" not in responding_mibs:
            responding_mibs.append("HOST-RESOURCES-MIB")
        for rmib in enrichment.get("responding_mibs", []):
            if rmib not in responding_mibs:
                responding_mibs.append(rmib)

        active_mibs = list(enrichment["active_mibs"])
        for rmib in responding_mibs:
            if rmib not in active_mibs:
                active_mibs.append(rmib)

        enrichment["extended_metrics"]["responding_mibs"] = responding_mibs
        enrichment["extended_metrics"]["ip_addresses"] = ip_addresses[:32]

        cpu_core_metrics: List[Dict[str, Any]] = []
        cpu_vals: List[float] = []
        sorted_cpu_items = sorted(
            cpu_loads.items(),
            key=lambda kv: (int(kv[0]) if str(kv[0]).isdigit() else 0, str(kv[0])),
        )
        for core_idx, (_, raw_val) in enumerate(sorted_cpu_items):
            val = _to_float(raw_val, -1.0)
            if val >= 0.0:
                clamped = round(min(100.0, val), 1)
                cpu_vals.append(clamped)
                cpu_core_metrics.append(
                    {
                        "core": core_idx,
                        "label": f"CPU {core_idx}",
                        "usage_pct": clamped,
                    }
                )
        if cpu_vals:
            avg_cpu = round(sum(cpu_vals) / len(cpu_vals), 2)
            enrichment["extended_metrics"]["cpu_details"]["core_count"] = len(cpu_vals)
            enrichment["extended_metrics"]["cpu_details"]["cores"] = cpu_core_metrics
        elif enrichment["cpu_pct"] is not None:
            avg_cpu = float(enrichment["cpu_pct"])
            if not cpu_core_metrics:
                ext_cores = enrichment["extended_metrics"].get("cpu_details", {}).get("cores")
                if isinstance(ext_cores, list) and ext_cores:
                    cpu_core_metrics = ext_cores
        else:
            avg_cpu = 0.0

        mem_usage = float(enrichment["mem_pct"] or 0.0)
        temp_celsius = enrichment["temp_celsius"]

        all_indices = sorted(
            {int(k) for k in set(if_names.keys()) | set(if_descrs.keys()) if k.isdigit()}
        )

        # Fallback wireless MIB probe when vendor profile matched generic/Linux (e.g. UniFi AP reporting Net-SNMP PEN)
        has_wireless_if = any(
            _is_wireless_interface(
                _to_int(if_types.get(str(idx)), 0),
                if_names.get(str(idx)) or if_descrs.get(str(idx)) or "",
                if_descrs.get(str(idx)) or "",
            )
            for idx in all_indices
        )
        if not enrichment["extended_metrics"].get("wireless_telemetry") and (
            has_wireless_if or _has_wireless_ap_hint(sys_descr, sys_name)
        ):
            extra_wl: Optional[Dict[str, Any]] = None
            if vendor_profile["key"] != "ubiquiti":
                fb_sys, fb_radio, fb_vap = await asyncio.gather(
                    self._snmp_walk_oid(target, port, auth_args, "1.3.6.1.4.1.41112.1.6.3", timeout=3.0, sem=dev_sem, stats=poll_stats),
                    self._snmp_walk_oid(target, port, auth_args, "1.3.6.1.4.1.41112.1.6.1.1.1", timeout=3.0, sem=dev_sem, stats=poll_stats),
                    self._snmp_walk_oid(target, port, auth_args, "1.3.6.1.4.1.41112.1.6.1.2.1", timeout=4.0, sem=dev_sem, stats=poll_stats),
                )
                if fb_sys or fb_radio or fb_vap:
                    if "UBNT-UniFi-MIB" not in responding_mibs:
                        responding_mibs.append("UBNT-UniFi-MIB")
                    if "UBNT-UniFi-MIB" not in active_mibs:
                        active_mibs.append("UBNT-UniFi-MIB")
                    if fb_sys:
                        if not enrichment["hardware_model"] and fb_sys.get("3.0"):
                            enrichment["hardware_model"] = fb_sys.get("3.0")
                        if not enrichment["firmware_version"] and fb_sys.get("6.0"):
                            enrichment["firmware_version"] = fb_sys.get("6.0")
                        if hr_uptime_ticks <= 0 and sys_uptime == snmpd_uptime_ticks and fb_sys.get("5.0"):
                            fb_up = _to_int(fb_sys.get("5.0"), 0) * 100
                            if fb_up > 0:
                                sys_uptime = fb_up
                    extra_wl = _parse_unifi_wireless(fb_radio, fb_vap, fb_sys)

            if extra_wl is None:
                d_ssid, d_mac, d_chan = await asyncio.gather(
                    self._snmp_walk_oid(target, port, auth_args, "1.2.840.10036.1.1.1.9", timeout=3.0, sem=dev_sem, stats=poll_stats),
                    self._snmp_walk_oid(target, port, auth_args, "1.2.840.10036.2.1.1.1", timeout=3.0, sem=dev_sem, stats=poll_stats),
                    self._snmp_walk_oid(target, port, auth_args, "1.2.840.10036.4.5.1.1", timeout=3.0, sem=dev_sem, stats=poll_stats),
                )
                if d_ssid or d_mac or d_chan:
                    if "IEEE802dot11-MIB" not in responding_mibs:
                        responding_mibs.append("IEEE802dot11-MIB")
                    if "IEEE802dot11-MIB" not in active_mibs:
                        active_mibs.append("IEEE802dot11-MIB")
                    extra_wl = _parse_ieee80211_wireless(
                        d_ssid, d_mac, d_chan, if_names or if_descrs
                    )

            if extra_wl is not None:
                enrichment["extended_metrics"]["wireless_telemetry"] = extra_wl
            enrichment["extended_metrics"]["responding_mibs"] = responding_mibs

        if_speed_map: Dict[int, int] = {}
        for idx in all_indices:
            k = str(idx)
            high_speed_mbps = _to_int(if_speeds.get(k), 0)
            raw_spd = high_speed_mbps * 1_000_000 if high_speed_mbps > 0 else _to_int(if_speed32.get(k), 0)
            if raw_spd == 0:
                raw_spd = self._live_if_speeds.get((target, idx), 0)
            if_speed_map[idx] = raw_spd
        max_device_speed_bps = max(if_speed_map.values(), default=0)
        if max_device_speed_bps > 0:
            fallback_cap_bps = min(max_device_speed_bps * 1.15, 40_000_000_000.0)
        elif vendor_profile["key"] in ("apc", "cyberpower", "eaton", "ups", "printer"):
            fallback_cap_bps = 115_000_000.0
        else:
            fallback_cap_bps = 10_000_000_000.0
        self._live_dev_max_speed[target] = fallback_cap_bps

        rows_to_insert: List[Tuple[Any, ...]] = []
        loopback_indices: Set[int] = set()
        if_meta_list: List[Dict[str, Any]] = []
        wireless_if_list: List[Dict[str, Any]] = []
        interface_details: Dict[str, Dict[str, Any]] = {}
        for idx in all_indices:
            k = str(idx)
            name = if_names.get(k) or if_descrs.get(k) or f"if{idx}"
            descr = if_descrs.get(k) or name
            if_type_val = _to_int(if_types.get(k), 0)
            is_lb = _is_loopback_interface(name, descr)
            if is_lb:
                loopback_indices.add(idx)
            alias = if_aliases.get(k, "")
            mtu_val = _to_int(if_mtus.get(k), 0)
            speed_bps = if_speed_map.get(idx, 0)
            if speed_bps > 0:
                self._live_if_speeds[(target, idx)] = speed_bps

            admin_raw = (if_admin.get(k) or "1").strip()
            admin_num = _to_int(admin_raw, 0)
            if admin_num in (1, 2, 3):
                admin_status = admin_num
            elif admin_raw.lower().startswith("down"):
                admin_status = 2
            elif admin_raw.lower().startswith("test"):
                admin_status = 3
            else:
                admin_status = 1

            oper_raw = (if_oper.get(k) or "1").strip()
            oper_status = 1 if (_to_int(oper_raw, 2) == 1 or oper_raw.lower().startswith("up")) else 2

            last_change_ticks = _parse_timeticks(if_last_chg.get(k))
            duplex_raw = (if_duplex.get(k) or "").strip().lower()
            duplex_num = _to_int(duplex_raw, 0)
            if duplex_num == 3 or "fullduplex" in duplex_raw or duplex_raw == "full":
                duplex_str = "full"
            elif duplex_num == 2 or "halfduplex" in duplex_raw or duplex_raw == "half":
                duplex_str = "half"
            else:
                duplex_str = "unknown"

            parsed_in = _parse_counter_int(hc_in.get(k)) if k in hc_in else None
            parsed_out = _parse_counter_int(hc_out.get(k)) if k in hc_out else None
            parsed_in_ucast = _parse_counter_int(hc_in_ucast.get(k)) if k in hc_in_ucast else None
            parsed_out_ucast = _parse_counter_int(hc_out_ucast.get(k)) if k in hc_out_ucast else None
            parsed_in_mcast = _parse_counter_int(hc_in_mcast.get(k)) if k in hc_in_mcast else None
            parsed_in_bcast = _parse_counter_int(hc_in_bcast.get(k)) if k in hc_in_bcast else None
            parsed_out_mcast = _parse_counter_int(hc_out_mcast.get(k)) if k in hc_out_mcast else None
            parsed_out_bcast = _parse_counter_int(hc_out_bcast.get(k)) if k in hc_out_bcast else None
            in_err = _to_int(in_errs.get(k), 0)
            out_err = _to_int(out_errs.get(k), 0)
            in_dsc = _to_int(in_disc.get(k), 0)
            out_dsc = _to_int(out_disc.get(k), 0)

            redis_key = f"snmp:prev:{target}:{idx}"
            prev_raw = await redis_client.get(redis_key)
            prev_in: Optional[int] = None
            prev_out: Optional[int] = None
            prev_in_ts: Optional[float] = None
            prev_out_ts: Optional[float] = None
            prev_bits: Optional[int] = None
            prev_pkt_bits: Optional[int] = None
            prev_in_pkts: Optional[int] = None
            prev_out_pkts: Optional[int] = None
            prev_pkt_in_ts: Optional[float] = None
            prev_pkt_out_ts: Optional[float] = None
            prev_in_err: Optional[int] = None
            prev_out_err: Optional[int] = None
            prev_in_dsc: Optional[int] = None
            prev_out_dsc: Optional[int] = None
            prev_uptime: int = 0
            if prev_raw:
                try:
                    prev = json.loads(prev_raw)
                    if prev.get("in_oct") is not None:
                        prev_in = int(prev["in_oct"])
                    if prev.get("out_oct") is not None:
                        prev_out = int(prev["out_oct"])
                    raw_in_ts = prev.get("in_ts") if prev.get("in_ts") is not None else prev.get("ts")
                    raw_out_ts = prev.get("out_ts") if prev.get("out_ts") is not None else prev.get("ts")
                    if raw_in_ts is not None:
                        prev_in_ts = float(raw_in_ts)
                    if raw_out_ts is not None:
                        prev_out_ts = float(raw_out_ts)
                    if prev.get("counter_bits") is not None:
                        prev_bits = int(prev["counter_bits"])
                    if prev.get("pkt_bits") is not None:
                        prev_pkt_bits = int(prev["pkt_bits"])
                    if prev.get("in_pkts") is not None:
                        prev_in_pkts = int(prev["in_pkts"])
                    if prev.get("out_pkts") is not None:
                        prev_out_pkts = int(prev["out_pkts"])
                    if prev.get("pkt_in_ts") is not None:
                        prev_pkt_in_ts = float(prev["pkt_in_ts"])
                    if prev.get("pkt_out_ts") is not None:
                        prev_pkt_out_ts = float(prev["pkt_out_ts"])
                    if prev.get("in_err") is not None:
                        prev_in_err = int(prev["in_err"])
                    if prev.get("out_err") is not None:
                        prev_out_err = int(prev["out_err"])
                    if prev.get("in_dsc") is not None:
                        prev_in_dsc = int(prev["in_dsc"])
                    if prev.get("out_dsc") is not None:
                        prev_out_dsc = int(prev["out_dsc"])
                    prev_uptime = int(prev.get("sys_uptime") or 0)
                except Exception:
                    prev_in = None
                    prev_out = None
                    prev_in_ts = None
                    prev_out_ts = None
                    prev_bits = None
                    prev_pkt_bits = None
                    prev_in_pkts = None
                    prev_out_pkts = None
                    prev_pkt_in_ts = None
                    prev_pkt_out_ts = None
                    prev_in_err = None
                    prev_out_err = None
                    prev_in_dsc = None
                    prev_out_dsc = None
                    prev_uptime = 0

            width_changed = prev_bits is not None and prev_bits != used_counter_bits
            pkt_width_changed = prev_pkt_bits is not None and prev_pkt_bits != used_pkt_bits
            rebooted = sys_uptime > 0 and prev_uptime > 0 and sys_uptime < prev_uptime
            reset_baseline = width_changed or rebooted
            reset_pkt_baseline = pkt_width_changed or rebooted

            transient_zero_in = (
                parsed_in == 0 and not reset_baseline and prev_in is not None and prev_in > 0
            )
            transient_zero_out = (
                parsed_out == 0 and not reset_baseline and prev_out is not None and prev_out > 0
            )
            has_in = parsed_in is not None and not transient_zero_in
            has_out = parsed_out is not None and not transient_zero_out
            in_oct = parsed_in if has_in and parsed_in is not None else 0
            out_oct = parsed_out if has_out and parsed_out is not None else 0

            in_bps = 0.0
            out_bps = 0.0
            if not reset_baseline:
                if has_in and prev_in is not None and prev_in_ts is not None:
                    in_bps = _compute_safe_rate_bps(
                        in_oct - prev_in,
                        in_oct_ts - prev_in_ts,
                        speed_bps,
                        prev_in,
                        max_fallback_bps=fallback_cap_bps,
                        min_dt=5.0,
                    )
                if has_out and prev_out is not None and prev_out_ts is not None:
                    out_bps = _compute_safe_rate_bps(
                        out_oct - prev_out,
                        out_oct_ts - prev_out_ts,
                        speed_bps,
                        prev_out,
                        max_fallback_bps=fallback_cap_bps,
                        min_dt=5.0,
                    )

            in_ucast = parsed_in_ucast or 0
            out_ucast = parsed_out_ucast or 0
            in_mcast = parsed_in_mcast or 0
            in_bcast = parsed_in_bcast or 0
            out_mcast = parsed_out_mcast or 0
            out_bcast = parsed_out_bcast or 0
            in_non_ucast = in_mcast + in_bcast
            out_non_ucast = out_mcast + out_bcast
            in_total_pkts = in_ucast + in_non_ucast
            out_total_pkts = out_ucast + out_non_ucast
            has_in_pkts = (
                parsed_in_ucast is not None or parsed_in_mcast is not None or parsed_in_bcast is not None
            )
            has_out_pkts = (
                parsed_out_ucast is not None or parsed_out_mcast is not None or parsed_out_bcast is not None
            )

            max_pps_cap = max(
                (float(speed_bps) / 512.0) if speed_bps > 0 else float(fallback_cap_bps) / 512.0,
                20_000_000.0,
            )
            in_pps = 0.0
            out_pps = 0.0
            if not reset_pkt_baseline:
                if (
                    has_in_pkts
                    and prev_in_pkts is not None
                    and prev_pkt_in_ts is not None
                    and (in_pkt_ts - prev_pkt_in_ts) >= 5.0
                    and in_total_pkts >= prev_in_pkts
                ):
                    raw_in_pps = (in_total_pkts - prev_in_pkts) / (in_pkt_ts - prev_pkt_in_ts)
                    if 0.0 <= raw_in_pps <= max_pps_cap:
                        in_pps = round(raw_in_pps, 2)
                if (
                    has_out_pkts
                    and prev_out_pkts is not None
                    and prev_pkt_out_ts is not None
                    and (out_pkt_ts - prev_pkt_out_ts) >= 5.0
                    and out_total_pkts >= prev_out_pkts
                ):
                    raw_out_pps = (out_total_pkts - prev_out_pkts) / (out_pkt_ts - prev_pkt_out_ts)
                    if 0.0 <= raw_out_pps <= max_pps_cap:
                        out_pps = round(raw_out_pps, 2)

            in_err_delta = (
                max(0, in_err - prev_in_err)
                if (not rebooted and prev_in_err is not None and in_err >= prev_in_err)
                else 0
            )
            out_err_delta = (
                max(0, out_err - prev_out_err)
                if (not rebooted and prev_out_err is not None and out_err >= prev_out_err)
                else 0
            )
            in_dsc_delta = (
                max(0, in_dsc - prev_in_dsc)
                if (not rebooted and prev_in_dsc is not None and in_dsc >= prev_in_dsc)
                else 0
            )
            out_dsc_delta = (
                max(0, out_dsc - prev_out_dsc)
                if (not rebooted and prev_out_dsc is not None and out_dsc >= prev_out_dsc)
                else 0
            )

            next_state: Dict[str, Any] = {
                "counter_bits": used_counter_bits,
                "pkt_bits": used_pkt_bits,
                "sys_uptime": sys_uptime,
                "in_err": in_err,
                "out_err": out_err,
                "in_dsc": in_dsc,
                "out_dsc": out_dsc,
            }
            if (
                has_in
                and not reset_baseline
                and prev_in is not None
                and prev_in_ts is not None
                and (in_oct_ts - prev_in_ts) < 5.0
            ):
                next_state["in_ts"] = prev_in_ts
                next_state["in_oct"] = prev_in
            elif has_in:
                next_state["in_ts"] = in_oct_ts
                next_state["in_oct"] = in_oct
            elif not reset_baseline and prev_in is not None and prev_in_ts is not None:
                next_state["in_ts"] = prev_in_ts
                next_state["in_oct"] = prev_in

            if (
                has_out
                and not reset_baseline
                and prev_out is not None
                and prev_out_ts is not None
                and (out_oct_ts - prev_out_ts) < 5.0
            ):
                next_state["out_ts"] = prev_out_ts
                next_state["out_oct"] = prev_out
            elif has_out:
                next_state["out_ts"] = out_oct_ts
                next_state["out_oct"] = out_oct
            elif not reset_baseline and prev_out is not None and prev_out_ts is not None:
                next_state["out_ts"] = prev_out_ts
                next_state["out_oct"] = prev_out

            if (
                has_in_pkts
                and not reset_pkt_baseline
                and prev_in_pkts is not None
                and prev_pkt_in_ts is not None
                and (in_pkt_ts - prev_pkt_in_ts) < 5.0
            ):
                next_state["pkt_in_ts"] = prev_pkt_in_ts
                next_state["in_pkts"] = prev_in_pkts
            elif has_in_pkts:
                next_state["pkt_in_ts"] = in_pkt_ts
                next_state["in_pkts"] = in_total_pkts
            elif not reset_pkt_baseline and prev_in_pkts is not None and prev_pkt_in_ts is not None:
                next_state["pkt_in_ts"] = prev_pkt_in_ts
                next_state["in_pkts"] = prev_in_pkts

            if (
                has_out_pkts
                and not reset_pkt_baseline
                and prev_out_pkts is not None
                and prev_pkt_out_ts is not None
                and (out_pkt_ts - prev_pkt_out_ts) < 5.0
            ):
                next_state["pkt_out_ts"] = prev_pkt_out_ts
                next_state["out_pkts"] = prev_out_pkts
            elif has_out_pkts:
                next_state["pkt_out_ts"] = out_pkt_ts
                next_state["out_pkts"] = out_total_pkts
            elif not reset_pkt_baseline and prev_out_pkts is not None and prev_pkt_out_ts is not None:
                next_state["pkt_out_ts"] = prev_pkt_out_ts
                next_state["out_pkts"] = prev_out_pkts

            if "in_oct" in next_state or "out_oct" in next_state or "in_pkts" in next_state:
                await redis_client.set(redis_key, json.dumps(next_state), ex=600)

            db_in_oct = in_oct if has_in else (prev_in if prev_in is not None else 0)
            db_out_oct = out_oct if has_out else (prev_out if prev_out is not None else 0)

            rows_to_insert.append(
                (
                    target,
                    sys_name,
                    idx,
                    name,
                    descr,
                    alias,
                    speed_bps,
                    oper_status,
                    db_in_oct,
                    db_out_oct,
                    in_bps,
                    out_bps,
                    in_err,
                    out_err,
                    in_dsc,
                    out_dsc,
                    avg_cpu,
                    mem_usage,
                    sys_uptime,
                    in_ucast,
                    out_ucast,
                    in_non_ucast,
                    out_non_ucast,
                    in_pps,
                    out_pps,
                    in_err_delta,
                    out_err_delta,
                    in_dsc_delta,
                    out_dsc_delta,
                )
            )
            if_mac = _normalize_mac(if_phys.get(k)) or ""
            interface_details[k] = {
                "if_index": idx,
                "if_name": name,
                "if_descr": descr,
                "if_alias": alias,
                "if_type": if_type_val,
                "if_type_label": _if_type_label(if_type_val),
                "mtu": mtu_val,
                "admin_status": admin_status,
                "oper_status": oper_status,
                "duplex": duplex_str,
                "mac_address": if_mac,
                "speed_bps": speed_bps,
                "last_change_ticks": last_change_ticks,
                "in_ucast_pkts": in_ucast,
                "out_ucast_pkts": out_ucast,
                "in_mcast_pkts": in_mcast,
                "out_mcast_pkts": out_mcast,
                "in_bcast_pkts": in_bcast,
                "out_bcast_pkts": out_bcast,
                "in_pps": in_pps,
                "out_pps": out_pps,
                "in_errors": in_err,
                "out_errors": out_err,
                "in_discards": in_dsc,
                "out_discards": out_dsc,
            }
            if not is_lb:
                if_meta_row = {
                    "if_index": idx,
                    "if_name": name,
                    "if_descr": descr,
                    "if_alias": alias,
                    "if_type": if_type_val,
                    "mac_address": if_mac,
                    "speed_bps": speed_bps,
                    "oper_status": oper_status,
                    "in_octets": db_in_oct,
                    "out_octets": db_out_oct,
                    "in_bps": in_bps,
                    "out_bps": out_bps,
                    "in_errors": in_err,
                    "out_errors": out_err,
                }
                if_meta_list.append(if_meta_row)
                if _is_wireless_interface(if_type_val, name, descr):
                    wireless_if_list.append(if_meta_row)

        if interface_details:
            enrichment["extended_metrics"]["interface_details"] = interface_details

        wireless_t, legacy_wireless = _finalize_wireless_telemetry(
            enrichment["extended_metrics"].get("wireless_telemetry"),
            if_meta_list,
            wireless_if_list,
        )
        if wireless_t is not None:
            enrichment["extended_metrics"]["wireless_telemetry"] = wireless_t
        if legacy_wireless:
            enrichment["extended_metrics"]["wireless_radios"] = legacy_wireless

        self._live_ignore_indices[target] = loopback_indices
        poll_ms = round((time.perf_counter() - start_ts) * 1000.0, 2)

        async with pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO snmp_devices (
                    device_ip, sys_name, sys_descr, sys_object_id, sys_location, sys_contact,
                    sys_uptime_ticks, cpu_usage_pct, mem_usage_pct, temp_celsius,
                    interface_count, vendor_name, device_category, matched_mibs,
                    hardware_model, serial_number, firmware_version, mac_address, subnet_cidr,
                    extended_metrics, is_reachable, last_poll_duration_ms, first_polled, last_polled
                ) VALUES (
                    $1, $2, $3, $4, $5, $6,
                    $7, $8, $9, $10,
                    $11, $12, $13, $14::jsonb,
                    $15, $16, $17, $18, $19,
                    $20::jsonb, TRUE, $21, NOW(), NOW()
                )
                ON CONFLICT (device_ip) DO UPDATE SET
                    sys_name = EXCLUDED.sys_name,
                    sys_descr = EXCLUDED.sys_descr,
                    sys_object_id = EXCLUDED.sys_object_id,
                    sys_location = EXCLUDED.sys_location,
                    sys_contact = EXCLUDED.sys_contact,
                    sys_uptime_ticks = EXCLUDED.sys_uptime_ticks,
                    cpu_usage_pct = EXCLUDED.cpu_usage_pct,
                    mem_usage_pct = EXCLUDED.mem_usage_pct,
                    temp_celsius = COALESCE(EXCLUDED.temp_celsius, snmp_devices.temp_celsius),
                    interface_count = EXCLUDED.interface_count,
                    vendor_name = EXCLUDED.vendor_name,
                    device_category = EXCLUDED.device_category,
                    matched_mibs = EXCLUDED.matched_mibs,
                    hardware_model = COALESCE(NULLIF(EXCLUDED.hardware_model, ''), snmp_devices.hardware_model),
                    serial_number = COALESCE(NULLIF(EXCLUDED.serial_number, ''), snmp_devices.serial_number),
                    firmware_version = COALESCE(NULLIF(EXCLUDED.firmware_version, ''), snmp_devices.firmware_version),
                    mac_address = COALESCE(NULLIF(EXCLUDED.mac_address, ''), snmp_devices.mac_address),
                    subnet_cidr = COALESCE(NULLIF(EXCLUDED.subnet_cidr, ''), snmp_devices.subnet_cidr),
                    extended_metrics = EXCLUDED.extended_metrics,
                    is_reachable = TRUE,
                    last_poll_duration_ms = EXCLUDED.last_poll_duration_ms,
                    first_polled = COALESCE(snmp_devices.first_polled, NOW()),
                    last_polled = NOW()
                """,
                target,
                sys_name,
                sys_descr,
                sys_obj_id,
                sys_location,
                sys_contact,
                sys_uptime,
                avg_cpu,
                mem_usage,
                temp_celsius,
                len(rows_to_insert),
                vendor_name,
                device_category,
                json.dumps(active_mibs),
                enrichment["hardware_model"],
                enrichment["serial_number"],
                enrichment["firmware_version"],
                mac_address,
                subnet_cidr,
                json.dumps(enrichment["extended_metrics"]),
                poll_ms,
            )
            await ensure_device_ids(conn, [target], touch_last_seen=True)

            if rows_to_insert:
                await conn.executemany(
                    """
                    INSERT INTO snmp_metrics_raw (
                        time, device_ip, hostname, if_index, if_name, if_descr, if_alias,
                        if_speed_bps, if_oper_status, in_octets, out_octets, in_bps, out_bps,
                        in_errors, out_errors, in_discards, out_discards,
                        cpu_usage, mem_usage, sys_uptime,
                        in_ucast_pkts, out_ucast_pkts, in_non_ucast_pkts, out_non_ucast_pkts,
                        in_pps, out_pps, in_errors_delta, out_errors_delta,
                        in_discards_delta, out_discards_delta
                    ) VALUES (
                        NOW(), $1, $2, $3, $4, $5, $6,
                        $7, $8, $9, $10, $11, $12,
                        $13, $14, $15, $16,
                        $17, $18, $19,
                        $20, $21, $22, $23,
                        $24, $25, $26, $27,
                        $28, $29
                    )
                    """,
                    rows_to_insert,
                )

            try:
                await conn.execute(
                    """
                    INSERT INTO snmp_poll_metrics (
                        time, device_ip, success, poll_duration_ms, oid_walks,
                        oids_collected, interfaces_ingested, responding_mib_count,
                        snmp_version, error_message
                    ) VALUES (NOW(), $1, TRUE, $2, $3, $4, $5, $6, $7, '')
                    """,
                    target,
                    poll_ms,
                    poll_stats["walks"],
                    poll_stats["oids"],
                    len(rows_to_insert),
                    len(responding_mibs),
                    snmp_version,
                )
            except Exception as exc:
                logger.debug("snmp_poll_metrics insert skipped: %s", exc)

            ups_t = enrichment["extended_metrics"].get("ups_telemetry")
            if isinstance(ups_t, dict) and any(
                ups_t.get(k) is not None
                for k in (
                    "battery_charge_pct",
                    "output_load_pct",
                    "input_voltage_v",
                    "runtime_remaining_sec",
                    "output_watts",
                )
            ):
                try:
                    await conn.execute(
                        """
                        INSERT INTO ups_metrics_raw (
                            time, device_ip, battery_charge_pct, output_load_pct,
                            runtime_remaining_sec, input_voltage_v, output_voltage_v,
                            output_watts, battery_temp_c, output_status
                        ) VALUES (NOW(), $1, $2, $3, $4, $5, $6, $7, $8, $9)
                        """,
                        target,
                        ups_t.get("battery_charge_pct"),
                        ups_t.get("output_load_pct"),
                        ups_t.get("runtime_remaining_sec"),
                        ups_t.get("input_voltage_v"),
                        ups_t.get("output_voltage_v"),
                        ups_t.get("output_watts"),
                        ups_t.get("battery_temp_c"),
                        ups_t.get("output_status") or "",
                    )
                except Exception as exc:
                    logger.debug("ups_metrics_raw insert skipped: %s", exc)

            if isinstance(wireless_t, dict):
                w_sum = wireless_t.get("summary") or {}
                try:
                    await conn.execute(
                        """
                        INSERT INTO wireless_metrics_raw (
                            time, device_ip, total_clients, avg_channel_util_pct,
                            max_channel_util_pct, avg_self_rx_pct, avg_self_tx_pct,
                            avg_interference_pct, avg_noise_floor_dbm, avg_ccq_pct,
                            avg_signal_dbm, rx_bps, tx_bps
                        ) VALUES (NOW(), $1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12)
                        """,
                        target,
                        w_sum.get("total_clients"),
                        w_sum.get("avg_channel_util_pct"),
                        w_sum.get("max_channel_util_pct"),
                        w_sum.get("avg_self_rx_pct"),
                        w_sum.get("avg_self_tx_pct"),
                        w_sum.get("avg_interference_pct"),
                        w_sum.get("avg_noise_floor_dbm"),
                        w_sum.get("avg_ccq_pct"),
                        w_sum.get("avg_signal_dbm"),
                        w_sum.get("total_rx_bps"),
                        w_sum.get("total_tx_bps"),
                    )
                except Exception as exc:
                    logger.debug("wireless_metrics_raw insert skipped: %s", exc)

            ext_m = enrichment["extended_metrics"]
            mem_det = ext_m.get("memory_details") if isinstance(ext_m.get("memory_details"), dict) else {}
            cpu_det = ext_m.get("cpu_details") if isinstance(ext_m.get("cpu_details"), dict) else {}
            stor_sum = _compute_storage_summary(ext_m.get("storage_volumes") or [])
            has_cpu_metric = bool(cpu_vals or enrichment.get("cpu_pct") is not None)
            has_mem_metric = bool(enrichment.get("mem_pct") is not None or mem_det.get("total_bytes"))
            if (
                has_cpu_metric
                or has_mem_metric
                or stor_sum["storage_usage_pct"] is not None
                or temp_celsius is not None
            ):
                try:
                    await conn.execute(
                        """
                        INSERT INTO device_system_metrics_raw (
                            time, device_ip, cpu_usage_pct, mem_usage_pct,
                            mem_used_bytes, mem_total_bytes, storage_usage_pct,
                            storage_used_bytes, storage_total_bytes, temp_celsius,
                            load_1m, volume_metrics, cpu_core_metrics
                        ) VALUES (NOW(), $1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11::jsonb, $12::jsonb)
                        """,
                        target,
                        avg_cpu if has_cpu_metric else None,
                        mem_usage if has_mem_metric else None,
                        mem_det.get("used_bytes"),
                        mem_det.get("total_bytes"),
                        stor_sum["storage_usage_pct"],
                        stor_sum["storage_used_bytes"],
                        stor_sum["storage_total_bytes"],
                        temp_celsius,
                        cpu_det.get("load_1m"),
                        json.dumps(stor_sum["volume_metrics"]),
                        json.dumps(cpu_core_metrics),
                    )
                except Exception as exc:
                    logger.debug("device_system_metrics_raw insert skipped: %s", exc)

        return {
            "device_ip": target,
            "sys_name": sys_name,
            "vendor_name": vendor_name,
            "device_category": device_category,
            "interfaces": len(rows_to_insert),
            "cpu_usage_pct": avg_cpu,
            "mem_usage_pct": mem_usage,
            "poll_ms": poll_ms,
        }

    async def poll_single_ip(
        self,
        device_ip: str,
        pool: asyncpg.Pool,
        redis_client: aioredis.Redis,
    ) -> Optional[Dict[str, Any]]:
        """Immediately polls one specific IP using its configured profile or matching profiles."""
        target_ip = device_ip.strip()
        if not target_ip:
            return None

        async with pool.acquire() as conn:
            row = await conn.fetchrow(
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
                WHERE t.device_ip = $1
                """,
                target_ip,
            )
            if row:
                return await self._poll_single_device(
                    dict(row), pool, redis_client, force_refresh=True
                )

            profiles = [
                dict(p)
                for p in await conn.fetch(
                    """
                    SELECT id, name, version, port, community, v3_user,
                           v3_auth_proto, v3_auth_key, v3_priv_proto, v3_priv_key
                    FROM snmp_profiles
                    ORDER BY id ASC
                    """
                )
            ]

        for prof in profiles:
            port = int(prof.get("port") or 161)
            auth_args = self._build_auth_args(prof)
            scalars = await self._snmp_walk_oid(
                target_ip, port, auth_args, "1.3.6.1.2.1.1", timeout=2.5
            )
            if scalars:
                async with pool.acquire() as conn:
                    await conn.execute(
                        """
                        INSERT INTO snmp_targets_config (device_ip, label, profile_id, enabled)
                        VALUES ($1, '', $2, TRUE)
                        ON CONFLICT (device_ip) DO UPDATE SET
                            profile_id = EXCLUDED.profile_id,
                            enabled = TRUE
                        """,
                        target_ip,
                        prof["id"],
                    )
                target_cfg = {**prof, "device_ip": target_ip, "label": ""}
                return await self._poll_single_device(
                    target_cfg, pool, redis_client, force_refresh=True
                )
        return None

    async def auto_discover_and_rematch_devices(
        self,
        pool: asyncpg.Pool,
        redis_client: aioredis.Redis,
        force: bool = False,
    ) -> int:
        """
        Automatically updates previously discovered devices in `discovered_hosts` and `snmp_devices`:
        1. Backfills vendor MIB profile matching on any existing `snmp_devices` rows.
        2. Probes online `discovered_hosts` against all configured `snmp_profiles` and automatically
           enrolls responsive devices with their matched SNMP profile & Vendor MIBs.
        """
        matched_count = 0
        async with pool.acquire() as conn:
            # 1. Backfill vendor_name / matched_mibs on any previously polled snmp_devices
            existing_snmp = await conn.fetch(
                """
                SELECT device_ip, sys_name, sys_descr, sys_object_id, vendor_name, matched_mibs
                FROM snmp_devices
                """
            )
            for row in existing_snmp:
                vp = match_device_vendor_profile(
                    row["sys_object_id"] or "",
                    row["sys_descr"] or "",
                    row["sys_name"] or "",
                )
                await conn.execute(
                    """
                    UPDATE snmp_devices
                    SET vendor_name = $1,
                        device_category = $2,
                        matched_mibs = CASE
                            WHEN matched_mibs IS NULL OR matched_mibs = '[]'::jsonb
                            THEN $3::jsonb
                            ELSE matched_mibs
                        END
                    WHERE device_ip = $4
                    """,
                    vp["vendor_name"],
                    vp["category"],
                    json.dumps(vp["mibs"]),
                    row["device_ip"],
                )

            # 2. Fetch all configured SNMP profiles and previously discovered hosts
            profiles = [
                dict(p)
                for p in await conn.fetch(
                    """
                    SELECT id, name, version, port, community, v3_user,
                           v3_auth_proto, v3_auth_key, v3_priv_proto, v3_priv_key
                    FROM snmp_profiles
                    ORDER BY id ASC
                    """
                )
            ]

            discovered = [
                dict(d)
                for d in await conn.fetch(
                    """
                    SELECT host(d.ip_address) AS ip_address, d.hostname, d.vendor,
                           t.id AS target_id, t.profile_id, s.is_reachable
                    FROM discovered_hosts d
                    LEFT JOIN snmp_targets_config t ON t.device_ip = host(d.ip_address)
                    LEFT JOIN snmp_devices s ON s.device_ip = host(d.ip_address)
                    WHERE d.is_online = TRUE
                    ORDER BY d.ip_address ASC
                    LIMIT 60
                    """
                )
            ]

        if not profiles or not discovered:
            return matched_count

        async def _probe_host(host_row: Dict[str, Any]) -> None:
            nonlocal matched_count
            ip_str = str(host_row["ip_address"])
            # Skip if already reachable via SNMP and not forced
            if host_row.get("target_id") and host_row.get("is_reachable") and not force:
                return

            cooldown_key = f"snmp:autoprobe:{ip_str}"
            if not force and await redis_client.get(cooldown_key):
                return

            for prof in profiles:
                port = int(prof.get("port") or 161)
                auth_args = self._build_auth_args(prof)
                scalars = await self._snmp_walk_oid(
                    ip_str, port, auth_args, "1.3.6.1.2.1.1", timeout=2.5
                )
                if scalars:
                    label = host_row.get("hostname") or ""
                    if label == ip_str:
                        label = ""
                    async with pool.acquire() as conn:
                        await conn.execute(
                            """
                            INSERT INTO snmp_targets_config (device_ip, label, profile_id, enabled)
                            VALUES ($1, $2, $3, TRUE)
                            ON CONFLICT (device_ip) DO UPDATE SET
                                profile_id = EXCLUDED.profile_id,
                                enabled = TRUE
                            """,
                            ip_str,
                            label,
                            prof["id"],
                        )
                    matched_count += 1
                    await redis_client.delete(cooldown_key)
                    return

            # Mark probed for 15 minutes so unreachable/non-SNMP hosts aren't re-probed every minute
            await redis_client.set(cooldown_key, "1", ex=900)

        # Probe in small concurrent batches of 10
        for i in range(0, len(discovered), 10):
            batch = discovered[i : i + 10]
            await asyncio.gather(*[_probe_host(h) for h in batch], return_exceptions=True)

        return matched_count

    async def poll_all(
        self, pool: asyncpg.Pool, redis_client: aioredis.Redis, force_rematch: bool = False
    ) -> List[Dict[str, Any]]:
        try:
            await self.auto_discover_and_rematch_devices(pool, redis_client, force=force_rematch)
        except Exception as exc:
            logger.debug("Auto-discover MIB rematch error: %s", exc)

        async with pool.acquire() as conn:
            rows = await conn.fetch(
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
                LIMIT 50
                """
            )

        targets = [dict(r) for r in rows]
        if not targets:
            return []

        tasks = [
            self._poll_single_device(t, pool, redis_client, force_refresh=force_rematch)
            for t in targets
        ]
        results = await asyncio.gather(*tasks, return_exceptions=True)
        valid: List[Dict[str, Any]] = []
        for res in results:
            if isinstance(res, dict):
                valid.append(res)
            elif isinstance(res, Exception):
                logger.warning("SNMP poll exception: %s", res)
        return valid

    async def _snmp_walk_oid_fast(
        self, target: str, port: int, auth_args: List[str], base_oid: str, timeout: float = 1.8
    ) -> Dict[str, str]:
        """Short-timeout SNMP bulkwalk for sub-2s live traffic sampling."""
        return await self._snmp_walk_oid(
            target,
            port,
            auth_args,
            base_oid,
            timeout=timeout,
            snmp_timeout=1,
            retries=0,
        )

    def reset_live_cache(self) -> None:
        """Clears cached live counter deltas when overview source selection changes."""
        self._live_prev_counters.clear()
        self._live_device_rates.clear()

    async def poll_live_traffic(
        self,
        targets: List[Dict[str, Any]],
        db_ignore_indices: Optional[Dict[str, Set[int]]] = None,
        include_indices: Optional[Dict[str, Optional[Set[int]]]] = None,
    ) -> Optional[Dict[str, Any]]:
        """Walks only 64-bit interface octets concurrently to compute real-time aggregate bps."""
        if not targets:
            self._live_prev_counters.clear()
            self._live_device_rates.clear()
            return None

        sem = asyncio.Semaphore(16)
        active_ips = {str(t["device_ip"]).strip() for t in targets if t.get("device_ip")}

        async def _sample_target(target_cfg: Dict[str, Any]) -> None:
            ip = str(target_cfg.get("device_ip") or "").strip()
            if not ip:
                return
            port = int(target_cfg.get("port") or self.default_port)
            auth_args = self._build_auth_args(target_cfg)
            allowed_set = include_indices.get(ip) if include_indices is not None else None

            used_bits = 64
            async with sem:
                hc_in, hc_out = await asyncio.gather(
                    self._snmp_walk_oid_fast(ip, port, auth_args, OID_IF_HC_IN_OCTETS),
                    self._snmp_walk_oid_fast(ip, port, auth_args, OID_IF_HC_OUT_OCTETS),
                )
                if not hc_in and not hc_out:
                    hc_in, hc_out = await asyncio.gather(
                        self._snmp_walk_oid_fast(ip, port, auth_args, OID_IF_IN_OCTETS),
                        self._snmp_walk_oid_fast(ip, port, auth_args, OID_IF_OUT_OCTETS),
                    )
                    if hc_in or hc_out:
                        used_bits = 32

            if not hc_in and not hc_out:
                return

            now_epoch = time.time()
            ignore = self._live_ignore_indices.get(ip, set())
            if db_ignore_indices:
                ignore = ignore | db_ignore_indices.get(ip, set())

            all_indices = sorted(
                {int(k) for k in (set(hc_in.keys()) | set(hc_out.keys())) if k.isdigit()}
            )
            fallback_cap = self._live_dev_max_speed.get(ip, 40_000_000_000.0)
            dev_rx = 0.0
            dev_tx = 0.0
            has_delta = False

            for idx in all_indices:
                if allowed_set is not None:
                    if idx not in allowed_set:
                        continue
                elif idx in ignore:
                    continue
                k = str(idx)
                parsed_in = _parse_counter_int(hc_in.get(k)) if k in hc_in else None
                parsed_out = _parse_counter_int(hc_out.get(k)) if k in hc_out else None
                if parsed_in is None and parsed_out is None:
                    continue
                speed_bps = self._live_if_speeds.get((ip, idx), 0)

                prev = self._live_prev_counters.get((ip, idx))
                width_changed = prev is not None and prev.get("bits") != used_bits
                prev_in_val = int(prev["in_oct"]) if prev and prev.get("in_oct") is not None else None
                prev_out_val = int(prev["out_oct"]) if prev and prev.get("out_oct") is not None else None
                transient_zero_in = parsed_in == 0 and not width_changed and prev_in_val is not None and prev_in_val > 0
                transient_zero_out = parsed_out == 0 and not width_changed and prev_out_val is not None and prev_out_val > 0
                has_in = parsed_in is not None and not transient_zero_in
                has_out = parsed_out is not None and not transient_zero_out
                in_oct = parsed_in if has_in and parsed_in is not None else 0
                out_oct = parsed_out if has_out and parsed_out is not None else 0

                if prev is not None and not width_changed:
                    if has_in and prev_in_val is not None and prev.get("in_ts") is not None:
                        dt_in = now_epoch - float(prev["in_ts"])
                        if dt_in >= 0.4:
                            rate_in = _compute_safe_rate_bps(
                                in_oct - prev_in_val,
                                dt_in,
                                speed_bps,
                                prev_in_val,
                                max_fallback_bps=fallback_cap,
                                min_dt=0.4,
                            )
                            dev_rx += rate_in
                            has_delta = True
                    if has_out and prev_out_val is not None and prev.get("out_ts") is not None:
                        dt_out = now_epoch - float(prev["out_ts"])
                        if dt_out >= 0.4:
                            rate_out = _compute_safe_rate_bps(
                                out_oct - prev_out_val,
                                dt_out,
                                speed_bps,
                                prev_out_val,
                                max_fallback_bps=fallback_cap,
                                min_dt=0.4,
                            )
                            dev_tx += rate_out
                            has_delta = True

                next_live: Dict[str, Any] = (
                    {} if (prev is None or width_changed) else dict(prev)
                )
                next_live["bits"] = used_bits
                if has_in:
                    next_live["in_ts"] = now_epoch
                    next_live["in_oct"] = in_oct
                if has_out:
                    next_live["out_ts"] = now_epoch
                    next_live["out_oct"] = out_oct
                self._live_prev_counters[(ip, idx)] = next_live

            if has_delta:
                self._live_device_rates[ip] = (now_epoch, dev_rx, dev_tx)

        await asyncio.gather(*[_sample_target(t) for t in targets], return_exceptions=True)

        # Prune removed targets from in-memory caches
        stale_keys = [k for k in self._live_prev_counters if k[0] not in active_ips]
        for k in stale_keys:
            del self._live_prev_counters[k]
        stale_ips = [ip for ip in self._live_device_rates if ip not in active_ips]
        for ip in stale_ips:
            del self._live_device_rates[ip]
        stale_spd_keys = [k for k in self._live_if_speeds if k[0] not in active_ips]
        for k in stale_spd_keys:
            del self._live_if_speeds[k]
        stale_dev_spd = [ip for ip in self._live_dev_max_speed if ip not in active_ips]
        for ip in stale_dev_spd:
            del self._live_dev_max_speed[ip]

        now_agg = time.time()
        total_rx = 0.0
        total_tx = 0.0
        active_count = 0
        for ip, (ts, rx_val, tx_val) in list(self._live_device_rates.items()):
            if now_agg - ts <= 15.0:
                total_rx += rx_val
                total_tx += tx_val
                active_count += 1

        if active_count == 0:
            return None

        return {
            "time": datetime.now(timezone.utc).isoformat(),
            "rx_bps": round(total_rx, 1),
            "tx_bps": round(total_tx, 1),
            "latency_ms": 0.0,
            "source": "snmp",
            "device_count": active_count,
        }
