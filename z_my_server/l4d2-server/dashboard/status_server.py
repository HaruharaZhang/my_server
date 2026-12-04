#!/usr/bin/env python3
import json
import mimetypes
import os
import re
import socket
import sqlite3
import struct
import subprocess
import threading
import time
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs
from collections import deque

HOST = os.environ.get("L4D2_STATUS_HOST", "127.0.0.1")
PORT = int(os.environ.get("L4D2_STATUS_PORT", "8092"))
PUBLIC_IP = os.environ.get("L4D2_PUBLIC_IP", "103.236.92.143")
QUERY_HOST = os.environ.get("L4D2_QUERY_HOST", "127.0.0.1")
GAME_PORT = int(os.environ.get("L4D2_GAME_PORT", "23334"))
GAME_DIR = Path(os.environ.get("L4D2_GAME_DIR", "/www/l4d2server/left4dead2"))
BANNED_USER_CFG = GAME_DIR / "cfg" / "banned_user.cfg"
STEAM_INF = GAME_DIR / "steam.inf"
SOURCEMOD_LOG_DIR = GAME_DIR / "addons" / "sourcemod" / "logs"
STATS_DB = GAME_DIR / "addons" / "sourcemod" / "data" / "sqlite" / "l4d2_stats.sq3"
LEGACY_STATS_DB = GAME_DIR / "addons" / "sourcemod" / "data" / "l4d2_stats.db"
PLAYER_LOGS_DB = GAME_DIR / "addons" / "sourcemod" / "data" / "sqlite" / "l4d2_player_logs.sq3"
INDEX_HTML = Path(__file__).with_name("index.html")
SCOREBOARD_HTML = Path(__file__).with_name("scoreboard.html")
PLAYER_HTML = Path(__file__).with_name("player.html")
ASSETS_DIR = Path(__file__).with_name("assets")
NETWORK_SAMPLE_LOCK = threading.Lock()
PREVIOUS_NETWORK_SAMPLE = None

_METRICS_LOCK = threading.Lock()
_METRICS_HISTORY = deque(maxlen=300)   # 300 × 1s = 5 分钟环形缓冲

_METRICS_PREV_NET_LOCK = threading.Lock()
_METRICS_PREV_NET = None

_STATUS_CACHE_LOCK = threading.Lock()
_STATUS_CACHE = None
STATUS_REFRESH_INTERVAL = 5

_SCOREBOARD_CACHE_LOCK = threading.Lock()
_SCOREBOARD_CACHE = {}   # mode -> bytes (pre-encoded JSON)
SCOREBOARD_REFRESH_INTERVAL = 30

MAX_CONCURRENT = 64
_concurrency = threading.Semaphore(MAX_CONCURRENT)


def run(command, timeout=2):
    try:
        completed = subprocess.run(
            command,
            check=False,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
        )
        return completed.stdout.strip()
    except Exception:
        return ""


def read_key_values(text):
    values = {}
    for line in text.splitlines():
        if "=" in line:
            key, value = line.split("=", 1)
            values[key.strip()] = value.strip()
    return values


def cstring(data, offset):
    end = data.find(b"\x00", offset)
    if end < 0:
        raise ValueError("unterminated string")
    return data[offset:end].decode("utf-8", "replace"), end + 1


def source_query(payload, timeout=1.5):
    started = time.monotonic()
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.settimeout(timeout)
        sock.sendto(payload, (QUERY_HOST, GAME_PORT))
        data, _ = sock.recvfrom(65535)
    latency_ms = round((time.monotonic() - started) * 1000, 1)
    return data, latency_ms


def query_info():
    payload = b"\xff\xff\xff\xffTSource Engine Query\x00"
    data, latency = source_query(payload)
    if len(data) >= 9 and data[:4] == b"\xff\xff\xff\xff" and data[4] == 0x41:
        challenge = data[5:9]
        data, latency = source_query(payload + challenge)
    if len(data) < 6 or data[:4] != b"\xff\xff\xff\xff" or data[4] != 0x49:
        raise ValueError("unexpected A2S_INFO response")
    offset = 6
    name, offset = cstring(data, offset)
    map_name, offset = cstring(data, offset)
    folder, offset = cstring(data, offset)
    game_name, offset = cstring(data, offset)
    if len(data) < offset + 8:
        raise ValueError("truncated A2S_INFO response")
    app_id = struct.unpack_from("<H", data, offset)[0]
    offset += 2
    players = data[offset]
    max_players = data[offset + 1]
    bots = data[offset + 2]
    return {
        "online": True,
        "name": name,
        "map": map_name,
        "folder": folder,
        "game": game_name,
        "app_id": app_id,
        "players": players,
        "max_players": max_players,
        "bots": bots,
        "bots_reliable": False,
        "latency_ms": latency,
    }


def query_players():
    challenge = b"\xff\xff\xff\xff"
    payload = b"\xff\xff\xff\xffU" + struct.pack("<i", -1)
    data, _ = source_query(payload)
    if len(data) >= 9 and data[:4] == b"\xff\xff\xff\xff" and data[4] == 0x41:
        challenge = data[5:9]
        data, _ = source_query(b"\xff\xff\xff\xffU" + challenge)
    if len(data) < 6 or data[:4] != b"\xff\xff\xff\xff" or data[4] != 0x44:
        raise ValueError("unexpected A2S_PLAYER response")
    count = data[5]
    offset = 6
    players = []
    for _ in range(count):
        if offset >= len(data):
            break
        offset += 1
        name, offset = cstring(data, offset)
        if len(data) < offset + 8:
            break
        score = struct.unpack_from("<i", data, offset)[0]
        duration = struct.unpack_from("<f", data, offset + 4)[0]
        offset += 8
        players.append({
            "name": name,
            "score": score,
            "duration_seconds": max(0, int(duration)),
        })
    return players


def parse_bans():
    bans = []
    try:
        lines = BANNED_USER_CFG.read_text(encoding="utf-8", errors="replace").splitlines()
    except FileNotFoundError:
        return bans
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("//"):
            continue
        match = re.match(r"^banid\s+(\d+)\s+(\S+)", stripped, re.IGNORECASE)
        if not match:
            continue
        minutes = int(match.group(1))
        bans.append({
            "steamid": match.group(2),
            "minutes": minutes,
            "duration": "permanent" if minutes == 0 else f"{minutes} minutes",
        })
    return bans


def uptime_seconds():
    try:
        return int(float(Path("/proc/uptime").read_text().split()[0]))
    except Exception:
        return None


def cpu_percent():
    def sample():
        parts = Path("/proc/stat").read_text().splitlines()[0].split()[1:]
        nums = [int(x) for x in parts]
        idle = nums[3] + nums[4]
        return idle, sum(nums)
    try:
        idle1, total1 = sample()
        time.sleep(0.12)
        idle2, total2 = sample()
        total_delta = total2 - total1
        idle_delta = idle2 - idle1
        if total_delta <= 0:
            return None
        return round((1 - idle_delta / total_delta) * 100, 1)
    except Exception:
        return None


def memory_info():
    values = {}
    try:
        for line in Path("/proc/meminfo").read_text().splitlines():
            key, value = line.split(":", 1)
            values[key] = int(value.strip().split()[0])
        total = values.get("MemTotal", 0)
        available = values.get("MemAvailable", 0)
        used = max(0, total - available)
        return {
            "total_mb": round(total / 1024, 1),
            "available_mb": round(available / 1024, 1),
            "used_mb": round(used / 1024, 1),
            "used_percent": round((used / total) * 100, 1) if total else None,
        }
    except Exception:
        return {}


def service_info():
    text = run([
        "systemctl", "show", "l4d2",
        "-p", "ActiveState",
        "-p", "SubState",
        "-p", "ActiveEnterTimestamp",
        "-p", "ExecMainStartTimestamp",
        "-p", "NRestarts",
        "-p", "MainPID",
        "-p", "ExecMainPID",
        "--no-pager",
    ])
    values = read_key_values(text)
    pid = find_srcds_pid(values.get("MainPID") or values.get("ExecMainPID"))
    return {
        "active_state": values.get("ActiveState", "unknown"),
        "sub_state": values.get("SubState", "unknown"),
        "active_enter_timestamp": values.get("ActiveEnterTimestamp", ""),
        "exec_main_start_timestamp": values.get("ExecMainStartTimestamp", ""),
        "restart_count": int(values.get("NRestarts") or 0),
        "service_uptime_seconds": process_elapsed_seconds(pid),
    }, pid


def find_srcds_pid(systemd_pid):
    candidates = []
    if systemd_pid and str(systemd_pid).isdigit() and int(systemd_pid) > 0:
        candidates.append(int(systemd_pid))
    output = run(["pgrep", "-f", "srcds_linux"], timeout=2)
    for line in output.splitlines():
        if line.strip().isdigit():
            candidates.append(int(line.strip()))
    for pid in candidates:
        try:
            cmdline = Path(f"/proc/{pid}/cmdline").read_bytes().replace(b"\x00", b" ").decode("utf-8", "replace")
        except Exception:
            continue
        if "srcds_linux" in cmdline:
            return pid
    return 0


def process_elapsed_seconds(pid):
    if not pid:
        return None
    output = run(["ps", "-p", str(pid), "-o", "etimes="])
    try:
        return int(output.strip())
    except Exception:
        return None


def process_info(pid):
    if not pid:
        return {}
    output = run(["ps", "-p", str(pid), "-o", "%cpu=,%mem=,rss="])
    parts = output.split()
    if len(parts) < 3:
        return {}
    try:
        return {
            "cpu_percent": float(parts[0]),
            "memory_percent": float(parts[1]),
            "rss_mb": round(int(parts[2]) / 1024, 1),
        }
    except Exception:
        return {}


def disk_info():
    output = run(["df", "-P", str(GAME_DIR)])
    lines = output.splitlines()
    if len(lines) < 2:
        return {}
    parts = lines[1].split()
    if len(parts) < 6:
        return {}
    try:
        size_mb = round(int(parts[1]) / 1024)
        used_mb = round(int(parts[2]) / 1024)
        avail_mb = round(int(parts[3]) / 1024)
    except ValueError:
        size_mb = used_mb = avail_mb = None
    return {
        "filesystem": parts[0],
        "size_mb": size_mb,
        "used_mb": used_mb,
        "avail_mb": avail_mb,
        "used_percent": parts[4],
        "mount": parts[5],
    }


LOG_LINE_RE = re.compile(r'^L (\d{2}/\d{2}/\d{4}) - (\d{2}:\d{2}:\d{2}): (.+)$')
LEVEL_RE = re.compile(r'(error|warning|exception)', re.IGNORECASE)
LERP_PLAYER_RE = re.compile(r'玩家\s+[\x01-\x1f]*([^\x01-\x1f]+?)\s+[\x01-\x1f]*Lerp值')
CN_TIMEZONE = timezone(timedelta(hours=8))

PLAYER_LOG_LIMITS = (20, 50, 100)
PLAYER_LOG_MAX_PAGE = 500
PLAYER_LOG_SCHEMA = {
    "players": {"steamid", "name", "first_seen", "last_seen"},
    "player_sessions": {"id", "steamid", "player_name", "action", "reason", "event_time"},
    "player_chats": {"id", "steamid", "player_name", "team", "chat_type", "message", "map_name", "event_time"},
}


def sourcemod_log_time(date_text, time_text):
    try:
        utc_dt = datetime.strptime(f"{date_text} {time_text}", "%m/%d/%Y %H:%M:%S").replace(tzinfo=timezone.utc)
        cn_dt = utc_dt.astimezone(CN_TIMEZONE)
        return cn_dt.strftime("%Y-%m-%d %H:%M:%S UTC+8"), cn_dt.timestamp()
    except ValueError:
        return f"{date_text} {time_text}", 0


def cn_time_from_epoch(value):
    try:
        ts = int(value)
    except Exception:
        ts = 0
    if ts <= 0:
        return ""
    return datetime.fromtimestamp(ts, timezone.utc).astimezone(CN_TIMEZONE).strftime("%Y-%m-%d %H:%M:%S UTC+8")


def epoch_from_sourcemod_log_time(date_text, time_text):
    try:
        return int(datetime.strptime(f"{date_text} {time_text}", "%m/%d/%Y %H:%M:%S").replace(tzinfo=timezone.utc).timestamp())
    except ValueError:
        return 0


def player_log_params(params):
    if not set(params).issubset({"page", "limit"}):
        return None
    if any(len(values) != 1 for values in params.values()):
        return None
    try:
        page = int(params.get("page", ["1"])[0])
    except Exception:
        page = 1
    if page < 1:
        page = 1
    if page > PLAYER_LOG_MAX_PAGE:
        return None
    try:
        limit = int(params.get("limit", ["20"])[0])
    except Exception:
        limit = 20
    if limit not in PLAYER_LOG_LIMITS:
        limit = 20
    return page, limit


def no_query(query):
    return query == ""


def scoreboard_mode_params(params):
    allowed_modes = ("all", "coop", "versus", "survival", "scavenge")
    if not set(params).issubset({"mode"}):
        return None
    if any(len(values) != 1 for values in params.values()):
        return None
    mode = params.get("mode", ["all"])[0]
    if mode not in allowed_modes:
        return None
    return mode


def player_log_schema_available(con, required_tables):
    try:
        for table in required_tables:
            rows = con.execute(f"PRAGMA table_info({table})").fetchall()
            columns = {row["name"] for row in rows}
            if not PLAYER_LOG_SCHEMA[table].issubset(columns):
                return False
        return True
    except Exception:
        return False


def player_log_empty(kind, page, limit, error=""):
    return {
        "kind": kind,
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "page": page,
        "limit": limit,
        "items": [],
        "has_next": False,
        "error": error,
    }


def normalize_player_team(value):
    value = value or "未知"
    if value == "生还者":
        return "生还"
    if value == "感染者":
        return "感染"
    return value


def normalize_chat_scope(value):
    if value == "team":
        return "队内"
    if value == "all":
        return "全局"
    return value or "未知"


def dedupe_session_rows(rows):
    items = []
    for row in rows:
        current = {
            "event_time": int(row["event_time"] or 0),
            "time": cn_time_from_epoch(row["event_time"]),
            "player_name": row["player_name"] or "",
            "action": row["action"] or "",
            "reason": row["reason"] or "",
        }
        if items:
            prev = items[-1]
            same_event = (
                prev["player_name"] == current["player_name"]
                and prev["action"] == current["action"]
                and abs(prev["event_time"] - current["event_time"]) <= 5
            )
            if same_event:
                if current["reason"] and not prev["reason"]:
                    items[-1] = current
                continue
        items.append(current)
    for item in items:
        item.pop("event_time", None)
    return items


def recent_lerp_session_rows(max_items=200):
    rows = []
    try:
        files = sorted(
            SOURCEMOD_LOG_DIR.glob("L*.log"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )[:6]
    except Exception:
        return rows

    seen = set()
    for path in files:
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except Exception:
            continue
        for line in reversed(lines):
            match = LOG_LINE_RE.match(line)
            if not match:
                continue
            name_match = LERP_PLAYER_RE.search(match.group(3))
            if not name_match:
                continue
            player_name = name_match.group(1).strip()
            if not player_name:
                continue
            event_time = epoch_from_sourcemod_log_time(match.group(1), match.group(2))
            key = (player_name, event_time)
            if key in seen:
                continue
            seen.add(key)
            rows.append({
                "event_time": event_time,
                "player_name": player_name,
                "action": "join",
                "reason": "SourceMod log",
            })
            if len(rows) >= max_items:
                return rows
    return rows


def build_player_sessions(page=1, limit=20):
    offset = (page - 1) * limit
    max_rows = max(500, offset + limit * 4 + 1)
    fallback_rows = recent_lerp_session_rows(max_rows)
    if not PLAYER_LOGS_DB.exists():
        items = dedupe_session_rows(sorted(fallback_rows, key=lambda row: row["event_time"], reverse=True))
        return {
            "kind": "sessions",
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "page": page,
            "limit": limit,
            "items": items[offset:offset + limit],
            "has_next": len(items) > offset + limit,
            "error": "" if items else "db_not_found",
        }
    try:
        con = sqlite3.connect(f"file:{PLAYER_LOGS_DB}?mode=ro", uri=True)
        con.text_factory = lambda b: b.decode("utf-8", "replace")
        con.row_factory = sqlite3.Row
        if not player_log_schema_available(con, ("players", "player_sessions")):
            con.close()
            return player_log_empty("sessions", page, limit, "schema_unavailable")
        rows = con.execute(
            "SELECT event_time, player_name, action, reason FROM player_sessions"
            " ORDER BY event_time DESC, id DESC LIMIT ? OFFSET ?",
            (max_rows, 0),
        ).fetchall()
        con.close()
        combined = []
        combined.extend(dict(row) for row in rows)
        db_seen = {
            (str(row["player_name"] or ""), int(row["event_time"] or 0) // 60)
            for row in combined
        }
        for row in fallback_rows:
            nearby = any(
                row["player_name"] == name and abs(row["event_time"] // 60 - minute) <= 1
                for name, minute in db_seen
            )
            if not nearby:
                combined.append(row)
        deduped = dedupe_session_rows(sorted(combined, key=lambda row: int(row["event_time"] or 0), reverse=True))
        has_next = len(deduped) > offset + limit
        items = deduped[offset:offset + limit]
        return {
            "kind": "sessions",
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "page": page,
            "limit": limit,
            "items": items,
            "has_next": has_next,
            "error": "",
        }
    except Exception as exc:
        return player_log_empty("sessions", page, limit, str(exc))


def build_player_chats(page=1, limit=20):
    if not PLAYER_LOGS_DB.exists():
        return player_log_empty("chats", page, limit, "db_not_found")
    try:
        con = sqlite3.connect(f"file:{PLAYER_LOGS_DB}?mode=ro", uri=True)
        con.text_factory = lambda b: b.decode("utf-8", "replace")
        con.row_factory = sqlite3.Row
        if not player_log_schema_available(con, ("players", "player_chats")):
            con.close()
            return player_log_empty("chats", page, limit, "schema_unavailable")
        offset = (page - 1) * limit
        rows = con.execute(
            "SELECT event_time, player_name, team, chat_type, message, map_name FROM player_chats"
            " ORDER BY event_time DESC, id DESC LIMIT ? OFFSET ?",
            (limit + 1, offset),
        ).fetchall()
        con.close()
        has_next = len(rows) > limit
        items = []
        for row in rows[:limit]:
            items.append({
                "time": cn_time_from_epoch(row["event_time"]),
                "player_name": row["player_name"] or "",
                "team": normalize_player_team(row["team"]),
                "chat_scope": normalize_chat_scope(row["chat_type"]),
                "message": row["message"] or "",
                "map_name": row["map_name"] or "",
            })
        return {
            "kind": "chats",
            "updated_at": datetime.now(timezone.utc).isoformat(),
            "page": page,
            "limit": limit,
            "items": items,
            "has_next": has_next,
            "error": "",
        }
    except Exception as exc:
        return player_log_empty("chats", page, limit, str(exc))


def server_logs():
    entries = []
    try:
        files = sorted(
            SOURCEMOD_LOG_DIR.glob("*.log"),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )[:10]
        for f in files:
            is_error_file = f.name.startswith("errors_")
            try:
                for line in f.read_text(encoding="utf-8", errors="replace").splitlines():
                    m = LOG_LINE_RE.match(line)
                    if not m:
                        continue
                    msg = m.group(3)
                    if is_error_file and "[SM]" in msg:
                        level = "warning" if "warning" in msg.lower() else "error"
                        log_time, sort_time = sourcemod_log_time(m.group(1), m.group(2))
                        entries.append({
                            "time": log_time,
                            "sort_time": sort_time,
                            "level": level,
                            "message": msg,
                        })
                    elif not is_error_file and LEVEL_RE.search(msg):
                        level = "error" if re.search(r'(error|exception)', msg, re.IGNORECASE) else "warning"
                        log_time, sort_time = sourcemod_log_time(m.group(1), m.group(2))
                        entries.append({
                            "time": log_time,
                            "sort_time": sort_time,
                            "level": level,
                            "message": msg,
                        })
            except Exception:
                pass
    except Exception:
        pass
    entries.sort(key=lambda x: x["sort_time"], reverse=True)
    for entry in entries:
        entry.pop("sort_time", None)
    return entries[:200]


def parse_steam_inf():
    try:
        return read_key_values(STEAM_INF.read_text(encoding="utf-8", errors="replace"))
    except FileNotFoundError:
        return {}


def sourcemod_version():
    try:
        logs = sorted(SOURCEMOD_LOG_DIR.glob("L*.log"), key=lambda p: p.stat().st_mtime, reverse=True)
    except Exception:
        logs = []
    pattern = re.compile(r'SourceMod log file session started .*?\(Version "([^"]+)"\)')
    for log in logs[:5]:
        try:
            text = log.read_text(encoding="utf-8", errors="replace")
        except Exception:
            continue
        matches = pattern.findall(text)
        if matches:
            return matches[-1]
    return ""


def version_info():
    steam_inf = parse_steam_inf()
    return {
        "server": steam_inf.get("NetworkVersion", ""),
        "game": steam_inf.get("PatchVersion", ""),
        "product": steam_inf.get("ProductName", ""),
        "app_id": steam_inf.get("appID", ""),
        "sourcemod": sourcemod_version(),
    }


def default_interface():
    try:
        for line in Path("/proc/net/route").read_text().splitlines()[1:]:
            parts = line.split()
            if len(parts) >= 4 and parts[1] == "00000000" and int(parts[3], 16) & 2:
                return parts[0]
    except Exception:
        return ""
    return ""


def interface_counters():
    counters = {}
    try:
        for line in Path("/proc/net/dev").read_text().splitlines()[2:]:
            if ":" not in line:
                continue
            iface, values = line.split(":", 1)
            parts = values.split()
            if len(parts) < 16:
                continue
            counters[iface.strip()] = {
                "rx_bytes": int(parts[0]),
                "rx_packets": int(parts[1]),
                "tx_bytes": int(parts[8]),
                "tx_packets": int(parts[9]),
            }
    except Exception:
        return {}
    return counters


def active_connections():
    output = run(["ss", "-Hntu"])
    peers = set()
    for line in output.splitlines():
        parts = line.split()
        if len(parts) < 5:
            continue
        state = parts[0].upper()
        if state in ("LISTEN", "UNCONN"):
            continue
        remote = parts[4]
        if remote.startswith(("*:", "0.0.0.0:", "[::]:", ":::", ":::*")) or remote in ("*", "0.0.0.0", "::"):
            continue
        peers.add(remote)
    return len(peers)


def network_info():
    global PREVIOUS_NETWORK_SAMPLE

    now = time.monotonic()
    counters = interface_counters()
    iface = default_interface()
    if iface and iface in counters:
        current = counters[iface].copy()
        interface_name = iface
    else:
        selected = {name: values for name, values in counters.items() if name != "lo"}
        current = {
            "rx_bytes": sum(values["rx_bytes"] for values in selected.values()),
            "rx_packets": sum(values["rx_packets"] for values in selected.values()),
            "tx_bytes": sum(values["tx_bytes"] for values in selected.values()),
            "tx_packets": sum(values["tx_packets"] for values in selected.values()),
        }
        interface_name = "all" if selected else ""

    sample = {
        "time": now,
        "interface": interface_name,
        "rx_bytes": current.get("rx_bytes", 0),
        "tx_bytes": current.get("tx_bytes", 0),
    }
    rx_rate = None
    tx_rate = None
    with NETWORK_SAMPLE_LOCK:
        previous = PREVIOUS_NETWORK_SAMPLE
        if previous and previous.get("interface") == interface_name:
            elapsed = max(0, now - previous.get("time", now))
            if elapsed > 0:
                rx_delta = sample["rx_bytes"] - previous.get("rx_bytes", sample["rx_bytes"])
                tx_delta = sample["tx_bytes"] - previous.get("tx_bytes", sample["tx_bytes"])
                if rx_delta >= 0 and tx_delta >= 0:
                    rx_rate = round(rx_delta / elapsed, 1)
                    tx_rate = round(tx_delta / elapsed, 1)
        PREVIOUS_NETWORK_SAMPLE = sample

    return {
        "public_address": f"{PUBLIC_IP}:{GAME_PORT}",
        "interface": interface_name,
        "rx_packets": current.get("rx_packets", 0),
        "tx_packets": current.get("tx_packets", 0),
        "active_connections": active_connections(),
        "rx_bytes_per_second": rx_rate,
        "tx_bytes_per_second": tx_rate,
    }


def next_restart_seconds():
    try:
        text = run(["systemctl", "show", "l4d2-daily-restart.timer",
                    "-p", "NextElapseUSecRealtime"])
        val = read_key_values(text).get("NextElapseUSecRealtime", "")
        if not val or val == "0":
            return None
        # Older systemd returns microseconds as a plain integer
        try:
            usec = int(val)
            if usec <= 0:
                return None
            return max(0, round(usec / 1_000_000 - time.time()))
        except ValueError:
            pass
        # Newer systemd returns a human-readable UTC string, e.g. "Sat 2026-05-23 23:30:00 UTC"
        if val.endswith(" UTC"):
            val = val[:-4]
        dt = datetime.strptime(val, "%a %Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc)
        return max(0, round(dt.timestamp() - time.time()))
    except Exception:
        return None


def fast_metrics_sample():
    global _METRICS_PREV_NET
    now_mono = time.monotonic()
    now_wall = time.time()

    cpu = cpu_percent()
    mem = memory_info().get("used_percent")

    counters = interface_counters()
    iface = default_interface()
    if iface and iface in counters:
        current = counters[iface].copy()
    else:
        selected = {k: v for k, v in counters.items() if k != "lo"}
        current = {
            "rx_bytes":   sum(v["rx_bytes"]   for v in selected.values()),
            "tx_bytes":   sum(v["tx_bytes"]   for v in selected.values()),
            "rx_packets": sum(v["rx_packets"] for v in selected.values()),
            "tx_packets": sum(v["tx_packets"] for v in selected.values()),
        } if selected else {}

    rx_bps = tx_bps = None
    with _METRICS_PREV_NET_LOCK:
        prev = _METRICS_PREV_NET
        if prev:
            elapsed = max(0, now_mono - prev["mono"])
            if elapsed > 0:
                rd = current.get("rx_bytes", 0) - prev.get("rx_bytes", 0)
                td = current.get("tx_bytes", 0) - prev.get("tx_bytes", 0)
                if rd >= 0 and td >= 0:
                    rx_bps = round(rd / elapsed, 1)
                    tx_bps = round(td / elapsed, 1)
        _METRICS_PREV_NET = {"mono": now_mono, **current}

    with _METRICS_LOCK:
        _METRICS_HISTORY.append({
            "t":      round(now_wall, 1),
            "cpu":    cpu,
            "mem":    mem,
            "rx_pkt": current.get("rx_packets", 0),
            "tx_pkt": current.get("tx_packets", 0),
            "rx_bps": rx_bps,
            "tx_bps": tx_bps,
        })


def build_scoreboard(mode="all"):
    updated = datetime.now(timezone.utc).isoformat()
    stats_db = STATS_DB if STATS_DB.exists() else LEGACY_STATS_DB
    if not stats_db.exists():
        return {"mode": mode, "updated_at": updated, "players": [], "error": "no_data"}
    try:
        con = sqlite3.connect(f"file:{stats_db}?mode=ro", uri=True)
        con.row_factory = sqlite3.Row
        if mode == "all":
            rows = con.execute(
                "SELECT p.name,"
                " SUM(s.playtime_seconds) AS playtime_seconds,"
                " SUM(s.common_kills)     AS common_kills,"
                " SUM(s.si_kills)         AS si_kills,"
                " SUM(s.witch_damage)     AS witch_damage,"
                " SUM(s.tank_damage)      AS tank_damage,"
                " SUM(s.witch_kills)      AS witch_kills,"
                " SUM(s.survivor_deaths)  AS survivor_deaths,"
                " SUM(s.survivor_incaps)  AS survivor_incaps,"
                " SUM(s.si_direct_kills)  AS si_direct_kills,"
                " SUM(s.si_incaps)        AS si_incaps,"
                " SUM(s.si_damage)        AS si_damage,"
                " SUM(s.revives)          AS revives,"
                " SUM(s.tank_as_damage)   AS tank_as_damage,"
                " SUM(s.tank_rock_hits)   AS tank_rock_hits,"
                " SUM(s.rounds_played)    AS rounds_played"
                " FROM player_stats s JOIN players p ON p.steamid = s.steamid"
                " GROUP BY s.steamid ORDER BY playtime_seconds DESC"
            ).fetchall()
        else:
            rows = con.execute(
                "SELECT p.name, s.playtime_seconds, s.common_kills, s.si_kills,"
                " s.witch_damage, s.tank_damage, s.witch_kills, s.survivor_deaths,"
                " s.survivor_incaps, s.si_direct_kills, s.si_incaps, s.si_damage,"
                " s.revives, s.tank_as_damage, s.tank_rock_hits, s.rounds_played"
                " FROM player_stats s JOIN players p ON p.steamid = s.steamid"
                " WHERE s.gamemode = ? ORDER BY s.playtime_seconds DESC",
                (mode,),
            ).fetchall()
        players = [dict(r) for r in rows]
        con.close()
        return {"mode": mode, "updated_at": updated, "players": players}
    except Exception as exc:
        return {"mode": mode, "updated_at": updated, "players": [], "error": str(exc)}


def build_status():
    errors = []
    game = {
        "online": False,
        "name": "",
        "map": "",
        "folder": "left4dead2",
        "game": "Left 4 Dead 2",
        "players": 0,
        "max_players": 0,
        "bots": 0,
        "bots_reliable": False,
        "latency_ms": None,
    }
    players = []
    try:
        game.update(query_info())
    except Exception as exc:
        errors.append({"source": "source_query_info", "message": str(exc)})
    try:
        players = query_players()
    except Exception as exc:
        errors.append({"source": "source_query_players", "message": str(exc)})

    service, srcds_pid = service_info()
    service["next_restart_seconds"] = next_restart_seconds()
    system_uptime = uptime_seconds()
    loadavg = os.getloadavg()
    status = {
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "service": service,
        "versions": version_info(),
        "game": game,
        "players": players,
        "bans": parse_bans(),
        "system": {
            "uptime_seconds": system_uptime,
            "cpu_percent": cpu_percent(),
            "memory": memory_info(),
            "load_average": [round(x, 2) for x in loadavg],
            "disk": disk_info(),
        },
        "process": process_info(srcds_pid),
        "network": network_info(),
        "errors": errors,
    }
    return status


def _bg_refresh():
    global _STATUS_CACHE
    while True:
        try:
            result = build_status()
            with _STATUS_CACHE_LOCK:
                _STATUS_CACHE = result
        except Exception:
            pass
        time.sleep(STATUS_REFRESH_INTERVAL)


def _bg_refresh_scoreboard():
    while True:
        for mode in ("all", "coop", "versus", "survival", "scavenge"):
            try:
                body = json.dumps(build_scoreboard(mode), ensure_ascii=False).encode("utf-8")
                with _SCOREBOARD_CACHE_LOCK:
                    _SCOREBOARD_CACHE[mode] = body
            except Exception:
                pass
        time.sleep(SCOREBOARD_REFRESH_INTERVAL)


def _bg_refresh_metrics():
    while True:
        try:
            fast_metrics_sample()
        except Exception:
            pass
        time.sleep(1)


# ── Rate limiting ──────────────────────────────────────────────────────────────
RATE_LIMIT_WINDOW   = 60   # seconds
RATE_LIMIT_MAX_REQS = 120  # max requests per IP per window

_rate_lock    = threading.Lock()
_rate_table   = {}   # ip -> {'count': int, 'window_start': float}
_rate_cleanup = 0.0  # timestamp of last cleanup pass

def _allow_request(ip: str) -> bool:
    global _rate_cleanup
    now = time.time()
    with _rate_lock:
        if now - _rate_cleanup > RATE_LIMIT_WINDOW * 2:
            cutoff = now - RATE_LIMIT_WINDOW
            stale = [k for k, v in _rate_table.items() if v['window_start'] < cutoff]
            for k in stale:
                del _rate_table[k]
            _rate_cleanup = now
        entry = _rate_table.get(ip)
        if entry is None or now - entry['window_start'] > RATE_LIMIT_WINDOW:
            _rate_table[ip] = {'count': 1, 'window_start': now}
            return True
        entry['count'] += 1
        return entry['count'] <= RATE_LIMIT_MAX_REQS


class Handler(BaseHTTPRequestHandler):
    server_version = "L4D2Status/1.0"

    def _client_ip(self):
        peer = self.client_address[0]
        if peer in ("127.0.0.1", "::1"):
            forwarded = self.headers.get("X-Forwarded-For", "")
            if forwarded:
                return forwarded.split(",")[0].strip() or peer
        return peer

    def do_GET(self):
        if not _allow_request(self._client_ip()):
            self.send_response(429)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Retry-After", "10")
            self.end_headers()
            self.wfile.write("rate limit exceeded\n".encode("utf-8"))
            return
        if not _concurrency.acquire(blocking=False):
            self.send_response(503)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write("server busy\n".encode("utf-8"))
            return
        try:
            self._dispatch()
        finally:
            _concurrency.release()

    def _dispatch(self):
        parsed_url = urlparse(self.path)
        path = parsed_url.path
        query = parsed_url.query
        params = parse_qs(query, keep_blank_values=True)
        if path == "/":
            if not no_query(query):
                self.send_error(400)
                return
            self.send_file(INDEX_HTML, "text/html; charset=utf-8")
        elif path == "/scoreboard":
            if not no_query(query):
                self.send_error(400)
                return
            self.send_file(SCOREBOARD_HTML, "text/html; charset=utf-8")
        elif path == "/player":
            if not no_query(query):
                self.send_error(400)
                return
            self.send_file(PLAYER_HTML, "text/html; charset=utf-8")
        elif path.startswith("/assets/"):
            if not no_query(query):
                self.send_error(400)
                return
            self.send_asset(path)
        elif path == "/dashboard":
            if not no_query(query):
                self.send_error(400)
                return
            self.send_response(301)
            self.send_header("Location", "scoreboard")
            self.end_headers()
        elif path == "/api/status.json":
            if not no_query(query):
                self.send_error(400)
                return
            with _STATUS_CACHE_LOCK:
                data = _STATUS_CACHE
            if data is None:
                data = build_status()
            body = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif path == "/api/logs.json":
            if not no_query(query):
                self.send_error(400)
                return
            body = json.dumps(server_logs(), ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif path == "/api/metrics.json":
            if not no_query(query):
                self.send_error(400)
                return
            with _METRICS_LOCK:
                data = list(_METRICS_HISTORY)
            body = json.dumps(data, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif path == "/api/scoreboard.json":
            mode = scoreboard_mode_params(params)
            if mode is None:
                self.send_error(400)
                return
            with _SCOREBOARD_CACHE_LOCK:
                body = _SCOREBOARD_CACHE.get(mode)
            if body is None:
                body = json.dumps(build_scoreboard(mode), ensure_ascii=False).encode("utf-8")
                with _SCOREBOARD_CACHE_LOCK:
                    _SCOREBOARD_CACHE[mode] = body
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif path == "/api/player/sessions.json":
            parsed = player_log_params(params)
            if parsed is None:
                self.send_error(400)
                return
            page, limit = parsed
            body = json.dumps(build_player_sessions(page, limit), ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif path == "/api/player/chats.json":
            parsed = player_log_params(params)
            if parsed is None:
                self.send_error(400)
                return
            page, limit = parsed
            body = json.dumps(build_player_chats(page, limit), ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_error(404)

    def do_HEAD(self):
        self.send_error(405)

    def do_POST(self):
        self.send_error(405)

    def log_message(self, fmt, *args):
        print(f"{self.client_address[0]} - request handled", flush=True)

    def send_file(self, path, content_type):
        try:
            body = path.read_bytes()
        except FileNotFoundError:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def send_asset(self, request_path):
        name = request_path.removeprefix("/assets/")
        if not re.fullmatch(r"[A-Za-z0-9._-]+", name):
            self.send_error(404)
            return
        asset_path = (ASSETS_DIR / name).resolve()
        try:
            asset_path.relative_to(ASSETS_DIR.resolve())
        except ValueError:
            self.send_error(404)
            return
        content_type = mimetypes.guess_type(asset_path.name)[0] or "application/octet-stream"
        self.send_file(asset_path, content_type)


def main():
    threading.Thread(target=_bg_refresh, daemon=True).start()
    threading.Thread(target=_bg_refresh_scoreboard, daemon=True).start()
    threading.Thread(target=_bg_refresh_metrics, daemon=True).start()
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    print(f"l4d2 status dashboard listening on {HOST}:{PORT}", flush=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
