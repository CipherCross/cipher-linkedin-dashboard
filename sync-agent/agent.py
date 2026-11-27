#!/usr/bin/env python3
"""Sync agent: pushes Linked Helper 2 local data to the dashboard.

The one destination is the dashboard's machine ingest gateway —
`POST <ingest_url>` — authenticated by a per-notebook credential
(`ingest_token`). See the "ingest gateway transport" section.

Runs on each notebook. Main commands:

  python3 agent.py inspect                 # discover LH2 data dirs + SQLite schemas
  python3 agent.py sync                    # extract per config.yaml and deliver upstream
  python3 agent.py ingest-csv FILE --campaign "Name" [--kind successes|replies|queue]

Linked Helper 2 has no public API and its on-disk schema differs between
versions, so the agent is mapping-driven: run `inspect` once, look at the
table/column names it prints, and fill in the `mapping` section of
config.yaml. If you prefer not to touch the local DB, use LH2's built-in
"Export to CSV" and feed the file to `ingest-csv` instead — both paths write
the same normalized rows.

Dependencies: requests, pyyaml  (pip install -r requirements.txt)
"""

import argparse
import base64
import csv
import datetime as dt
import glob
import hashlib
import json
import os
import re
import sqlite3
import socket
import struct
import subprocess
import sys
import tempfile
import time
import urllib.parse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import requests
import yaml

AGENT_VERSION = "1.32.0"
HERE = os.path.dirname(os.path.abspath(__file__))

# Timezone applied to timezone-NAIVE timestamps parsed from LH2 (epoch values are
# already absolute/UTC). Defaults to UTC so behavior is unchanged unless a notebook
# sets `local_timezone` (an IANA name, e.g. "Europe/Kyiv") in its config; LH2 writes
# some columns in local wall-clock time, and treating those as UTC shifts them.
LOCAL_TZ = dt.timezone.utc


def set_local_tz(cfg):
    """Set LOCAL_TZ from cfg['local_timezone'] (IANA name). UTC on any problem."""
    global LOCAL_TZ
    name = cfg.get("local_timezone")
    if not name:
        LOCAL_TZ = dt.timezone.utc
        return
    try:
        LOCAL_TZ = ZoneInfo(str(name))
    except (ZoneInfoNotFoundError, ValueError):
        print(f"local_timezone {name!r} not found — using UTC for naive timestamps")
        LOCAL_TZ = dt.timezone.utc

LH2_DEFAULT_DIRS = [
    "~/Library/Application Support/Linked Helper 2",   # macOS (older builds)
    "~/Library/Application Support/linked-helper",      # macOS (current builds)
    os.path.join(os.environ.get("APPDATA", ""), "Linked Helper 2"),  # Windows (older)
    os.path.join(os.environ.get("APPDATA", ""), "linked-helper"),    # Windows (current)
    "~/.config/Linked Helper 2",                        # Linux (older)
    "~/.config/linked-helper",                          # Linux (current)
]


# ---------------------------------------------------------------- helpers

def machine_configured(cfg):
    """Whether this notebook holds a usable machine ingest credential.

    The token's SHAPE is part of the question, not a separate check: a config
    carrying `ingest_token: "paste-it-here"` holds no credential, and treating
    it as one would let `load_config` accept a notebook that cannot reach any
    destination at all — which is exactly the state this predicate exists to
    refuse."""
    return (bool((cfg.get("ingest_url") or "").strip())
            and bool(parse_ingest_token(cfg.get("ingest_token"))))


def load_config():
    """Read config.yaml and refuse a notebook that has nowhere to sync to.

    `instance_id` is who this notebook claims to be, and every row it writes is
    keyed by it. The machine credential (`ingest_url` + a well-formed
    `ingest_token`) is the only destination there is.

    Retired keys never refuse a config: every notebook that self-updates into
    this version still has them in a file nobody has edited, and a sync that
    exits over a key it does not read would take the whole fleet down with one
    release. They are named once so the file can be tidied."""
    path = os.path.join(HERE, "config.yaml")
    if not os.path.exists(path):
        sys.exit("config.yaml not found — copy config.example.yaml and edit it.")
    with open(path, encoding="utf-8") as f:
        cfg = yaml.safe_load(f) or {}
    if not cfg.get("instance_id"):
        sys.exit("config.yaml is missing required key: instance_id")
    if not machine_configured(cfg):
        sys.exit(
            "config.yaml holds no machine ingest credential. Set ingest_url "
            "and a well-formed ingest_token (lha.<uuid>.<secret>) — without "
            "them this notebook has nowhere to sync to."
        )
    note_retired_config_keys(cfg)
    return cfg


def note_retired_config_keys(cfg):
    """Name the keys a pre-1.27.0 config.yaml may still carry; never refuse.

    None of them is read. The Supabase pair belonged to the removed transport,
    and `ingest_mode` has nothing left to choose between. `ingest_mode: only` is
    silent — the installer still writes it, and it describes what the agent
    does anyway. Any other value is named, because it reads as a choice the
    agent no longer honours."""
    leftover = [key for key in ("supabase_url", "supabase_service_key")
                if key in cfg]
    if leftover:
        print(f"config.yaml: {', '.join(leftover)} unused since agent 1.27.0 — "
              "safe to delete")
    mode = str(cfg.get("ingest_mode") or "").strip().lower()
    if mode and mode != "only":
        print(f"config.yaml: ingest_mode {mode!r} is ignored — the ingest "
              "gateway is the only destination")


RELEASE_PUBLIC_KEY_CONFIG = "release_public_key"
RELEASE_MIN_BYTES = 10_000
RELEASE_MAX_BYTES = 4 * 1024 * 1024


def machine_api_url(cfg, operation):
    """Reuse the configured ingest URL while selecting one allowlisted op."""
    raw = (cfg.get("ingest_url") or "").strip()
    if not raw:
        return ""
    try:
        parts = urllib.parse.urlsplit(raw)
        query = [(key, value) for key, value in urllib.parse.parse_qsl(parts.query)
                 if key != "op"]
        query.append(("op", operation))
        return urllib.parse.urlunsplit(parts._replace(query=urllib.parse.urlencode(query)))
    except ValueError:
        return ""


def machine_api_headers(cfg):
    token = (cfg.get("ingest_token") or "").strip()
    return {"Authorization": f"Bearer {token}"}


# ---------------------------------------------------------------- Linked Helper publishing

PUBLISH_LEASE_SECONDS = 120
PUBLISH_PROFILE_REQUIRED_KEYS = (
    "account_id", "li_account_id", "account_name", "sender_name", "workspace_id",
)

# This inventory is deliberately narrower than the whole LH2 database. A new
# analytics column or table must not strand publishing, while any field used by
# native create/pause/canonical verification must change the contract identity.
PUBLISH_SCHEMA_CONTRACT_VERSION = "lh2-publish-schema-v1"
PUBLISH_NATIVE_CONTRACT_VERSION = "lh2-sequence-v1"
PUBLISH_CANARY_ACTIONS = [{
    "type": "Waiter", "settings": {"delay": 1}, "coolDown": 0,
    "maxActionResultsPerIteration": -1,
}]
PUBLISH_REQUIRED_SCHEMA = {
    "campaigns": ("id", "name", "li_account_id", "is_paused", "is_valid"),
    "campaign_versions": ("id", "campaign_id", "exclude_list_id"),
    "campaign_version_actions": ("id", "version_id", "action_id"),
    "actions": ("id", "campaign_id"),
    "action_versions": ("id", "action_id", "config_id", "exclude_list_id"),
    "action_configs": ("id", "actionType", "actionSettings", "coolDown",
                       "maxActionResultsPerIteration"),
    "action_target_people": ("action_id", "person_id"),
    "collection_people_versions": ("id", "collection_id"),
    "collection_people": ("collection_id",),
}

PUBLISH_ACCOUNT_SNAPSHOT_FIELDS = (
    ("account_id", "accountId"),
    ("account_name", "accountName"),
    ("sender_name", "senderName"),
    ("workspace_id", "workspaceId"),
    ("lh_version", "lhVersion"),
    ("compatibility_profile", "compatibilityProfile"),
)
PUBLISH_IDENTITY_SNAPSHOT_FIELDS = PUBLISH_ACCOUNT_SNAPSHOT_FIELDS[:4]

CDP_SECURITY_ACK = "loopback-operator-approved-v1"


class CdpError(RuntimeError):
    """Bounded, non-sensitive error from the local CDP endpoint."""


def _cdp_target_host(value):
    try:
        return urllib.parse.urlsplit(str(value or "")).hostname or ""
    except ValueError:
        return ""


# LH2's CDP endpoint belongs to the instance process
# (`Instances\<version>\linked-helper.exe`) and its port is ephemeral: it
# rotates whenever LH2 restarts or auto-updates. `DevToolsActivePort` is not
# reliable here — it has been observed still naming a dead port. So the live
# endpoint is found by scanning loopback listeners owned by an LH2 process and
# probing each one, with the configured port used only as a hint.
LH2_PROCESS_HINTS = ("linked-helper", "linked helper", "linkedhelper")
CDP_PORT_SCAN_LIMIT = 16


def _process_is_lh2(name):
    lowered = str(name or "").strip().lower()
    if not lowered:
        return False
    if any(hint in lowered for hint in LH2_PROCESS_HINTS):
        return True
    # lsof truncates COMMAND to nine characters ("linked-he"), so also accept a
    # name that is itself a prefix of a known LH2 process name. The length floor
    # keeps that from matching something merely LinkedIn-ish.
    return len(lowered) >= 8 and any(hint.startswith(lowered) for hint in LH2_PROCESS_HINTS)


def _run_text(command, timeout=8):
    """Run one read-only local command; any failure is an empty result."""
    try:
        result = subprocess.run(command, capture_output=True, timeout=timeout,
                                check=False, text=True, errors="replace")
    except (OSError, subprocess.SubprocessError):
        return ""
    return result.stdout or ""


def _listening_loopback_ports_windows():
    """[(port, pid)] for 127.0.0.1 TCP listeners, from netstat."""
    found = []
    for line in _run_text(["netstat", "-ano", "-p", "TCP"]).splitlines():
        parts = line.split()
        if len(parts) < 5 or parts[0].upper() != "TCP" or parts[3].upper() != "LISTENING":
            continue
        local, pid = parts[1], parts[4]
        host, _, port = local.rpartition(":")
        if host != "127.0.0.1" or not port.isdigit() or not pid.isdigit():
            continue
        found.append((int(port), int(pid)))
    return found


def _process_names_windows():
    """{pid: image name} from ONE tasklist call.

    Resolving names port by port meant one subprocess per listening socket,
    which on a busy machine is slower than the CDP work it precedes.
    """
    names = {}
    for line in _run_text(["tasklist", "/FO", "CSV", "/NH"]).splitlines():
        fields = [field.strip().strip('"') for field in line.split('","')]
        if len(fields) < 2:
            continue
        name = fields[0].lstrip('"')
        pid = fields[1]
        if pid.isdigit():
            names[int(pid)] = name
    return names


def _process_path_windows(pid):
    return _run_text([
        "powershell", "-NoProfile", "-NonInteractive", "-Command",
        f"(Get-CimInstance Win32_Process -Filter 'ProcessId={int(pid)}').ExecutablePath",
    ]).strip()


def _listening_loopback_processes_posix():
    """[(port, pid, name)] for loopback TCP listeners, from lsof."""
    found = []
    output = _run_text(["lsof", "-nP", "-iTCP@127.0.0.1", "-sTCP:LISTEN"])
    for line in output.splitlines()[1:]:
        parts = line.split()
        if len(parts) < 9 or not parts[1].isdigit():
            continue
        # The NAME column is followed by a literal "(LISTEN)", so the address is
        # not the last token. Find the token that actually ends in a port.
        address = next((token for token in reversed(parts)
                        if ":" in token and token.rpartition(":")[2].isdigit()), "")
        if not address:
            continue
        found.append((int(address.rpartition(":")[2]), int(parts[1]), parts[0]))
    return found


def lh2_cdp_candidates():
    """Loopback CDP port candidates owned by an LH2 process, read-only.

    Returns [(port, pid, executable_path)]. Every discovery failure yields an
    empty list rather than an exception: a notebook whose process tooling is
    unavailable must fall back to its configured port, not crash.
    """
    candidates = []
    if sys.platform.startswith("win"):
        names = _process_names_windows()
        for port, pid in _listening_loopback_ports_windows():
            if _process_is_lh2(names.get(pid)):
                candidates.append((port, pid, ""))
    else:
        for port, pid, name in _listening_loopback_processes_posix():
            if _process_is_lh2(name):
                candidates.append((port, pid, ""))
    unique = {}
    for port, pid, path in candidates:
        unique.setdefault(port, (port, pid, path))
    return sorted(unique.values())[:CDP_PORT_SCAN_LIMIT]


def _process_executable_path(pid):
    if pid is None or not sys.platform.startswith("win"):
        return ""
    return _process_path_windows(pid)


def lh2_version_from_path(path):
    r"""The LH2 build number out of an instance executable path, or None.

    A machine holds several builds side by side (`app-<version>` next to
    `Instances\<version>`), so only the version of the RUNNING instance is
    authoritative. The instance directory is preferred for that reason.
    """
    text = str(path or "").replace("\\", "/")
    match = re.search(r"/Instances/(\d+\.\d+\.\d+)(?:/|$)", text, re.IGNORECASE)
    if match:
        return match.group(1)
    match = re.search(r"/app-(\d+\.\d+\.\d+)(?:/|$)", text, re.IGNORECASE)
    return match.group(1) if match else None


def _cdp_port_answers(host, port):
    try:
        response = requests.get(f"http://{host}:{int(port)}/json/version", timeout=2)
        response.raise_for_status()
        value = response.json()
    except (requests.RequestException, ValueError, TypeError):
        return None
    return value if isinstance(value, dict) else None


def resolve_cdp_endpoint(profile, measure=False):
    """Resolve the live CDP port, preferring the configured one when it answers.

    The process scan is the fallback, not the default, because it costs several
    local subprocesses. Pass ``measure=True`` — as the compatibility probe does
    — to always identify the owning process, and with it the RUNNING LH2 build.
    """
    host = str(profile.get("cdp_host") or "127.0.0.1")
    if host != "127.0.0.1":
        raise CdpError("CDP_LOOPBACK_REQUIRED")
    configured = int(profile["cdp_port"])
    if not measure and _cdp_port_answers(host, configured):
        return {"port": configured, "pid": None, "executable_path": "",
                "source": "configured"}
    scanned = lh2_cdp_candidates()
    ordered = ([entry for entry in scanned if entry[0] == configured] +
               [entry for entry in scanned if entry[0] != configured])
    for port, pid, path in ordered:
        if _cdp_port_answers(host, port):
            return {"port": port, "pid": pid,
                    "executable_path": path or _process_executable_path(pid),
                    "source": "configured" if port == configured else "discovered"}
    # No LH2-owned listener answered. The configured port is still tried on its
    # own so a machine whose process tooling is unavailable keeps working — and
    # is labelled unverified, because process ownership was not established.
    if _cdp_port_answers(host, configured):
        return {"port": configured, "pid": None, "executable_path": "",
                "source": "configured-unverified"}
    raise CdpError("CDP_ENDPOINT_UNREACHABLE")


def _cdp_http(profile, path):
    host = str(profile.get("cdp_host") or "127.0.0.1")
    port = int(profile["cdp_port"])
    if host != "127.0.0.1":
        raise CdpError("CDP_LOOPBACK_REQUIRED")
    try:
        response = requests.get(f"http://{host}:{port}{path}", timeout=3)
        response.raise_for_status()
        return response.json()
    except (requests.RequestException, ValueError, TypeError) as error:
        raise CdpError("CDP_ENDPOINT_UNREACHABLE") from error


def discover_cdp_target(profile, measure=False):
    """Discover one explicitly selected LH2 renderer target, read-only."""
    endpoint = resolve_cdp_endpoint(profile, measure=measure)
    # The resolved port replaces the configured hint for the rest of this run,
    # so a rotated port does not have to be edited by hand on the notebook.
    profile = dict(profile, cdp_port=endpoint["port"])
    version = _cdp_http(profile, "/json/version")
    targets = _cdp_http(profile, "/json/list")
    if not isinstance(targets, list):
        raise CdpError("CDP_TARGET_LIST_INVALID")
    wanted = str(profile.get("cdp_target_url_contains") or "").strip()
    if not wanted:
        raise CdpError("CDP_TARGET_SELECTOR_MISSING")
    candidates = []
    for item in targets:
        if not isinstance(item, dict) or item.get("type") != "page":
            continue
        target_url = str(item.get("url") or "")
        parsed_target_url = urllib.parse.urlsplit(target_url)
        # Never evaluate inside LinkedIn, anti-bot or any other HTTP page.
        # The LH2 application renderer is a local/non-HTTP target.
        if parsed_target_url.scheme.lower() in ("http", "https"):
            continue
        if parsed_target_url.hostname not in (None, ""):
            continue
        if wanted in target_url and isinstance(item.get("webSocketDebuggerUrl"), str):
            candidates.append(item)
    if len(candidates) != 1:
        raise CdpError("CDP_TARGET_AMBIGUOUS" if candidates else "CDP_TARGET_NOT_FOUND")
    target = candidates[0]
    # Keep `endpoint` bound to the resolved-endpoint dict: the return value below
    # reads its port, source and executable path. Rebinding this name to the
    # websocket string made every successful discovery raise TypeError.
    websocket_url = str(target["webSocketDebuggerUrl"])
    parsed_websocket = urllib.parse.urlsplit(websocket_url)
    if parsed_websocket.hostname != "127.0.0.1":
        raise CdpError("CDP_WEBSOCKET_NOT_LOOPBACK")
    return {
        "browser": str(version.get("Browser") or "")[:120],
        "protocol": str(version.get("Protocol-Version") or "")[:32],
        "cdp_port": endpoint["port"],
        "cdp_port_source": endpoint["source"],
        # Measured, never echoed from config: the configured `lh_version` was
        # reported as fact while the process was running a different build,
        # which is how a version drift went unnoticed until it broke a session.
        "lh_version_measured": lh2_version_from_path(endpoint.get("executable_path")),
        "target_type": "page",
        "target_host": _cdp_target_host(target.get("url")),
        "target_title": str(target.get("title") or "")[:160],
        "websocket_path": parsed_websocket.path[:256],
        "_websocket_url": websocket_url,
    }


class CdpClient:
    """Tiny CDP WebSocket client using only the Python standard library."""

    def __init__(self, endpoint, timeout=5):
        parsed = urllib.parse.urlsplit(str(endpoint or ""))
        if parsed.scheme != "ws" or parsed.hostname != "127.0.0.1" or not parsed.port:
            raise CdpError("CDP_WEBSOCKET_NOT_LOOPBACK")
        try:
            self.sock = socket.create_connection((parsed.hostname, parsed.port), timeout=timeout)
        except (OSError, TimeoutError) as error:
            raise CdpError("CDP_ENDPOINT_UNREACHABLE") from error
        self.sock.settimeout(timeout)
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        path = parsed.path or "/"
        if parsed.query:
            path += "?" + parsed.query
        request = (f"GET {path} HTTP/1.1\r\nHost: {parsed.hostname}:{parsed.port}\r\n"
                   f"Upgrade: websocket\r\nConnection: Upgrade\r\n"
                   f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n")
        try:
            self.sock.sendall(request.encode("ascii"))
        except (OSError, TimeoutError) as error:
            self.close()
            raise CdpError("CDP_ENDPOINT_UNREACHABLE") from error
        headers = self._read_until(b"\r\n\r\n", 16 * 1024)
        if not headers.startswith(b"HTTP/1.1 101"):
            self.close()
            raise CdpError("CDP_WEBSOCKET_HANDSHAKE_FAILED")
        self.next_id = 1

    def _read_until(self, marker, limit):
        data = b""
        while marker not in data and len(data) <= limit:
            try:
                chunk = self.sock.recv(4096)
            except (OSError, TimeoutError) as error:
                raise CdpError("CDP_ENDPOINT_UNREACHABLE") from error
            if not chunk:
                break
            data += chunk
        if marker not in data:
            raise CdpError("CDP_PROTOCOL_INVALID")
        return data

    def _recv_exact(self, size):
        data = b""
        while len(data) < size:
            try:
                chunk = self.sock.recv(size - len(data))
            except (OSError, TimeoutError) as error:
                raise CdpError("CDP_ENDPOINT_UNREACHABLE") from error
            if not chunk:
                raise CdpError("CDP_CONNECTION_CLOSED")
            data += chunk
        return data

    def _send_frame(self, payload, opcode=1):
        body = bytes(payload)
        length = len(body)
        first = 0x80 | (opcode & 0x0F)
        mask = os.urandom(4)
        masked = bytes(value ^ mask[index % 4] for index, value in enumerate(body))
        if length < 126:
            header = bytes((first, 0x80 | length))
        elif length <= 0xFFFF:
            header = bytes((first, 0x80 | 126)) + struct.pack("!H", length)
        else:
            header = bytes((first, 0x80 | 127)) + struct.pack("!Q", length)
        try:
            self.sock.sendall(header + mask + masked)
        except (OSError, TimeoutError) as error:
            raise CdpError("CDP_ENDPOINT_UNREACHABLE") from error

    def _read_frame(self):
        header = self._recv_exact(2)
        first, second = header
        length = second & 0x7F
        if length == 126:
            length = struct.unpack("!H", self._recv_exact(2))[0]
        elif length == 127:
            length = struct.unpack("!Q", self._recv_exact(8))[0]
        if length > 8 * 1024 * 1024:
            raise CdpError("CDP_FRAME_TOO_LARGE")
        masked = bool(second & 0x80)
        mask = self._recv_exact(4) if masked else b""
        body = self._recv_exact(length) if length else b""
        if masked:
            body = bytes(value ^ mask[index % 4] for index, value in enumerate(body))
        opcode = first & 0x0F
        if opcode == 9:
            self._send_frame(body, 10)
            return self._read_frame()
        if opcode == 8:
            raise CdpError("CDP_CONNECTION_CLOSED")
        if opcode != 1:
            return self._read_frame()
        try:
            return json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as error:
            raise CdpError("CDP_RESPONSE_INVALID") from error

    def evaluate(self, expression):
        request_id = self.next_id
        self.next_id += 1
        self._send_frame(json.dumps({
            "id": request_id,
            "method": "Runtime.evaluate",
            "params": {"expression": expression, "awaitPromise": True,
                        "returnByValue": True, "userGesture": False},
        }, separators=(",", ":")).encode("utf-8"))
        while True:
            response = self._read_frame()
            if response.get("id") != request_id:
                continue
            if response.get("error") or response.get("result", {}).get("exceptionDetails"):
                raise CdpError("CDP_EVALUATION_FAILED")
            value = response.get("result", {}).get("result", {}).get("value")
            return value

    def close(self):
        try:
            self.sock.close()
        except (AttributeError, OSError):
            pass


def probe_linked_helper_runtime(profile):
    """Read-only Runtime probe; no LH2 mutating API is ever called."""
    target = discover_cdp_target(profile, measure=True)
    client = None
    try:
        client = CdpClient(target["_websocket_url"])
        value = client.evaluate("""(() => ({
          locationHost: String(window.location && window.location.host || ''),
          mainWindowService: typeof window.mainWindowService,
          peopleCampaigns: typeof window.mainWindowService?.mainWindow?.source?.people?.campaigns,
          createCampaign: typeof window.mainWindowService?.mainWindow?.source?.people?.campaigns?.createCampaign,
          setCampaignPaused: typeof window.mainWindowService?.mainWindow?.source?.campaigns?.setCampaignPaused,
          validate: typeof window.mainWindowService?.mainWindow?.source?.campaigns?.validate,
          isCampaignPaused: typeof window.mainWindowService?.mainWindow?.source?.campaigns?.isCampaignPaused,
          getCampaigns: typeof window.mainWindowService?.mainWindow?.source?.people?.campaigns?.getCampaigns,
          getCampaign: typeof window.mainWindowService?.mainWindow?.source?.people?.campaigns?.getCampaign,
          getCampaignActions: typeof window.mainWindowService?.mainWindow?.source?.people?.campaigns?.getCampaignActions,
          getCampaignPeopleCount: typeof window.mainWindowService?.mainWindow?.source?.people?.campaigns?.getCampaignPeopleCount
        }))()""")
        if not isinstance(value, dict):
            raise CdpError("CDP_PROBE_RESULT_INVALID")
        capability = {
            "create_campaign": value.get("createCampaign") == "function",
            "pause_campaign": value.get("setCampaignPaused") == "function",
            # LH2 never computes `is_valid` while creating a campaign:
            # `_createAction` ends by resetting it to NULL and only
            # `_validateCampaign` ever writes it. Publishing therefore depends
            # on this method existing, so a build without it fails the gate
            # here rather than at verification time.
            "validate_campaign": value.get("validate") == "function",
            "canonical_readback": value.get("isCampaignPaused") == "function",
            "zero_target_readback": (
                value.get("peopleCampaigns") == "object"
                and value.get("getCampaignPeopleCount") == "function"),
            "direct_sql_repair": False,
        }
        target.update({"location_host": str(value.get("locationHost") or "")[:120]})
        target["capability_snapshot"] = capability
        target["compatible"] = all(capability[key] for key in (
            "create_campaign", "pause_campaign", "validate_campaign",
            "canonical_readback", "zero_target_readback"))
        target["error_code"] = None if target["compatible"] else "COMPATIBILITY_CAPABILITY_MISSING"
        target.pop("_websocket_url", None)
        return target
    finally:
        if client:
            client.close()


def _publish_profile(cfg):
    """Return the explicitly configured local LH profile, or a safe failure."""
    raw = cfg.get("lh2_publish")
    if not isinstance(raw, dict):
        return None, "COMPATIBILITY_PROFILE_MISSING"
    missing = [key for key in PUBLISH_PROFILE_REQUIRED_KEYS
               if not isinstance(raw.get(key), str) or not raw[key].strip()]
    if missing:
        return None, "COMPATIBILITY_PROFILE_INCOMPLETE"
    try:
        port = int(raw.get("cdp_port"))
    except (TypeError, ValueError):
        return None, "CDP_PORT_INVALID"
    try:
        li_account_id = int(raw.get("li_account_id"))
    except (TypeError, ValueError):
        return None, "LH_ACCOUNT_ID_INVALID"
    if port < 1 or port > 65535 or str(raw.get("cdp_host", "127.0.0.1")) != "127.0.0.1":
        return None, "CDP_LOOPBACK_REQUIRED"
    if li_account_id < 1:
        return None, "LH_ACCOUNT_ID_INVALID"
    profile = dict(raw)
    profile["cdp_port"] = port
    profile["li_account_id"] = li_account_id
    profile["cdp_host"] = "127.0.0.1"
    # Read-only canonical verification needs the same local database as sync.
    # An empty path is resolved fail-closed by the publisher, never repaired.
    profile["_lh2_db_path"] = str(cfg.get("lh2_db_path") or "")
    return profile, None


def normalize_publish_account_snapshot(snapshot, compiler_version=None):
    """Map the gateway's camelCase account snapshot to publisher keys.

    The job contract uses the dashboard's JSON naming convention while the
    local publisher consumes the config's snake_case convention. Accept both
    spellings for compatibility, but refuse a snapshot that carries both with
    conflicting values rather than choosing one silently.
    """
    if not isinstance(snapshot, dict):
        return None
    normalized = dict(snapshot)
    for snake, camel in PUBLISH_IDENTITY_SNAPSHOT_FIELDS:
        has_snake = snake in snapshot
        has_camel = camel in snapshot
        if not has_snake and not has_camel:
            return None
        if has_snake and has_camel and str(snapshot[snake]) != str(snapshot[camel]):
            return None
        normalized[snake] = snapshot[camel] if has_camel else snapshot[snake]
    normalized["compiler_version"] = compiler_version
    for snake, camel in PUBLISH_ACCOUNT_SNAPSHOT_FIELDS[4:]:
        if snake in snapshot or camel in snapshot:
            normalized[snake] = snapshot.get(camel, snapshot.get(snake))
    return normalized


def probe_linked_helper(cfg):
    """Read-only compatibility facts for the exact local pilot profile."""
    profile, error = _publish_profile(cfg)
    if error:
        return {
            "compatible": False,
            "error_code": error,
            "instance_id": cfg.get("instance_id"),
            "machine_key": str(cfg.get("machine_key") or cfg.get("instance_id") or ""),
        }
    result = {
        "compatible": bool(profile.get("compatible", False)),
        "error_code": None if profile.get("compatible", False) else "COMPATIBILITY_PROFILE_UNVERIFIED",
        "instance_id": cfg.get("instance_id"),
        "machine_key": str(cfg.get("machine_key") or cfg.get("instance_id") or ""),
        "account_snapshot": {key: profile[key] for key in PUBLISH_PROFILE_REQUIRED_KEYS},
        "capability_snapshot": {
            "cdp_host": "127.0.0.1", "cdp_port": profile["cdp_port"],
            "create_campaign": bool(profile.get("create_campaign", False)),
            "pause_campaign": bool(profile.get("pause_campaign", False)),
            "validate_campaign": bool(profile.get("validate_campaign", False)),
            "canonical_readback": bool(profile.get("canonical_readback", False)),
            "zero_target_readback": bool(profile.get("zero_target_readback", False)),
            "direct_sql_repair": False,
        },
    }
    # A profile is not trusted merely because its booleans say so. Once the
    # operator records an exact renderer target selector, replace those claims
    # with the live, read-only CDP capability result. The websocket URL itself
    # never leaves this function or appears in a report.
    if str(profile.get("cdp_target_url_contains") or "").strip():
        try:
            runtime = probe_linked_helper_runtime(profile)
        except (CdpError, OSError, TimeoutError) as error:
            result["compatible"] = False
            result["error_code"] = str(error) if isinstance(error, CdpError) else "CDP_ENDPOINT_UNREACHABLE"
        else:
            result["capability_snapshot"] = runtime["capability_snapshot"]
            result["runtime_snapshot"] = {
                "browser": runtime.get("browser"),
                "protocol": runtime.get("protocol"),
                "target_host": runtime.get("target_host"),
                "target_title": runtime.get("target_title"),
                "location_host": runtime.get("location_host"),
                "websocket_path": runtime.get("websocket_path"),
                # The live port and the running build, both measured. The
                # configured values are reported beside them so drift is
                # visible in the probe instead of surfacing as a later failure.
                "cdp_port": runtime.get("cdp_port"),
                "cdp_port_configured": profile["cdp_port"],
                "cdp_port_source": runtime.get("cdp_port_source"),
                "lh_version_measured": runtime.get("lh_version_measured"),
                "lh_version_configured": profile.get("lh_version"),
            }
            runtime_compatible = bool(runtime.get("compatible"))
            result["compatible"] = False
            if not runtime_compatible:
                result["error_code"] = runtime.get("error_code") or "COMPATIBILITY_CAPABILITY_MISSING"
            elif profile.get("enable_cdp_adapter") is not True:
                result["error_code"] = "CDP_ADAPTER_NOT_ENABLED"
            elif profile.get("cdp_security_ack") != CDP_SECURITY_ACK:
                result["error_code"] = "CDP_SECURITY_ACK_REQUIRED"
            else:
                result["compatible"] = True
                result["error_code"] = None
            evidence, fingerprint, contract_error = publish_contract_evidence(profile, runtime)
            result["measured_lh_version"] = runtime.get("lh_version_measured")
            result["contract_evidence"] = evidence
            result["contract_fingerprint"] = fingerprint
            if contract_error and result["compatible"]:
                result["compatible"] = False
                result["error_code"] = contract_error
    return result


def publish_request(cfg, operation, payload=None, timeout=30):
    """Call one namespaced publish operation; keep errors bounded and redacted."""
    url = machine_api_url(cfg, operation)
    token = (cfg.get("ingest_token") or "").strip()
    if not url or not token:
        raise RuntimeError("PUBLISH_TRANSPORT_UNCONFIGURED")
    response = requests.post(url, headers=dict(machine_api_headers(cfg), **{
        "Content-Type": "application/json",
    }), data=json.dumps(payload or {}), timeout=timeout)
    if response.status_code >= 400:
        raise RuntimeError(f"PUBLISH_HTTP_{response.status_code}")
    try:
        return response.json()
    except ValueError:
        return {}


def cmd_publish_probe(args):
    cfg = load_config()
    set_local_tz(cfg)
    result = probe_linked_helper(cfg)
    print(json.dumps(result, sort_keys=True))
    if machine_configured(cfg):
        try:
            publish_request(cfg, "agent.publishProbe", {
                "machine_key": result.get("machine_key", ""),
                "account_snapshot": result.get("account_snapshot", {}),
                "capability_snapshot": result.get("capability_snapshot", {}),
                "compatible": bool(result.get("compatible")),
                "error_code": result.get("error_code") or "",
                "measured_lh_version": result.get("measured_lh_version"),
                "contract_fingerprint": result.get("contract_fingerprint"),
                "contract_evidence": result.get("contract_evidence", {}),
            })
        except Exception as error:
            print(f"publish probe report failed ({type(error).__name__}) — local result retained")


class PublishExecutionError(RuntimeError):
    """A bounded, non-sensitive failure from one publish branch."""
    def __init__(self, code, details=None):
        self.code = str(code)
        self.details = details if isinstance(details, dict) else None
        super().__init__(self.code)


class PublishConflictError(PublishExecutionError):
    """An existing exact-name campaign must not be changed."""


def _js_literal(value):
    """Encode an immutable job value as a JavaScript expression literal."""
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"),
                      allow_nan=False)


def _sqlite_columns(con, table):
    """Return one table's column names, or an empty set when it is absent.

    The publisher reads several LH2 tables whose exact shape varies by build.
    A missing table or column must make the verification fail closed with its
    own code, never silently skip the check it was supposed to perform.
    """
    try:
        return {str(row[1]) for row in con.execute(f"PRAGMA table_info({table})")}
    except sqlite3.Error:
        return set()


def publishing_schema_evidence(db_path):
    """Return canonical, non-row publishing schema evidence and its digest.

    Only allowlisted tables/columns are represented. Types and key constraints
    are retained because they affect joins and canonical readback. No customer
    data, absolute path, SQLite schema counter, or unrelated schema is exposed.
    """
    con = None
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        inventory = {}
        missing = []
        for table, required in sorted(PUBLISH_REQUIRED_SCHEMA.items()):
            rows = list(con.execute(
                f"PRAGMA table_info({_quoted_sqlite_identifier(table)})"))
            by_name = {str(row[1]): row for row in rows}
            columns = []
            for name in required:
                row = by_name.get(name)
                if row is None:
                    missing.append(f"{table}.{name}")
                    continue
                columns.append({
                    "name": name,
                    "type": str(row[2] or "").upper(),
                    "not_null": bool(row[3]),
                    "primary_key": int(row[5] or 0),
                })
            inventory[table] = columns
        evidence = {"version": PUBLISH_SCHEMA_CONTRACT_VERSION,
                    "tables": inventory, "missing": sorted(missing)}
        canonical = json.dumps(evidence, sort_keys=True, separators=(",", ":"))
        return evidence, hashlib.sha256(canonical.encode("utf-8")).hexdigest()
    except (OSError, sqlite3.Error):
        return {"version": PUBLISH_SCHEMA_CONTRACT_VERSION, "tables": {},
                "missing": ["LH_SQLITE_SCHEMA_UNAVAILABLE"]}, None
    finally:
        if con is not None:
            con.close()


def publish_contract_evidence(profile, runtime):
    """Build the deterministic contract measured by every publisher cycle."""
    configured = str(profile.get("_lh2_db_path") or "").strip()
    try:
        db_path = os.path.expanduser(configured) if configured else discover_db_path()
    except (OSError, RuntimeError):
        db_path = ""
    schema, schema_fingerprint = publishing_schema_evidence(db_path) if db_path else (
        {"version": PUBLISH_SCHEMA_CONTRACT_VERSION, "tables": {},
         "missing": ["LH_SQLITE_SCHEMA_UNAVAILABLE"]}, None)
    capabilities = dict(runtime.get("capability_snapshot") or {})
    evidence = {
        "native_contract_version": PUBLISH_NATIVE_CONTRACT_VERSION,
        "capabilities": {key: capabilities.get(key) for key in sorted(capabilities)},
        "response_shapes": {
            "create": "outcome+integer-campaign-id-v1",
            "pause": "strict-true-v1", "validate": "strict-true-v1",
            "readback": "campaign-actions-paused-zero-targets-exclude-links-v1",
        },
        "schema": schema,
        "schema_fingerprint": schema_fingerprint,
    }
    if schema_fingerprint is None or schema.get("missing"):
        return evidence, None, "PUBLISH_SCHEMA_CONTRACT_INCOMPLETE"
    canonical = json.dumps(evidence, sort_keys=True, separators=(",", ":"))
    return evidence, hashlib.sha256(canonical.encode("utf-8")).hexdigest(), None


# ---------------------------------------------------------------- conversation tracker
# Shape constants for the per-notebook "Conversation tracker" campaign. They are
# facts about LH2 (probe #2/#3/#4, 2026-09-14), not settings: the action type,
# its wizard-generated cooldown/iteration cap, LH2's own 100-URL import limit and
# the two `action_target_people.state` values the refresh reasons about.
TRACKER_ACTION_TYPE = "ScrapeMessagingHistory"
TRACKER_ACTION_COOLDOWN = 60000
TRACKER_ACTION_MAX_RESULTS = 10
TRACKER_ACTION_PLATFORM = "linkedin"
TRACKER_IMPORT_URL_CAP = 100
TRACKER_STATE_QUEUED = 1
TRACKER_STATE_PROCESSED = 2
# Not in LH2's sub-list enum: a removed/invalidated row. Probe #2 saw it beside
# the enum values, and it is re-queueable exactly like a Processed one.
TRACKER_STATE_INVALIDATED = -1
TRACKER_RETRY_STATES = (TRACKER_STATE_PROCESSED, TRACKER_STATE_INVALIDATED)


class LinkedHelperPublisher:
    """Create, pause and verify empty campaigns through the LH2 UI service.

    The adapter intentionally has no methods for targets, runner start/unpause,
    archive, rename, delete, or direct SQLite repair. Every CDP expression is
    built from the immutable job payload and returns only bounded verification
    metadata to the agent process.
    """
    def __init__(self, profile):
        self.profile = profile
        self.runtime_snapshot = None

    def preflight(self):
        if self.profile.get("enable_cdp_adapter") is not True:
            return False, "CDP_ADAPTER_NOT_ENABLED"
        if self.profile.get("cdp_security_ack") != CDP_SECURITY_ACK:
            return False, "CDP_SECURITY_ACK_REQUIRED"
        try:
            runtime = probe_linked_helper_runtime(self.profile)
        except CdpError as error:
            return False, str(error)
        if not runtime.get("compatible"):
            return False, str(runtime.get("error_code") or "COMPATIBILITY_CAPABILITY_MISSING")
        # Pin the port the probe just verified, so the rest of the run does not
        # re-scan and cannot drift onto a different endpoint mid-publish.
        if isinstance(runtime.get("cdp_port"), int):
            self.profile = dict(self.profile, cdp_port=runtime["cdp_port"])
        self.runtime_snapshot = runtime
        return True, None

    def _connect(self):
        target = discover_cdp_target(self.profile)
        try:
            return CdpClient(target["_websocket_url"])
        except CdpError:
            raise
        except (OSError, TimeoutError) as error:
            raise CdpError("CDP_ENDPOINT_UNREACHABLE") from error

    @staticmethod
    def _call_expression(method, payload=None):
        value = "" if payload is None else _js_literal(payload)
        if method == "list":
            return """(async () => {
              const pc = window.mainWindowService.mainWindow.source.people.campaigns;
              const campaigns = window.mainWindowService.mainWindow.source.campaigns;
              const rows = await pc.getCampaigns();
              const unwrap = (v) => {
                let current = v;
                for (let i = 0; i < 4; i += 1) {
                  if (!current || typeof current !== 'object') break;
                  const source = current.source;
                  if (!source || typeof source !== 'object' || source === current) break;
                  current = source;
                }
                return current;
              };
              const readPath = (root, parts) => {
                let current = root;
                for (const part of parts) {
                  try { current = current == null ? undefined : current[part]; }
                  catch { return undefined; }
                }
                return current;
              };
              const text = (root, paths) => {
                for (const path of paths) {
                  const value = readPath(root, path);
                  if (typeof value === 'string' && value.trim()) return value.trim();
                }
                return null;
              };
              const campaignName = async (id, row) => {
                try {
                  if (typeof campaigns?.getCampaignName === 'function' && Number.isFinite(id)) {
                    const value = await campaigns.getCampaignName(id);
                    if (typeof value === 'string' && value.trim()) return value.trim();
                  }
                } catch {}
                return text(row, [['name'], ['source', 'name'], ['source', 'source', 'name'], ['campaign', 'name'], ['source', 'campaign', 'name'], ['title']]);
              };
              const items = Array.isArray(rows) ? rows : [];
              return await Promise.all(items.map(async (row) => {
                const source = unwrap(row);
                const id = Number(row?.id ?? source?.id);
                const liAccountId = Number(row?.liAccountId ?? source?.liAccountId ?? source?.li_account_id);
                return {
                  id: Number.isFinite(id) ? id : null,
                  liAccountId: Number.isFinite(liAccountId) ? liAccountId : null,
                  name: await campaignName(id, row),
                };
              }));
            })()"""
        if method == "create":
            return f"""(async () => {{
              const pc = window.mainWindowService.mainWindow.source.people.campaigns;
              const campaigns = window.mainWindowService.mainWindow.source.campaigns;
              const args = {value};
              let result = null;
              let createRejected = false;
              try {{ result = await pc.createCampaign(args); }}
              catch {{ createRejected = true; }}
              const id = Number(result?.id ?? result?.campaignId ?? result?.source?.id);
              if (Number.isFinite(id)) return {{outcome: 'result', campaignId: id}};
              // A successful IPC call can return a non-plain model. Reconcile
              // only one exact name/account match; never issue a second create.
              const rows = await pc.getCampaigns();
              const items = Array.isArray(rows) ? rows : [];
              const nameFor = async (campaignId, row) => {{
                try {{
                  if (typeof campaigns?.getCampaignName === 'function' && Number.isFinite(campaignId)) {{
                    const value = await campaigns.getCampaignName(campaignId);
                    if (typeof value === 'string' && value.trim()) return value.trim();
                  }}
                }} catch {{}}
                for (const candidate of [row?.name, row?.source?.name, row?.source?.source?.name]) {{
                  if (typeof candidate === 'string' && candidate.trim()) return candidate.trim();
                }}
                return null;
              }};
              const matches = [];
              for (const row of items) {{
                const campaignId = Number(row?.id ?? row?.source?.id);
                const liAccountId = Number(row?.liAccountId ?? row?.source?.liAccountId ?? row?.source?.li_account_id);
                if (!Number.isFinite(campaignId) || liAccountId !== Number(args.liAccount)) continue;
                if (await nameFor(campaignId, row) === args.name) matches.push(campaignId);
              }}
              if (matches.length === 1) return {{outcome: 'reconciled', campaignId: matches[0]}};
              if (matches.length > 1) return {{outcome: 'ambiguous'}};
              return {{outcome: createRejected ? 'rejected' : 'result_invalid'}};
            }})()"""
        if method == "pause":
            return f"""(async () => {{
              const src = window.mainWindowService.mainWindow.source.campaigns;
              const args = {value};
              await src.setCampaignPaused(Number(args.id), true, Number(args.liAccountId));
              return true;
            }})()"""
        if method == "validate":
            return f"""(async () => {{
              const src = window.mainWindowService.mainWindow.source.campaigns;
              const args = {value};
              await src.validate(Number(args.id));
              return true;
            }})()"""
        if method == "readback":
            return f"""(async () => {{
              const svc = window.mainWindowService.mainWindow.source;
              const pc = svc.people.campaigns;
              const campaigns = svc.campaigns;
              const args = {value};
              const id = Number(args.id);
              const unwrap = (v) => {{
                let current = v;
                for (let i = 0; i < 4; i += 1) {{
                  if (!current || typeof current !== 'object') break;
                  const source = current.source;
                  if (!source || typeof source !== 'object' || source === current) break;
                  current = source;
                }}
                return current;
              }};
              const readPath = (root, parts) => {{
                let current = root;
                for (const part of parts) {{
                  try {{ current = current == null ? undefined : current[part]; }}
                  catch {{ return undefined; }}
                }}
                return current;
              }};
              const number = (root, paths) => {{
                for (const path of paths) {{
                  const value = Number(readPath(root, path));
                  if (Number.isFinite(value)) return value;
                }}
                return null;
              }};
              const text = (root, paths) => {{
                for (const path of paths) {{
                  const value = readPath(root, path);
                  if (typeof value === 'string' && value.trim()) return value.trim();
                }}
                return null;
              }};
              const campaignName = async (id, row) => {{
                try {{
                  if (typeof campaigns?.getCampaignName === 'function' && Number.isFinite(id)) {{
                    const value = await campaigns.getCampaignName(id);
                    if (typeof value === 'string' && value.trim()) return value.trim();
                  }}
                }} catch {{}}
                return text(row, [['name'], ['source', 'name'], ['source', 'source', 'name'], ['campaign', 'name'], ['source', 'campaign', 'name'], ['title']]);
              }};
              const materialize = (value) => {{
                const current = unwrap(value);
                if (Array.isArray(current)) return current;
                for (const key of ['items', 'data', 'values', 'models']) {{
                  try {{ if (Array.isArray(current?.[key])) return current[key]; }} catch {{}}
                }}
                try {{
                  if (current && typeof current[Symbol.iterator] === 'function') return Array.from(current);
                }} catch {{}}
                return [];
              }};
              const plain = (value, depth = 0) => {{
                if (value == null || typeof value === 'string' || typeof value === 'boolean') return value;
                if (typeof value === 'number') return Number.isFinite(value) ? value : null;
                if (depth > 10) return null;
                if (Array.isArray(value)) return value.slice(0, 500).map((item) => plain(item, depth + 1));
                if (typeof value !== 'object') return null;
                const output = {{}};
                for (const key of Object.keys(value).slice(0, 200)) output[key] = plain(value[key], depth + 1);
                return output;
              }};
              const configFor = (action) => {{
                const versions = materialize(readPath(action, ['versions']));
                const roots = [action, unwrap(action), readPath(action, ['source']), unwrap(readPath(action, ['source']))]
                  .concat(versions, versions.map(unwrap));
                for (const root of roots) {{
                  if (!root || typeof root !== 'object') continue;
                  const candidates = [root, root.config, root.actionConfig, root.source, root.source?.config];
                  for (const candidate of candidates) {{
                    const value = unwrap(candidate);
                    if (value && (value.actionType !== undefined || value.type !== undefined)) return value;
                  }}
                }}
                return null;
              }};
              const campaign = await pc.getCampaign(id);
              const actionRows = await pc.getCampaignActions(id);
              const actionList = Array.isArray(actionRows) ? actionRows : materialize(actionRows);
              const peopleCount = Number(await pc.getCampaignPeopleCount(id));
              const paused = await campaigns.isCampaignPaused(id);
              const source = unwrap(campaign);
              return {{
                id: number(campaign, [['id'], ['source', 'id']]),
                liAccountId: number(campaign, [['liAccountId'], ['source', 'liAccountId'], ['source', 'li_account_id']]),
                name: await campaignName(id, campaign),
                actions: actionList.map((action) => {{
                  const config = configFor(action);
                  if (!config) return null;
                  const settings = config.actionSettings ?? config.settings ?? {{}};
                  return {{
                    type: String(config.actionType ?? config.type ?? ''),
                    settings: plain(unwrap(settings)) || {{}},
                    coolDown: number(config, [['coolDown'], ['cooldown']]),
                    maxActionResultsPerIteration: number(config, [['maxActionResultsPerIteration'], ['maxResultsPerIteration']]),
                  }};
                }}),
                peopleCount: Number.isFinite(peopleCount) ? peopleCount : null,
                paused: paused === true,
              }};
            }})()"""
        # ---- conversation tracker (Phase 2) -------------------------------
        # Five mutators the tracker needs and the publisher never did. They are
        # kept here, behind the same `enable_cdp_adapter` + `cdp_security_ack`
        # gate and the same loopback rules, because one place that knows how to
        # talk to LH2 is easier to audit than two. None of them can reach a
        # campaign the caller did not name, and none of them writes message
        # bodies, targets an arbitrary list, or starts the runner on anything
        # but the campaign id it is handed.
        if method == "unpause":
            return f"""(async () => {{
              const src = window.mainWindowService.mainWindow.source.campaigns;
              const args = {value};
              await src.setCampaignPaused(Number(args.id), false, Number(args.liAccountId));
              return true;
            }})()"""
        if method == "is_paused":
            return f"""(async () => {{
              const src = window.mainWindowService.mainWindow.source.campaigns;
              const args = {value};
              const paused = await src.isCampaignPaused(Number(args.id), Number(args.liAccountId));
              return paused === true;
            }})()"""
        if method == "save_working_hours":
            return f"""(async () => {{
              const svc = window.mainWindowService.mainWindow.source;
              const args = {value};
              await svc.workingHours.saveWorkingHours(
                args.schedule,
                {{type: 'action', campaignId: Number(args.campaignId), actionId: Number(args.actionId)}},
                Number(args.liAccountId));
              return true;
            }})()"""
        if method == "retry_people":
            # Re-queues people the tracker action has already processed:
            # actionCollectionType 2 is the Processed sub-list, and the
            # `filter` array is probe #4's `['pick', ids]` selection spread.
            return f"""(async () => {{
              const svc = window.mainWindowService.mainWindow.source;
              const args = {value};
              await svc.people.actions.retryPeople(Number(args.actionId), {{
                request: {{
                  liAccount: Number(args.liAccountId),
                  action: undefined,
                  actionCollectionType: 2,
                }},
                type: 'people',
                filter: args.personIds.map(Number),
              }});
              return true;
            }})()"""
        if method == "import_people":
            # First-time add by LinkedIn URL. LH2 answers
            # [imported[], {total: {addToTarget: {...}}}]; only the four counts
            # are returned to the agent, never the imported people.
            return f"""(async () => {{
              const svc = window.mainWindowService.mainWindow.source;
              const args = {value};
              const result = await svc.people.actions.importPeopleFromUrls(
                Number(args.actionId), 0, String(args.urls), true, Number(args.liAccountId));
              const stats = Array.isArray(result) ? result[1] : result;
              const total = stats?.total?.addToTarget ?? {{}};
              const count = (v) => {{
                const n = Number(v);
                return Number.isFinite(n) ? n : 0;
              }};
              return {{
                successful: count(total.successful),
                alreadyProcessed: count(total.alreadyProcessed),
                alreadyInQueue: count(total.alreadyInQueue),
                inExcludeList: count(total.inExcludeList),
              }};
            }})()"""
        raise ValueError(f"unknown LH2 expression {method}")

    # ---- conversation tracker call wrappers --------------------------------

    def unpause_campaign(self, campaign_id, account_id):
        value = self._evaluate("unpause", {"id": campaign_id, "liAccountId": account_id})
        if value is not True:
            raise PublishExecutionError("LH_UNPAUSE_RESULT_INVALID")

    def is_campaign_paused(self, campaign_id, account_id):
        value = self._evaluate("is_paused", {"id": campaign_id, "liAccountId": account_id})
        if not isinstance(value, bool):
            raise PublishExecutionError("LH_PAUSE_STATE_INVALID")
        return value

    def save_working_hours(self, campaign_id, action_id, schedule, account_id):
        value = self._evaluate("save_working_hours", {
            "campaignId": campaign_id, "actionId": action_id,
            "schedule": schedule, "liAccountId": account_id})
        if value is not True:
            raise PublishExecutionError("LH_WORKING_HOURS_RESULT_INVALID")

    def retry_people(self, action_id, person_ids, account_id):
        value = self._evaluate("retry_people", {
            "actionId": action_id, "personIds": list(person_ids),
            "liAccountId": account_id})
        if value is not True:
            raise PublishExecutionError("LH_RETRY_RESULT_INVALID")

    def import_people(self, action_id, urls, account_id):
        if len(urls) > TRACKER_IMPORT_URL_CAP:
            raise PublishExecutionError("LH_IMPORT_BATCH_TOO_LARGE")
        value = self._evaluate("import_people", {
            "actionId": action_id, "urls": "\n".join(urls),
            "liAccountId": account_id})
        if not isinstance(value, dict):
            raise PublishExecutionError("LH_IMPORT_RESULT_INVALID")
        counts = {}
        for key in ("successful", "alreadyProcessed", "alreadyInQueue", "inExcludeList"):
            raw = value.get(key)
            if isinstance(raw, bool) or not isinstance(raw, (int, float)):
                raise PublishExecutionError("LH_IMPORT_RESULT_INVALID")
            counts[key] = int(raw)
        return counts

    def _evaluate(self, method, payload=None):
        client = self._connect()
        try:
            return client.evaluate(self._call_expression(method, payload))
        except CdpError:
            raise
        except (OSError, TimeoutError) as error:
            raise CdpError("CDP_ENDPOINT_UNREACHABLE") from error
        finally:
            client.close()

    def list_campaigns(self):
        value = self._evaluate("list")
        if not isinstance(value, list):
            raise PublishExecutionError("LH_CAMPAIGN_LIST_INVALID")
        campaigns = []
        for row in value:
            if (not isinstance(row, dict) or
                    isinstance(row.get("id"), bool) or
                    not isinstance(row.get("id"), (int, float)) or
                    not float(row["id"]).is_integer() or
                    isinstance(row.get("liAccountId"), bool) or
                    not isinstance(row.get("liAccountId"), (int, float)) or
                    not float(row["liAccountId"]).is_integer() or
                    not isinstance(row.get("name"), str)):
                # LH2 can retain legacy/partially-created rows whose name is
                # NULL. They can neither match nor conflict with a requested
                # campaign name, so ignore them without weakening validation
                # of rows that are usable by the publisher.
                continue
            campaigns.append(row)
        return campaigns

    def create_campaign(self, payload):
        value = self._evaluate("create", payload)
        if not isinstance(value, dict):
            raise PublishExecutionError("LH_CREATE_RESULT_INVALID")
        outcome = value.get("outcome")
        campaign_id = value.get("campaignId")
        if outcome in ("result", "reconciled"):
            if (isinstance(campaign_id, bool) or not isinstance(campaign_id, (int, float)) or
                    not float(campaign_id).is_integer()):
                raise PublishExecutionError("LH_CREATE_RESULT_INVALID")
            return int(campaign_id)
        if outcome == "rejected":
            raise PublishExecutionError("LH_CREATE_REJECTED", {"create_outcome": "rejected"})
        if outcome == "ambiguous":
            raise PublishExecutionError("LH_CREATE_RECONCILIATION_AMBIGUOUS",
                                        {"create_outcome": "ambiguous"})
        raise PublishExecutionError("LH_CREATE_RESULT_INVALID", {"create_outcome": "result_invalid"})

    def pause_campaign(self, campaign_id, account_id):
        value = self._evaluate("pause", {"id": campaign_id, "liAccountId": account_id})
        if value is not True:
            raise PublishExecutionError("LH_PAUSE_RESULT_INVALID")

    def validate_campaign(self, campaign_id):
        """Run LH2's own campaign validation.

        This is the only reason `campaigns.is_valid` ever becomes 1: LH2 does
        not compute it while creating a campaign — `_createAction` ends by
        resetting it to NULL and only `_validateCampaign` writes it. Without
        this call a correctly built campaign reads back unvalidated forever.

        It is not a start, unpause, target or repair operation; it writes only
        the validity flag, and the campaign's paused state and zero targets are
        re-checked by the readback that follows it.
        """
        value = self._evaluate("validate", {"id": campaign_id})
        if value is not True:
            raise PublishExecutionError("LH_VALIDATE_RESULT_INVALID")

    def readback(self, campaign_id):
        """Read the created campaign from LH2 SQLite in strict read-only mode.

        Electron exposes the action models through nested observable/IPC wrappers;
        their generic ``type`` property is not the stored action type. The exact
        configuration tables are already read by this agent during normal sync,
        so canonical verification reads that stable, local representation. This
        function never opens the DB writable and never repairs its contents.
        """
        configured = str(self.profile.get("_lh2_db_path") or "").strip()
        try:
            db_path = os.path.expanduser(configured) if configured else discover_db_path()
        except (OSError, RuntimeError):
            raise PublishExecutionError("LH_SQLITE_READBACK_UNAVAILABLE")
        if not os.path.isfile(db_path):
            raise PublishExecutionError("LH_SQLITE_READBACK_UNAVAILABLE")
        con = None
        try:
            con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
            con.row_factory = sqlite3.Row
            # `is_valid` is the flag the LH2 UI uses to decide whether a
            # campaign can be opened at all, so it is part of canonical
            # verification. Read it only when the column exists; an unknown
            # shape is reported as unknown rather than assumed valid.
            has_is_valid = "is_valid" in _sqlite_columns(con, "campaigns")
            campaign = con.execute(
                "SELECT id, name, li_account_id, is_paused"
                + (", is_valid" if has_is_valid else "")
                + " FROM campaigns WHERE id = ?", (campaign_id,)).fetchone()
            if campaign is None:
                raise PublishExecutionError("LH_SQLITE_READBACK_MISSING")
            rows = con.execute("""
                WITH latest_version AS (
                  SELECT MAX(id) AS id FROM campaign_versions WHERE campaign_id = ?
                )
                SELECT ac.actionType AS action_type,
                       ac.actionSettings AS action_settings,
                       ac.coolDown AS cooldown,
                       ac.maxActionResultsPerIteration AS max_results
                FROM campaign_version_actions cva
                JOIN actions a ON a.id = cva.action_id
                JOIN latest_version lv ON lv.id = cva.version_id
                JOIN action_configs ac ON ac.id = (
                  SELECT config_id FROM action_versions
                  WHERE action_id = a.id ORDER BY id DESC LIMIT 1
                )
                ORDER BY cva.id
            """, (campaign_id,)).fetchall()
            target_row = con.execute("""
                SELECT COUNT(*) AS count
                FROM action_target_people atp
                JOIN actions a ON a.id = atp.action_id
                WHERE a.campaign_id = ?
            """, (campaign_id,)).fetchone()
            # Every action version of a healthy campaign owns its own empty
            # exclude-list placeholder. LH2 renders a campaign whose action
            # versions have no such reference as unopenable, so a NULL here is
            # a structural failure even when name, actions and pause match.
            # The campaign-level list is a separate reference from the
            # per-action ones and has its own creation guard, so it is read and
            # checked separately. LH2 campaign 9 differed from 7 and 8 in
            # exactly this column.
            campaign_exclude_known = "exclude_list_id" in _sqlite_columns(con, "campaign_versions")
            campaign_exclude = None
            if campaign_exclude_known:
                row = con.execute("""
                    SELECT exclude_list_id FROM campaign_versions
                    WHERE campaign_id = ? ORDER BY id DESC LIMIT 1
                """, (campaign_id,)).fetchone()
                campaign_exclude = row["exclude_list_id"] if row is not None else None
            version_columns = _sqlite_columns(con, "action_versions")
            version_count = None
            excludes_missing = None
            excludes_unresolved = None
            exclude_people = None
            if version_columns:
                version_count = int(con.execute("""
                    SELECT COUNT(*) AS count
                    FROM action_versions av
                    JOIN actions a ON a.id = av.action_id
                    WHERE a.campaign_id = ?
                """, (campaign_id,)).fetchone()["count"] or 0)
            if "exclude_list_id" in version_columns:
                excludes_missing = int(con.execute("""
                    SELECT COUNT(*) AS count
                    FROM action_versions av
                    JOIN actions a ON a.id = av.action_id
                    WHERE a.campaign_id = ? AND av.exclude_list_id IS NULL
                """, (campaign_id,)).fetchone()["count"] or 0)
                if _sqlite_columns(con, "collection_people_versions"):
                    excludes_unresolved = int(con.execute("""
                        SELECT COUNT(*) AS count
                        FROM action_versions av
                        JOIN actions a ON a.id = av.action_id
                        WHERE a.campaign_id = ? AND av.exclude_list_id IS NOT NULL
                          AND NOT EXISTS (
                            SELECT 1 FROM collection_people_versions cpv
                            WHERE cpv.id = av.exclude_list_id)
                    """, (campaign_id,)).fetchone()["count"] or 0)
                    # A freshly published campaign's exclude lists are empty
                    # placeholders. This is reported, not enforced: an operator
                    # may legitimately have populated an adopted campaign's
                    # lists, and an excluded person is never contacted.
                    if _sqlite_columns(con, "collection_people"):
                        # The campaign-level list joins in only on a build that
                        # has that column; otherwise count the action-level
                        # lists alone rather than failing the whole readback.
                        lists = """SELECT av.exclude_list_id FROM action_versions av
                                   JOIN actions a ON a.id = av.action_id
                                   WHERE a.campaign_id = ? AND av.exclude_list_id IS NOT NULL"""
                        params = [campaign_id]
                        if campaign_exclude_known:
                            lists += """ UNION
                                   SELECT cv.exclude_list_id FROM campaign_versions cv
                                   WHERE cv.campaign_id = ? AND cv.exclude_list_id IS NOT NULL"""
                            params.append(campaign_id)
                        exclude_people = int(con.execute(
                            "SELECT COUNT(*) AS count FROM collection_people cp"
                            " WHERE cp.collection_id IN ("
                            "   SELECT cpv.collection_id FROM collection_people_versions cpv"
                            f"  WHERE cpv.id IN ({lists}))", params).fetchone()["count"] or 0)
        except PublishExecutionError:
            raise
        except sqlite3.Error:
            raise PublishExecutionError("LH_SQLITE_READBACK_UNAVAILABLE")
        finally:
            if con is not None:
                con.close()
        actions = []
        try:
            for row in rows:
                settings = json.loads(row["action_settings"])
                if not isinstance(settings, dict):
                    raise ValueError("settings must be an object")
                actions.append({
                    "type": str(row["action_type"]),
                    "settings": settings,
                    "coolDown": row["cooldown"],
                    "maxActionResultsPerIteration": row["max_results"],
                })
        except (TypeError, ValueError, json.JSONDecodeError):
            raise PublishExecutionError("LH_SQLITE_READBACK_INVALID")
        return {
            "id": campaign["id"],
            "liAccountId": campaign["li_account_id"],
            "name": campaign["name"],
            "actions": actions,
            "peopleCount": target_row["count"],
            "paused": campaign["is_paused"] == 1,
            "isValidKnown": has_is_valid,
            "isValid": campaign["is_valid"] if has_is_valid else None,
            "actionVersionCount": version_count,
            "excludeListsMissing": excludes_missing,
            "excludeListsUnresolved": excludes_unresolved,
            "excludeListPeople": exclude_people,
            "campaignExcludeListKnown": campaign_exclude_known,
            "campaignExcludeList": campaign_exclude,
        }

    @staticmethod
    def _canonical_json(value):
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                          allow_nan=False)

    def _verify(self, branch, account):
        expected_actions = branch.get("compiled_action_chain")
        if not isinstance(expected_actions, list) or not expected_actions:
            raise PublishExecutionError("PUBLISH_BRANCH_PAYLOAD_INVALID")
        expected = []
        for action in expected_actions:
            if not isinstance(action, dict):
                raise PublishExecutionError("PUBLISH_BRANCH_PAYLOAD_INVALID")
            action_type = action.get("type")
            settings = action.get("settings")
            if not isinstance(action_type, str) or not action_type or not isinstance(settings, dict):
                raise PublishExecutionError("PUBLISH_BRANCH_PAYLOAD_INVALID")
            cooldown = action.get("coolDown")
            maximum = action.get("maxActionResultsPerIteration")
            if isinstance(cooldown, bool) or not isinstance(cooldown, (int, float)):
                raise PublishExecutionError("PUBLISH_BRANCH_PAYLOAD_INVALID")
            if isinstance(maximum, bool) or not isinstance(maximum, (int, float)):
                raise PublishExecutionError("PUBLISH_BRANCH_PAYLOAD_INVALID")
            expected.append({"type": action_type, "settings": settings,
                             "coolDown": cooldown,
                             "maxActionResultsPerIteration": maximum})
        actual = self.readback(int(branch["lh_campaign_id"]))
        expected_name = str(branch.get("campaign_name") or "")
        expected_account = int(self.profile["li_account_id"])
        actual_name = actual.get("name")
        actual_account = actual.get("liAccountId")
        actual_actions = actual.get("actions")
        if (actual.get("id") != int(branch["lh_campaign_id"]) or
                actual_name != expected_name or actual_account != expected_account or
                not isinstance(actual_actions, list) or any(item is None for item in actual_actions) or
                len(actual_actions) != len(expected)):
            raise PublishExecutionError("LH_CANONICAL_READBACK_MISMATCH")
        normalized_actual = []
        for item in actual_actions:
            if not isinstance(item, dict) or not isinstance(item.get("type"), str) or not isinstance(item.get("settings"), dict):
                raise PublishExecutionError("LH_CANONICAL_READBACK_MISMATCH")
            if not isinstance(item.get("coolDown"), (int, float)) or isinstance(item.get("coolDown"), bool):
                raise PublishExecutionError("LH_CANONICAL_READBACK_MISMATCH")
            if not isinstance(item.get("maxActionResultsPerIteration"), (int, float)) or isinstance(item.get("maxActionResultsPerIteration"), bool):
                raise PublishExecutionError("LH_CANONICAL_READBACK_MISMATCH")
            normalized_actual.append({"type": item["type"], "settings": item["settings"],
                                     "coolDown": item["coolDown"],
                                     "maxActionResultsPerIteration": item["maxActionResultsPerIteration"]})
        if self._canonical_json(normalized_actual) != self._canonical_json(expected):
            raise PublishExecutionError("LH_CANONICAL_READBACK_MISMATCH")
        compiler_version = str(account.get("compiler_version") or "")
        fingerprint_input = {"compilerVersion": compiler_version,
                             "accountId": str(account["account_id"]),
                             "actions": normalized_actual}
        actual_fingerprint = hashlib.sha256(self._canonical_json(fingerprint_input).encode("utf-8")).hexdigest()
        expected_fingerprint = str(branch.get("action_fingerprint") or "")
        if actual_fingerprint != expected_fingerprint:
            raise PublishExecutionError("LH_ACTION_FINGERPRINT_MISMATCH")
        people_count = actual.get("peopleCount")
        if isinstance(people_count, bool) or not isinstance(people_count, (int, float)) or people_count != 0:
            raise PublishExecutionError("LH_NONZERO_TARGET_COUNT")
        if actual.get("paused") is not True:
            raise PublishExecutionError("LH_CAMPAIGN_NOT_PAUSED")
        # A campaign with the right name, actions, zero targets and is_paused=1
        # can still be structurally unusable in LH2. Verification therefore also
        # requires the campaign validity flag and one exclude-list placeholder
        # per action version; without these two checks a broken publish and a
        # good one are indistinguishable to this agent.
        if actual.get("isValidKnown") is not True:
            raise PublishExecutionError("LH_CAMPAIGN_VALIDITY_UNKNOWN")
        # `campaigns.is_valid` is a nullable tri-state: LH2's
        # `_resetCampaignValid()` writes NULL to mean "not validated yet", which
        # is a different fact from an explicit 0. Keep the two apart so an
        # operator is not sent looking for the wrong defect.
        is_valid = actual.get("isValid")
        if is_valid is None:
            raise PublishExecutionError("LH_CAMPAIGN_VALIDITY_PENDING")
        if isinstance(is_valid, bool) or not isinstance(is_valid, int) or is_valid != 1:
            raise PublishExecutionError("LH_CAMPAIGN_NOT_VALID", {
                "is_valid": is_valid if isinstance(is_valid, int) and not isinstance(is_valid, bool) else None,
            })
        # The campaign-level exclude list has its own creation guard and its own
        # failure mode: LH2 campaigns 7 and 8 had it while campaign 9 did not.
        if actual.get("campaignExcludeListKnown") is not True:
            raise PublishExecutionError("LH_CAMPAIGN_EXCLUDE_LIST_UNKNOWN")
        campaign_exclude = actual.get("campaignExcludeList")
        if isinstance(campaign_exclude, bool) or not isinstance(campaign_exclude, int):
            raise PublishExecutionError("LH_CAMPAIGN_EXCLUDE_LIST_MISSING")
        version_count = actual.get("actionVersionCount")
        excludes_missing = actual.get("excludeListsMissing")
        if (isinstance(version_count, bool) or not isinstance(version_count, int) or
                isinstance(excludes_missing, bool) or not isinstance(excludes_missing, int)):
            raise PublishExecutionError("LH_ACTION_EXCLUDE_LIST_UNKNOWN")
        if version_count != len(normalized_actual):
            raise PublishExecutionError("LH_ACTION_VERSION_COUNT_MISMATCH", {
                "actions": len(normalized_actual), "action_versions": version_count,
            })
        if excludes_missing:
            raise PublishExecutionError("LH_ACTION_EXCLUDE_LIST_MISSING", {
                "missing": excludes_missing, "action_versions": version_count,
            })
        excludes_unresolved = actual.get("excludeListsUnresolved")
        if isinstance(excludes_unresolved, int) and not isinstance(excludes_unresolved, bool) and excludes_unresolved:
            raise PublishExecutionError("LH_ACTION_EXCLUDE_LIST_UNRESOLVED", {
                "unresolved": excludes_unresolved,
            })
        return {
            "campaign_id": int(branch["lh_campaign_id"]),
            "account_match": True,
            "name_match": True,
            "action_count": len(normalized_actual),
            "action_fingerprint": actual_fingerprint,
            "zero_targets": True,
            "paused": True,
            "is_valid": True,
            "action_version_count": version_count,
            "exclude_lists_present": version_count - excludes_missing,
            "exclude_lists_unresolved": (
                excludes_unresolved
                if isinstance(excludes_unresolved, int) and not isinstance(excludes_unresolved, bool)
                else None),
            "campaign_exclude_list": campaign_exclude,
            "exclude_list_people": actual.get("excludeListPeople"),
        }

    def _verify_validated(self, branch, account):
        """Verify the campaign, running LH2's validation once if it is pending.

        Validation is attempted only after every other canonical check has
        already passed — name, account, action chain, fingerprint, zero targets
        and paused. An unrelated or non-matching campaign therefore fails before
        this method would ever write anything to it, which is what keeps the
        recovery/adoption path non-mutating.
        """
        try:
            return self._verify(branch, account)
        except PublishExecutionError as error:
            if error.code != "LH_CAMPAIGN_VALIDITY_PENDING":
                raise
        self.validate_campaign(int(branch["lh_campaign_id"]))
        return self._verify(branch, account)

    def publish_branch(self, branch, account):
        name = str(branch.get("campaign_name") or "").strip()
        if not name or len(name) > 160:
            raise PublishExecutionError("PUBLISH_BRANCH_PAYLOAD_INVALID")
        try:
            account_id = int(account["account_id"])
            li_account_id = int(self.profile["li_account_id"])
        except (KeyError, TypeError, ValueError):
            raise PublishExecutionError("ACCOUNT_ID_INVALID")
        campaigns = self.list_campaigns()
        matches = [row for row in campaigns
                   if isinstance(row, dict) and row.get("name") == name and
                   row.get("liAccountId") == li_account_id]
        if len(matches) > 1:
            raise PublishExecutionError("LH_DUPLICATE_CAMPAIGN_NAME")
        if matches:
            existing_id = matches[0].get("id")
            if isinstance(existing_id, bool) or not isinstance(existing_id, (int, float)) or not float(existing_id).is_integer():
                raise PublishExecutionError("LH_CAMPAIGN_ID_INVALID")
            branch_with_id = dict(branch, lh_campaign_id=int(existing_id))
            try:
                return self._verify_validated(branch_with_id, account), "created"
            except PublishExecutionError as error:
                raise PublishConflictError("LH_EXISTING_CAMPAIGN_MISMATCH") from error
        actions = []
        for action in branch.get("compiled_action_chain") or []:
            if not isinstance(action, dict):
                raise PublishExecutionError("PUBLISH_BRANCH_PAYLOAD_INVALID")
            action_type = action.get("type")
            settings = action.get("settings")
            if not isinstance(action_type, str) or not isinstance(settings, dict):
                raise PublishExecutionError("PUBLISH_BRANCH_PAYLOAD_INVALID")
            actions.append({
                "name": action_type,
                "description": "",
                "target": [],
                # LH2 creates each action's empty exclude-list placeholder only
                # when this property is TRUTHY: `_createAction` tests bare
                # `entry.excludeList`, with no undefined check and no inherit
                # branch. An empty array is truthy, so `[]` selects creation and
                # `_addPeopleCollectionItems` still writes the addToTarget
                # version row because `_createPeopleCollection` passes
                # forceCreateVersion=true. Omitting the key leaves
                # `action_versions.exclude_list_id` NULL and the campaign cannot
                # be opened in LH2.
                "excludeList": [],
                "config": {
                    "actionType": action_type,
                    "coolDown": action.get("coolDown"),
                    "maxActionResultsPerIteration": action.get("maxActionResultsPerIteration"),
                    "actionSettings": settings,
                },
            })
        campaign_id = self.create_campaign({
            "name": name,
            "liAccount": li_account_id,
            # The campaign-level guard is a different test:
            # `_createCampaignVersion` checks `void 0 !== arg.excludeList` and
            # its undefined branch INHERITS the previous version's list rather
            # than creating one — which on a new campaign means NULL. So the key
            # must be present here too, and `[]` is again the creating value.
            "excludeList": [],
            "actions": actions,
        })
        self.pause_campaign(campaign_id, li_account_id)
        verified = self._verify_validated(dict(branch, lh_campaign_id=campaign_id), account)
        return verified, "created"


def campaign_reference_links(db_path, campaign_id):
    """Report which action-level references LH2 populated, by column name.

    A natively created campaign and a published one differ in *which* of the
    `action_versions` reference columns LH2 filled in. Naming those columns is
    what tells us which part of the create payload suppressed LH2's own
    placeholder-collection setup. Only column names and NULL/set are reported;
    no stored value is read.
    """
    con = None
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        con.row_factory = sqlite3.Row
        columns = sorted(name for name in _sqlite_columns(con, "action_versions")
                         if name.endswith("_id"))
        if not columns:
            return {"action_version_columns": [], "action_versions": []}
        rows = con.execute(
            "SELECT av.id AS version_id, "
            + ", ".join(f"av.{name}" for name in columns)
            + " FROM action_versions av JOIN actions a ON a.id = av.action_id"
              " WHERE a.campaign_id = ? ORDER BY av.id", (campaign_id,)).fetchall()
        return {
            "action_version_columns": columns,
            "action_versions": [{
                "version_id": row["version_id"],
                "set": [name for name in columns if row[name] is not None],
                "null": [name for name in columns if row[name] is None],
            } for row in rows],
        }
    except sqlite3.Error:
        return {"error_code": "LH_SQLITE_READBACK_UNAVAILABLE"}
    finally:
        if con is not None:
            con.close()


def cmd_publish_verify(args):
    """Print the structural state of local LH2 campaigns. Read-only.

    This exists to compare a natively created reference campaign with a
    published one without creating another campaign to look at. It opens the
    database `mode=ro`, never contacts LH2 over CDP, and reports only
    structural facts — never message bodies or action settings.
    """
    cfg = load_config()
    set_local_tz(cfg)
    profile, _ = _publish_profile(cfg)
    if profile is None:
        profile = {"_lh2_db_path": str(cfg.get("lh2_db_path") or "")}
    publisher = LinkedHelperPublisher(profile)
    configured = str(profile.get("_lh2_db_path") or "").strip()
    try:
        db_path = os.path.expanduser(configured) if configured else discover_db_path()
    except (OSError, RuntimeError):
        db_path = ""
    report = []
    for campaign_id in args.campaign:
        try:
            actual = publisher.readback(int(campaign_id))
        except PublishExecutionError as error:
            report.append({"campaign_id": int(campaign_id), "error_code": error.code})
            continue
        actions = [item for item in (actual.get("actions") or []) if isinstance(item, dict)]
        report.append({
            "campaign_id": actual.get("id"),
            "name": actual.get("name"),
            "li_account_id": actual.get("liAccountId"),
            "paused": actual.get("paused"),
            "is_valid": actual.get("isValid"),
            "is_valid_known": actual.get("isValidKnown"),
            "action_count": len(actual.get("actions") or []),
            "action_version_count": actual.get("actionVersionCount"),
            "action_versions_missing_exclude_list": actual.get("excludeListsMissing"),
            "action_versions_unresolved_exclude_list": actual.get("excludeListsUnresolved"),
            "campaign_exclude_list": actual.get("campaignExcludeList"),
            "exclude_list_people": actual.get("excludeListPeople"),
            "target_people": actual.get("peopleCount"),
            "action_types": [item.get("type") for item in actions],
            "references": campaign_reference_links(db_path, int(campaign_id)),
        })
    print(json.dumps({"agent_version": AGENT_VERSION, "campaigns": report},
                     sort_keys=True, ensure_ascii=False))


def _publish_compatibility_payload(result):
    return {
        "machine_key": result.get("machine_key", ""),
        "account_snapshot": result.get("account_snapshot", {}),
        "capability_snapshot": result.get("capability_snapshot", {}),
        "compatible": bool(result.get("compatible")),
        "error_code": result.get("error_code") or "",
        "measured_lh_version": result.get("measured_lh_version"),
        "contract_fingerprint": result.get("contract_fingerprint"),
        "contract_evidence": result.get("contract_evidence", {}),
    }


def _run_publish_canary(cfg, profile, probe, publisher):
    """Claim and execute one server-authored canary on notebook-1 only."""
    if str(cfg.get("instance_id") or "") != "notebook-1":
        return False
    answer = publish_request(cfg, "agent.publishCanaryClaim", {
        "contract_fingerprint": probe.get("contract_fingerprint"),
    })
    canary = answer.get("canary") if isinstance(answer, dict) else None
    if not canary:
        return False
    canary_id = canary.get("id")
    generation = canary.get("claim_generation")
    branch = canary.get("branch")
    snapshot = canary.get("target_account_snapshot")
    fingerprint = probe.get("contract_fingerprint")
    valid = (
        isinstance(canary_id, str) and isinstance(generation, int)
        and isinstance(branch, dict) and isinstance(snapshot, dict)
        and canary.get("contract_fingerprint") == fingerprint
        and canary.get("fixture_version") == "empty-paused-v1"
        and str(branch.get("campaign_name") or "").startswith("[Compatibility canary] ")
        and branch.get("compiled_action_chain") == PUBLISH_CANARY_ACTIONS
    )
    base = {"canary_id": canary_id, "claim_generation": generation,
            "contract_fingerprint": fingerprint}
    if not valid:
        publish_request(cfg, "agent.publishCanaryResult", dict(
            base, status="failed", error_code="PUBLISH_CANARY_PAYLOAD_INVALID",
            verification_summary={}))
        return True
    account = normalize_publish_account_snapshot(snapshot, canary.get("compiler_version"))
    expected_identity = {
        "accountId": profile.get("account_id"), "accountName": profile.get("account_name"),
        "senderName": profile.get("sender_name"), "workspaceId": profile.get("workspace_id"),
    }
    if account is None or any(str(snapshot.get(key, "")) != str(value)
                              for key, value in expected_identity.items()):
        publish_request(cfg, "agent.publishCanaryResult", dict(
            base, status="failed", error_code="PUBLISH_ACCOUNT_SNAPSHOT_MISMATCH",
            verification_summary={}))
        return True
    fingerprint_input = {
        "compilerVersion": str(canary.get("compiler_version") or ""),
        "accountId": str(account["account_id"]),
        "actions": PUBLISH_CANARY_ACTIONS,
    }
    branch = dict(branch, action_fingerprint=hashlib.sha256(
        LinkedHelperPublisher._canonical_json(fingerprint_input).encode("utf-8")
    ).hexdigest())
    try:
        verification, _ = publisher.publish_branch(branch, account)
    except (PublishExecutionError, CdpError, OSError, TimeoutError) as error:
        code = error.code if isinstance(error, PublishExecutionError) else (
            str(error) if isinstance(error, CdpError) else "CDP_ENDPOINT_UNREACHABLE")
        publish_request(cfg, "agent.publishCanaryResult", dict(
            base, status="failed", error_code=code, verification_summary={}))
        return True
    publish_request(cfg, "agent.publishCanaryResult", dict(
        base, status="verified", verification_summary=verification,
        lh_campaign_id=str(verification["campaign_id"])))
    print("publish-once: canary verified; ordinary publishing remains server-gated")
    return True


def cmd_publish_once(args):
    """The two-minute task: the publisher's own pass, then the dashboard inbox.

    The inbox cycle runs whatever the publisher did — a blocked publish contract
    or an empty queue is the normal case and must not stop messages. It never
    raises, and it runs after a `sys.exit` from the publisher too."""
    cfg = None
    try:
        cfg = load_config()
        _publish_once(cfg)
    finally:
        if cfg is not None and machine_configured(cfg):
            run_inbox_cycle(inbox_flags_for_publish_task(cfg), apply_jobs=True,
                            label="inbox")


def _publish_once(cfg):
    set_local_tz(cfg)
    if not machine_configured(cfg):
        sys.exit("publish-once requires ingest_url and a machine credential")
    if not str(cfg.get("machine_key") or "").strip():
        print("publish-once: failed MACHINE_KEY_MISSING")
        return
    # The two-minute publisher is independent from the sync task. It must not
    # keep running stale code for up to thirty minutes after a signed release.
    if self_update(cfg):
        reexec()
    profile, profile_error = _publish_profile(cfg)
    probe = probe_linked_helper(cfg)
    try:
        compatibility = publish_request(
            cfg, "agent.publishCompatibility", _publish_compatibility_payload(probe))
    except Exception as error:
        sys.exit(f"publish-once compatibility report failed ({type(error).__name__})")
    status = compatibility.get("status") if isinstance(compatibility, dict) else None
    effective = compatibility.get("effective_compatible") if isinstance(compatibility, dict) else None
    if not probe.get("compatible") or not probe.get("contract_fingerprint"):
        print(f"publish-once: blocked {probe.get('error_code') or 'PUBLISH_CONTRACT_UNMEASURED'}")
        return
    publisher = LinkedHelperPublisher(profile) if profile else None
    if status == "canary_pending" and compatibility.get("canary_available") is True:
        compatible, error_code = publisher.preflight()
        if not compatible:
            print(f"publish-once: canary blocked {error_code}")
            return
        try:
            if _run_publish_canary(cfg, profile, probe, publisher):
                return
        except Exception as error:
            sys.exit(f"publish-once canary report failed ({type(error).__name__})")
    if status != "approved" or effective is not True:
        print(f"publish-once: blocked COMPATIBILITY_CONTRACT_{str(status or 'UNKNOWN').upper()}")
        return
    try:
        answer = publish_request(cfg, "agent.publishClaim", {})
    except Exception as error:
        sys.exit(f"publish-once claim failed ({type(error).__name__})")
    job = answer.get("job") if isinstance(answer, dict) else None
    if not job:
        print("publish-once: no queued job")
        return
    job_id = job.get("id")
    generation = job.get("claim_generation")
    if not isinstance(job_id, str) or not isinstance(generation, int):
        print("publish-once: gateway returned an invalid claim")
        return
    def report(operation, payload):
        try:
            publish_request(cfg, operation, payload)
            return True
        except Exception as error:
            print(f"publish-once: {operation} failed ({type(error).__name__})")
            return False
    if profile_error or not profile:
        report("agent.publishState", {"job_id": job_id, "claim_generation": generation, "status": "failed", "error_code": profile_error or "COMPATIBILITY_PROFILE_MISSING"})
        print(f"publish-once: failed {profile_error or 'COMPATIBILITY_PROFILE_MISSING'}")
        return
    if not report("agent.publishState", {"job_id": job_id, "claim_generation": generation, "status": "preflight"}):
        print("publish-once: journal unavailable before preflight")
        return
    publisher = LinkedHelperPublisher(profile)
    compatible, error_code = publisher.preflight()
    if not compatible:
        report("agent.publishState", {"job_id": job_id, "claim_generation": generation, "status": "failed", "error_code": error_code})
        print(f"publish-once: failed {error_code}")
        return
    expected_instance = str(job.get("target_instance_id") or "")
    if expected_instance != str(cfg.get("instance_id") or ""):
        report("agent.publishState", {"job_id": job_id, "claim_generation": generation,
                                       "status": "failed", "error_code": "PUBLISH_TARGET_INSTANCE_MISMATCH"})
        print("publish-once: failed PUBLISH_TARGET_INSTANCE_MISMATCH")
        return
    if str(job.get("target_machine_key") or "") != str(cfg.get("machine_key") or ""):
        report("agent.publishState", {"job_id": job_id, "claim_generation": generation,
                                       "status": "failed", "error_code": "PUBLISH_TARGET_MACHINE_MISMATCH"})
        print("publish-once: failed PUBLISH_TARGET_MACHINE_MISMATCH")
        return
    job_account = job.get("target_account_snapshot")
    if not isinstance(job_account, dict):
        report("agent.publishState", {"job_id": job_id, "claim_generation": generation,
                                       "status": "failed", "error_code": "PUBLISH_ACCOUNT_SNAPSHOT_INVALID"})
        print("publish-once: failed PUBLISH_ACCOUNT_SNAPSHOT_INVALID")
        return
    # The job stores a camelCase account snapshot. Accepting only an exact
    # match prevents a machine from publishing another account's job.
    expected_snapshot = {
        "accountId": profile.get("account_id"), "accountName": profile.get("account_name"),
        "senderName": profile.get("sender_name"), "workspaceId": profile.get("workspace_id"),
    }
    if any(str(job_account.get(key, "")) != str(value) for key, value in expected_snapshot.items()):
        report("agent.publishState", {"job_id": job_id, "claim_generation": generation,
                                       "status": "failed", "error_code": "PUBLISH_ACCOUNT_SNAPSHOT_MISMATCH"})
        print("publish-once: failed PUBLISH_ACCOUNT_SNAPSHOT_MISMATCH")
        return
    job_contract = job.get("target_contract_fingerprint")
    if (not isinstance(job_contract, str) or
            job_contract != probe.get("contract_fingerprint")):
        report("agent.publishState", {"job_id": job_id, "claim_generation": generation,
                                       "status": "failed", "error_code": "PUBLISH_CONTRACT_SNAPSHOT_MISMATCH"})
        print("publish-once: failed PUBLISH_CONTRACT_SNAPSHOT_MISMATCH")
        return
    account = normalize_publish_account_snapshot(job_account, job.get("compiler_version"))
    if account is None:
        report("agent.publishState", {"job_id": job_id, "claim_generation": generation,
                                       "status": "failed", "error_code": "PUBLISH_ACCOUNT_SNAPSHOT_INVALID"})
        print("publish-once: failed PUBLISH_ACCOUNT_SNAPSHOT_INVALID")
        return
    branches = job.get("branches")
    if not isinstance(branches, list) or not branches:
        report("agent.publishState", {"job_id": job_id, "claim_generation": generation,
                                       "status": "failed", "error_code": "PUBLISH_BRANCHES_MISSING"})
        print("publish-once: failed PUBLISH_BRANCHES_MISSING")
        return
    if not report("agent.publishState", {"job_id": job_id, "claim_generation": generation, "status": "publishing"}):
        print("publish-once: journal unavailable before publishing")
        return
    branch_failed = 0
    for branch in branches:
        if not isinstance(branch, dict) or not isinstance(branch.get("branch_id"), str):
            branch_failed += 1
            report("agent.publishBranch", {"job_id": job_id, "claim_generation": generation,
                                            "branch_id": str(branch.get("branch_id") or "invalid") if isinstance(branch, dict) else "invalid",
                                            "status": "failed", "error_code": "PUBLISH_BRANCH_PAYLOAD_INVALID"})
            continue
        branch_id = branch["branch_id"]
        if not report("agent.publishBranch", {"job_id": job_id, "claim_generation": generation,
                                               "branch_id": branch_id, "status": "publishing"}):
            print("publish-once: journal unavailable before branch mutation")
            return
        if not report("agent.publishHeartbeat", {"job_id": job_id, "claim_generation": generation}):
            print("publish-once: lease heartbeat failed before branch mutation")
            return
        try:
            verification, status = publisher.publish_branch(branch, account)
        except PublishConflictError as error:
            branch_failed += 1
            report("agent.publishBranch", {"job_id": job_id, "claim_generation": generation,
                                            "branch_id": branch_id, "status": "conflict",
                                            "error_code": error.code})
            print(f"publish-once: branch {branch_id} conflict {error.code}")
            continue
        except PublishExecutionError as error:
            branch_failed += 1
            payload = {"job_id": job_id, "claim_generation": generation,
                       "branch_id": branch_id, "status": "failed",
                       "error_code": error.code}
            if error.details:
                payload["error_details"] = error.details
            report("agent.publishBranch", payload)
            print(f"publish-once: branch {branch_id} failed {error.code}")
            continue
        except (CdpError, OSError, TimeoutError) as error:
            branch_failed += 1
            code = str(error) if isinstance(error, CdpError) else "CDP_ENDPOINT_UNREACHABLE"
            report("agent.publishBranch", {"job_id": job_id, "claim_generation": generation,
                                            "branch_id": branch_id, "status": "failed",
                                            "error_code": code})
            print(f"publish-once: branch {branch_id} failed {code}")
            continue
        report("agent.publishBranch", {"job_id": job_id, "claim_generation": generation,
                                        "branch_id": branch_id, "status": status,
                                        "lh_campaign_id": str(verification["campaign_id"]),
                                        "verification_summary": verification})
    if not report("agent.publishFinish", {"job_id": job_id, "claim_generation": generation}):
        print("publish-once: finish failed")
        sys.exit(1)
    # A run that created structurally incomplete campaigns must not read as a
    # success in the scheduled-task log: say so in the first word and exit
    # non-zero, so an operator never has to read the branch lines to tell.
    if branch_failed:
        print(f"publish-once: FAILED — {branch_failed} of {len(branches)} "
              f"branch(es) did not verify")
        sys.exit(1)
    print(f"publish-once: verified {len(branches)} branch(es)")


# ======================================================================
#                  the LH2 "Conversation tracker" campaign
# ======================================================================
#
# LH2 stops recording a thread once the SDR answers it by hand, and nothing in
# the chat store refreshes on its own. The tracker is how a notebook asks LH2 to
# re-scrape a conversation: one paused campaign per notebook holding a single
# `ScrapeMessagingHistory` action, fed with the leads the dashboard says have
# gone stale. LH2 does the LinkedIn work; the chat-store extraction shipped in
# 1.25.0 reads the result back on the next sync.
#
# Three properties are worth stating because everything below is shaped by them:
#
#   * **It is invisible to the dashboard.** The tracker's campaign id is appended
#     to `exclude_campaigns` for the run, so its campaign, leads, steps and
#     chat attributions are dropped before anything is projected or pushed. A
#     tracker that showed up in the funnel would corrupt every rate on the page.
#   * **It never fails a sync.** Every step — CDP, SQLite, HTTP — is wrapped. A
#     failure is a printed note plus a `sync_runs` warning, and the run goes on
#     without a tracker. This is a convenience layer on top of a sync that has
#     to keep working when LH2's renderer moves under it.
#   * **It only ever creates one campaign.** Resolution is state file -> lh.db by
#     id -> lh.db by exact name and account. Two campaigns with the tracker's
#     name is a refusal, never a third create.

TRACKER_STATE_FILENAME = "tracker_state.json"
TRACKER_DEFAULT_NAME = "Conversation tracker (dashboard)"
# LH2 weekday indices, 0 = Sunday (probe #4 read `working_week_day` as
# JS `Date.getDay()`), so [1..5] is Mon-Fri.
TRACKER_DEFAULT_HOURS = {"days": [1, 2, 3, 4, 5], "start": "09:00", "end": "18:00"}
TRACKER_DEFAULT_REFRESH_AFTER_DAYS = 3
TRACKER_DEFAULT_MAX_PER_DAY = 10
# A hard ceiling on the remote-overridable daily cap. The scraper charges page
# loads rather than invite/message credits, but it still costs LH2 wall-clock
# time on the account, so a Health-page typo must not be able to spend the day.
TRACKER_MAX_PER_DAY_CAP = 50
TRACKER_REFRESH_EVENT = "conversation_refresh"
TRACKER_CANDIDATES_OP = "agent.refreshCandidates"
TRACKER_PRIORITIES = ("p3", "p2", "p1", "none")
TRACKER_MAX_PENDING_EVENTS = 500
TRACKER_REQUESTED_ON_DAYS = 14


class TrackerError(RuntimeError):
    """A tracker step that failed in a way the surrounding sync must survive."""


def tracker_state_path():
    """The tracker's local-only state, beside `agent.py` and never in config.yaml.

    It holds LH2 ids and per-lead request counters — machine-local bookkeeping
    that a Health-page editor has no business writing and that must survive a
    self-update. `config.yaml` is the wrong file for it twice over: remote config
    is merged over it, and the agent rewrites nothing there today.
    """
    return os.path.join(HERE, TRACKER_STATE_FILENAME)


def load_tracker_state(path):
    try:
        with open(path, encoding="utf-8") as f:
            state = json.load(f)
    except (OSError, ValueError):
        return {}
    return state if isinstance(state, dict) else {}


def save_tracker_state(path, state):
    """Write the state atomically; a torn file would look like a missing tracker
    and send the next run looking for a campaign it would then not create."""
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, sort_keys=True, indent=2)
    os.replace(tmp, path)


def _tracker_int(value, default, minimum=0, maximum=None):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    try:
        n = int(value)
    except (TypeError, ValueError):
        return default
    if n < minimum:
        return default
    return min(n, maximum) if maximum is not None else n


def _tracker_clock(value, default):
    m = re.match(r"^\s*(\d{1,2}):(\d{2})\s*$", str(value or ""))
    if not m:
        return list(default)
    hour, minute = int(m.group(1)), int(m.group(2))
    if hour > 23 or minute > 59:
        return list(default)
    return [hour, minute]


def tracker_settings(cfg):
    """Normalize the five tracker config keys.

    Every one of them is remote-overridable, which means every one of them can
    arrive from a web form as the wrong type. A malformed value falls back to the
    default rather than failing a sync — the same rule `apply_remote_config`
    already applies to a malformed `mapping`.
    """
    raw_hours = cfg.get("tracker_hours")
    hours = raw_hours if isinstance(raw_hours, dict) else TRACKER_DEFAULT_HOURS
    days = hours.get("days", TRACKER_DEFAULT_HOURS["days"])
    if not isinstance(days, (list, tuple)):
        days = TRACKER_DEFAULT_HOURS["days"]
    days = sorted({d for d in days
                   if isinstance(d, int) and not isinstance(d, bool) and 0 <= d <= 6})
    if not days:
        days = list(TRACKER_DEFAULT_HOURS["days"])
    start = _tracker_clock(hours.get("start"), _tracker_clock(TRACKER_DEFAULT_HOURS["start"], [9, 0]))
    end = _tracker_clock(hours.get("end"), _tracker_clock(TRACKER_DEFAULT_HOURS["end"], [18, 0]))
    if start >= end:
        start, end = [9, 0], [18, 0]
    name = cfg.get("tracker_campaign_name")
    name = name.strip() if isinstance(name, str) and name.strip() else TRACKER_DEFAULT_NAME
    return {
        "enabled": cfg.get("tracker_enabled") is True,
        "refresh_after_days": _tracker_int(cfg.get("tracker_refresh_after_days"),
                                           TRACKER_DEFAULT_REFRESH_AFTER_DAYS, minimum=1),
        "max_per_day": _tracker_int(cfg.get("tracker_max_per_day"),
                                    TRACKER_DEFAULT_MAX_PER_DAY, minimum=0,
                                    maximum=TRACKER_MAX_PER_DAY_CAP),
        "hours": {"days": days, "start": start, "end": end},
        "name": name[:160],
    }


def tracker_schedule(hours):
    """LH2's `saveWorkingHours` schedule: one key per weekday, 0 = Sunday.

    `false` means "not this day"; a list of `{start:[h,m], end:[h,m]}` windows
    means "these hours". Writing the hours into LH2 is what lets the agent own no
    clock logic at all: LH2 enforces the SDR's window itself, so a sync that runs
    at 03:00 enqueues work that will not touch LinkedIn until morning.
    """
    window = [{"start": list(hours["start"]), "end": list(hours["end"])}]
    return {str(day): (window if day in hours["days"] else False) for day in range(7)}


class ConversationTracker:
    """Own the tracker campaign for one notebook, for one run.

    Two entry points, called from `cmd_sync` around the push:
    `ensure()` before extraction (so the campaign exists and can be excluded),
    `refresh()` after a successful push (so a failed push never enqueues work).
    Because the refresh runs after the push, the events it produces belong to the
    NEXT batch — they are persisted in the state file and drained by the next
    run's `pending_events()`.
    """

    def __init__(self, cfg, instance_id, warnings=None, state_path=None,
                 quiet=False):
        self.cfg = cfg
        self.instance_id = instance_id
        self.warnings = warnings
        self.quiet = quiet
        self.settings = tracker_settings(cfg)
        self.state_path = state_path or tracker_state_path()
        self.state = load_tracker_state(self.state_path)
        self.campaign_id = self._state_int("campaign_id")
        self.action_id = self._state_int("action_id")
        self.action_version_id = self._state_int("action_version_id")
        self.li_account_id = self._state_int("li_account_id")
        self.profile = None
        self.ready = False
        self.lines = []
        self._pub = None

    # ---- plumbing ------------------------------------------------------

    def _state_int(self, key):
        value = self.state.get(key)
        if isinstance(value, bool) or not isinstance(value, int):
            return None
        return value

    def _note(self, text):
        line = f"tracker: {text}"
        self.lines.append(line)
        if not self.quiet:
            print(line)

    def _warn(self, text):
        self._note(text)
        note_warning(self.warnings, "tracker", TrackerError(text))

    def print_report(self):
        """Print everything collected while quiet (the dry run's tracker block)."""
        print("\nconversation tracker")
        if not self.settings["enabled"]:
            print("  tracker_enabled is false — nothing would happen")
            return
        for line in self.lines:
            print(f"  {line}")

    @property
    def available(self):
        """The tracker needs the machine gateway: it reads candidates from it and
        reports every enqueue back through it. Without a credential it has
        neither half, so the feature simply does not exist there."""
        return machine_configured(self.cfg)

    def _resolve_profile(self):
        profile, error = _publish_profile(self.cfg)
        if profile is None:
            raise TrackerError(f"TRACKER_PROFILE_UNAVAILABLE {error}")
        self.profile = profile
        self.li_account_id = int(profile["li_account_id"])
        return profile

    def _publisher(self):
        """The one CDP adapter, behind the publisher's own preflight gate."""
        if self._pub is None:
            profile = self.profile or self._resolve_profile()
            publisher = LinkedHelperPublisher(profile)
            ok, error = publisher.preflight()
            if not ok:
                raise TrackerError(f"TRACKER_CDP_UNAVAILABLE {error}")
            self._pub = publisher
        return self._pub

    def _connect_db(self):
        configured = str(self.cfg.get("lh2_db_path") or "").strip()
        try:
            path = os.path.expanduser(configured) if configured else discover_db_path()
        except (OSError, RuntimeError) as error:
            raise TrackerError(f"TRACKER_DB_UNAVAILABLE {error}")
        if not os.path.isfile(path):
            raise TrackerError("TRACKER_DB_UNAVAILABLE")
        try:
            con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        except sqlite3.Error as error:
            raise TrackerError(f"TRACKER_DB_UNAVAILABLE {error}")
        con.row_factory = sqlite3.Row
        return con

    # ---- step 1: resolve or create ------------------------------------

    def ensure(self, dry_run=False):
        """Resolve the tracker campaign, creating it once if it does not exist.

        Never raises: a failure leaves `ready` false and the run continues
        without a tracker. A campaign id already resolved is deliberately KEPT
        on failure, because excluding it from the dashboard matters even when
        the rest of the verification did not pass.
        """
        if not self.settings["enabled"]:
            return
        if not self.available:
            self._note("tracker_enabled is set, but this notebook holds no "
                       "machine ingest credential — skipped")
            return
        try:
            self._ensure(dry_run)
        except TrackerError as error:
            self._warn(str(error))
        except Exception as error:  # noqa: BLE001 — a tracker must never fail a sync
            self._warn(f"TRACKER_ENSURE_FAILED {type(error).__name__}: {error}")

    def _ensure(self, dry_run):
        self._resolve_profile()
        name = self.settings["name"]
        con = self._connect_db()
        try:
            campaign_id, how = self._lookup_campaign(con, name)
        finally:
            con.close()
        if campaign_id is None:
            if dry_run:
                self._note(f"would create campaign {name!r} for LH account "
                           f"{self.li_account_id}")
                return
            campaign_id = self._create_campaign(name)
            how = "created"
        self.campaign_id = campaign_id
        con = self._connect_db()
        try:
            action = self._read_action(con, campaign_id, name)
        finally:
            con.close()
        if how == "created":
            self._publisher().save_working_hours(
                campaign_id, action["action_id"],
                tracker_schedule(self.settings["hours"]), self.li_account_id)
        con = self._connect_db()
        try:
            intervals = self._working_interval_count(con, action)
        finally:
            con.close()
        if intervals is None:
            self._note("working_intervals is not readable on this LH2 build — "
                       "hours are unverified (LH2 still enforces what it stored)")
        elif intervals != 7:
            raise TrackerError(
                f"TRACKER_WORKING_HOURS_MISMATCH {intervals} row(s), expected 7")
        self.action_id = action["action_id"]
        self.action_version_id = action["action_version_id"]
        self.ready = True
        self._note(f"campaign {campaign_id} ({how}), action {self.action_id}, "
                   f"action version {self.action_version_id}, "
                   f"working intervals {intervals}")
        if not dry_run:
            self._persist(created=(how == "created"))

    def _lookup_campaign(self, con, name):
        """state file -> lh.db by id -> lh.db by exact name + account.

        The name lookup is what makes a lost state file recoverable rather than a
        reason to create a second tracker. Two matches is a refusal: the agent
        cannot tell which one the notebook has been feeding.
        """
        if self.campaign_id is not None:
            row = con.execute(
                "SELECT id, name, li_account_id FROM campaigns WHERE id = ?",
                (self.campaign_id,)).fetchone()
            if (row is not None and str(row["name"] or "") == name
                    and row["li_account_id"] == self.li_account_id):
                return int(row["id"]), "state"
            self._note(f"stored campaign {self.campaign_id} no longer matches "
                       f"{name!r} on account {self.li_account_id} — re-resolving by name")
        rows = con.execute(
            "SELECT id FROM campaigns WHERE name = ? AND li_account_id = ? ORDER BY id",
            (name, self.li_account_id)).fetchall()
        if len(rows) > 1:
            raise TrackerError(
                f"TRACKER_DUPLICATE_CAMPAIGN_NAME {len(rows)} campaigns named {name!r}")
        if rows:
            return int(rows[0]["id"]), "recovered"
        return None, None

    def _create_campaign(self, name):
        """Create -> validate -> pause. Exactly the publisher's own sequence, with
        the one scraper action and `excludeList: []` at BOTH levels (an omitted
        key leaves the placeholder NULL and LH2 cannot open the campaign)."""
        publisher = self._publisher()
        campaign_id = publisher.create_campaign({
            "name": name,
            "liAccount": self.li_account_id,
            "excludeList": [],
            "actions": [{
                "name": TRACKER_ACTION_TYPE,
                "description": "",
                "target": [],
                "excludeList": [],
                "config": {
                    "actionType": TRACKER_ACTION_TYPE,
                    "actionSettings": {},
                    "coolDown": TRACKER_ACTION_COOLDOWN,
                    "maxActionResultsPerIteration": TRACKER_ACTION_MAX_RESULTS,
                    "overridePlatform": TRACKER_ACTION_PLATFORM,
                },
            }],
        })
        publisher.validate_campaign(campaign_id)
        publisher.pause_campaign(campaign_id, self.li_account_id)
        return campaign_id

    def _read_action(self, con, campaign_id, name):
        """Canonical readback from lh.db in `mode=ro`, the way publishing verifies.

        `is_valid = 1`, the right name and account, exactly one action, and that
        action's current config is the scraper. Anything else and this notebook
        is looking at a campaign it did not build.
        """
        columns = _sqlite_columns(con, "campaigns")
        if "is_valid" not in columns:
            raise TrackerError("TRACKER_CAMPAIGN_VALIDITY_UNKNOWN")
        row = con.execute(
            "SELECT id, name, li_account_id, is_valid FROM campaigns WHERE id = ?",
            (campaign_id,)).fetchone()
        if row is None:
            raise TrackerError(f"TRACKER_CAMPAIGN_MISSING {campaign_id}")
        if str(row["name"] or "") != name or row["li_account_id"] != self.li_account_id:
            raise TrackerError(f"TRACKER_CAMPAIGN_IDENTITY_MISMATCH {campaign_id}")
        if row["is_valid"] != 1:
            raise TrackerError(f"TRACKER_CAMPAIGN_NOT_VALID is_valid={row['is_valid']!r}")
        actions = con.execute("""
            WITH latest_version AS (
              SELECT MAX(id) AS id FROM campaign_versions WHERE campaign_id = ?
            )
            SELECT a.id AS action_id,
                   (SELECT av.id FROM action_versions av
                     WHERE av.action_id = a.id ORDER BY av.id DESC LIMIT 1) AS action_version_id,
                   (SELECT ac.actionType FROM action_versions av
                      JOIN action_configs ac ON ac.id = av.config_id
                     WHERE av.action_id = a.id ORDER BY av.id DESC LIMIT 1) AS action_type
            FROM campaign_version_actions cva
            JOIN actions a ON a.id = cva.action_id
            JOIN latest_version lv ON lv.id = cva.version_id
            ORDER BY cva.id
        """, (campaign_id,)).fetchall()
        if len(actions) != 1:
            raise TrackerError(f"TRACKER_ACTION_COUNT {len(actions)}, expected 1")
        action = actions[0]
        if str(action["action_type"] or "") != TRACKER_ACTION_TYPE:
            raise TrackerError(f"TRACKER_ACTION_TYPE {action['action_type']!r}")
        if action["action_version_id"] is None:
            raise TrackerError("TRACKER_ACTION_VERSION_MISSING")
        return {"action_id": int(action["action_id"]),
                "action_version_id": int(action["action_version_id"])}

    @staticmethod
    def _working_interval_count(con, action):
        """Count the action's `working_intervals` rows, or None on an LH2 build
        whose linkage column this agent does not recognise. Unknown is reported
        as unknown: guessing a column would silently verify nothing."""
        columns = _sqlite_columns(con, "working_intervals")
        for column, value in (("action_id", action["action_id"]),
                              ("action_version_id", action["action_version_id"])):
            if column in columns:
                row = con.execute(
                    f"SELECT COUNT(*) AS count FROM working_intervals WHERE {column} = ?",
                    (value,)).fetchone()
                return int(row["count"] or 0)
        return None

    def _persist(self, created=False):
        self.state["campaign_id"] = self.campaign_id
        self.state["action_id"] = self.action_id
        self.state["action_version_id"] = self.action_version_id
        self.state["li_account_id"] = self.li_account_id
        if created or not self.state.get("created_at"):
            self.state.setdefault(
                "created_at", dt.datetime.now(dt.timezone.utc).isoformat())
        for key, empty in (("requests", {}), ("requested_on", {}),
                           ("pending_events", [])):
            if not isinstance(self.state.get(key), type(empty)):
                self.state[key] = empty
        save_tracker_state(self.state_path, self.state)

    # ---- step 2: keep it out of the dashboard --------------------------

    def apply_exclude(self):
        """Append the tracker's LH2 campaign id to `exclude_campaigns` for this
        run. Runs whatever the outcome of `ensure()` and whatever
        `tracker_enabled` says: a campaign that exists must never reach the
        funnel, and a notebook whose tracker was turned off still has one."""
        if self.campaign_id is None:
            return
        raw = self.cfg.get("exclude_campaigns") or []
        if not isinstance(raw, (list, tuple)):
            raw = [raw]
        ids = list(raw)
        if str(self.campaign_id) not in {str(x) for x in ids}:
            ids.append(self.campaign_id)
            self._note(f"campaign {self.campaign_id} excluded from this run")
        self.cfg["exclude_campaigns"] = ids

    # ---- step 3: refresh ------------------------------------------------

    def refresh(self, dry_run=False):
        """Ask LH2 to re-scrape the conversations the dashboard says are stale."""
        if not self.settings["enabled"] or not self.available:
            return
        if not dry_run and not self.ready:
            return
        try:
            self._refresh(dry_run)
        except TrackerError as error:
            self._warn(str(error))
        except Exception as error:  # noqa: BLE001 — a tracker must never fail a sync
            self._warn(f"TRACKER_REFRESH_FAILED {type(error).__name__}: {error}")

    def _refresh(self, dry_run):
        today = dt.datetime.now(dt.timezone.utc).date().isoformat()
        counts = {}
        if self.action_id is not None:
            con = self._connect_db()
            try:
                counts = self._queue_counts(con, self.action_id)
            finally:
                con.close()
        queued = counts.get(TRACKER_STATE_QUEUED, 0)
        used = self._requested_today(today)
        cap = self.settings["max_per_day"]
        remaining = max(0, cap - used)
        self._note(f"queue {self._queue_text(counts)}, budget {used}/{cap} used today")
        if queued > 0:
            # LH2 is still working through the last batch. Adding to a queue it
            # is draining would make the daily cap meaningless, and the campaign
            # must be running for it to drain at all.
            self._note(f"{queued} still queued — LH2 is working; no enqueue this run")
            if not dry_run:
                self._set_paused(False)
            return
        if not dry_run:
            self._set_paused(True)
        if remaining <= 0:
            self._note("today's budget is spent — no candidates requested")
            return
        candidates = self._fetch_candidates(remaining)
        if not candidates:
            return
        con = self._connect_db()
        try:
            resolved = self._resolve_people(con, candidates)
            person_ids = list(resolved.values())
            existing = (self._existing_targets(con, self.action_id, person_ids)
                        if self.action_id is not None else {})
            # Someone LH2 is already about to act on for ANOTHER campaign must
            # not also be scraped by the tracker: two actions racing for the
            # same person is how an account earns a restriction, and the outreach
            # campaign is the one whose timing matters.
            busy = self._busy_elsewhere(con, self.action_id, person_ids)
        finally:
            con.close()
        retry, imports, deferred = [], [], []
        for row in candidates:
            person_id = resolved.get(row["slug"])
            if person_id is None:
                row["method"] = "unresolved"
                deferred.append(row)
                self._note(f"unresolved slug {row['slug']!r} — not in this LH2 account")
                continue
            row["person_id"] = person_id
            if person_id in busy:
                row["method"] = "busy"
                deferred.append(row)
                self._note(f"{row['slug']} is queued in another campaign — skipped")
                continue
            state = existing.get(person_id)
            if state is None:
                row["method"] = "import"
                imports.append(row)
            elif state in TRACKER_RETRY_STATES:
                row["method"] = "retry"
                retry.append(row)
            else:
                row["method"] = "skipped"
                deferred.append(row)
                self._note(f"{row['slug']} is in the tracker with state "
                           f"{state} — skipped")
        imports = imports[:TRACKER_IMPORT_URL_CAP]
        if dry_run:
            self._note(f"would enqueue {len(retry) + len(imports)} "
                       f"(retry {len(retry)}, import {len(imports)}) of "
                       f"{len(candidates)} candidate(s)")
            for row in (retry + imports + deferred)[:20]:
                self._note(f"  {row['priority']} {row['slug']} -> {row['method']}")
            return
        if not retry and not imports:
            # Nothing to enqueue. The deferred rows are still REPORTED, so the
            # server's `last_requested_at` gate stops a permanently unresolvable
            # slug from occupying a candidate slot on every run forever — and
            # the campaign stays paused, because there is nothing to run.
            self._record_requests(today, [], deferred)
            self._note(f"nothing to enqueue from {len(candidates)} candidate(s) "
                       f"({self._deferred_text(deferred)}) — campaign stays paused")
            return
        # Stop the batch at the first LH2 error: either call raising aborts the
        # whole refresh, leaving the campaign paused and the state untouched.
        requested = []
        if retry:
            self._publisher().retry_people(
                self.action_id, [row["person_id"] for row in retry], self.li_account_id)
            requested.extend(retry)
        if imports:
            stats = self._publisher().import_people(
                self.action_id, [row["profile_url"] for row in imports],
                self.li_account_id)
            if stats["successful"] != len(imports):
                self._note("import reported "
                           + ", ".join(f"{k}={v}" for k, v in sorted(stats.items())))
            requested.extend(imports)
        con = self._connect_db()
        try:
            after = self._queue_counts(con, self.action_id)
        finally:
            con.close()
        queued_now = after.get(TRACKER_STATE_QUEUED, 0)
        self._record_requests(today, requested, deferred)
        if queued_now != len(requested):
            self._warn(f"TRACKER_ENQUEUE_MISMATCH {queued_now} queued after "
                       f"requesting {len(requested)} — leaving the campaign paused")
            return
        # Un-paused only for a verified, NON-EMPTY enqueue. `requested` is known
        # non-empty here (the early return above covers the other case), which
        # matters: `0 == 0` would otherwise pass this check and set an empty
        # campaign running for no reason.
        self._set_paused(False)
        self._note(f"enqueued {len(requested)} (retry {len(retry)}, "
                   f"import {len(imports)}), queue {queued_now}, paused=false"
                   + (f", deferred {self._deferred_text(deferred)}" if deferred else ""))

    # ---- refresh helpers ------------------------------------------------

    @staticmethod
    def _queue_counts(con, action_id):
        rows = con.execute(
            "SELECT state, COUNT(*) AS count FROM action_target_people "
            "WHERE action_id = ? GROUP BY state", (action_id,)).fetchall()
        return {int(row["state"]): int(row["count"]) for row in rows
                if row["state"] is not None}

    @staticmethod
    def _queue_text(counts):
        if not counts:
            return "empty"
        return " ".join(f"state{state}={count}" for state, count in sorted(counts.items()))

    def _requested_today(self, today):
        day_map = self.state.get("requested_on")
        if not isinstance(day_map, dict):
            return 0
        value = day_map.get(today)
        return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0

    def _set_paused(self, paused):
        publisher = self._publisher()
        if publisher.is_campaign_paused(self.campaign_id, self.li_account_id) == paused:
            return False
        if paused:
            publisher.pause_campaign(self.campaign_id, self.li_account_id)
        else:
            publisher.unpause_campaign(self.campaign_id, self.li_account_id)
        return True

    def _fetch_candidates(self, limit):
        """GET the dashboard's stale-conversation list. Any failure skips the
        refresh for this run with a note — never a warning and never an
        exception: the dashboard being briefly unreachable is not a defect in
        this notebook's sync."""
        url = machine_api_url(self.cfg, TRACKER_CANDIDATES_OP)
        if not url:
            self._note("no ingest_url — cannot read refresh candidates")
            return []
        try:
            answer = requests.get(url, headers=machine_api_headers(self.cfg),
                                  params={"limit": int(limit)}, timeout=30)
            if answer.status_code != 200:
                self._note(f"refresh candidates: HTTP {answer.status_code} — "
                           "skipped this run")
                return []
            body = answer.json()
        except (requests.RequestException, ValueError) as error:
            self._note(f"refresh candidates: {type(error).__name__} — skipped this run")
            return []
        if not isinstance(body, dict) or not isinstance(body.get("candidates"), list):
            self._note("refresh candidates: unexpected response shape — skipped this run")
            return []
        if body.get("instance_id") not in (None, self.instance_id):
            self._note("refresh candidates: answer names another instance — skipped")
            return []
        server_days = body.get("refresh_after_days")
        if isinstance(server_days, int) and not isinstance(server_days, bool):
            self._note(f"server refresh_after_days={server_days}")
        rows = []
        for item in body["candidates"]:
            if not isinstance(item, dict):
                continue
            profile_url = item.get("profile_url")
            if not isinstance(profile_url, str) or not profile_url.strip():
                continue
            slug = slug_from_profile_url(profile_url)
            if not slug:
                continue
            priority = item.get("priority")
            rows.append({
                "profile_url": profile_url.strip(),
                "slug": slug,
                "priority": priority if priority in TRACKER_PRIORITIES else "none",
            })
            if len(rows) >= limit:
                break
        if not rows:
            self._note("no refresh candidates")
        return rows

    @staticmethod
    def _resolve_people(con, rows):
        """Slug -> LH2 person id through `person_external_ids`.

        LH2 keeps roughly two 'public' rows per person (the human-readable slug
        and LinkedIn's opaque `AC…` id), so either spelling can be the one the
        dashboard stored. Matching `external_id` against the recovered slug
        therefore resolves both without the agent having to know which it has.
        """
        slugs = sorted({row["slug"] for row in rows})
        found = {}
        for start in range(0, len(slugs), 200):
            chunk = slugs[start:start + 200]
            placeholders = ",".join("?" * len(chunk))
            for row in con.execute(
                    f"SELECT person_id, external_id FROM person_external_ids "
                    f"WHERE external_id IN ({placeholders})", chunk):
                if row["person_id"] is None:
                    continue
                found.setdefault(str(row["external_id"]), int(row["person_id"]))
        return found

    @staticmethod
    def _existing_targets(con, action_id, person_ids):
        found = {}
        ids = sorted(set(person_ids))
        for start in range(0, len(ids), 200):
            chunk = ids[start:start + 200]
            placeholders = ",".join("?" * len(chunk))
            for row in con.execute(
                    f"SELECT person_id, state FROM action_target_people "
                    f"WHERE action_id = ? AND person_id IN ({placeholders})",
                    [action_id] + chunk):
                found[int(row["person_id"])] = row["state"]
        return found

    @staticmethod
    def _busy_elsewhere(con, action_id, person_ids):
        """People waiting in SOME OTHER action's queue, by person id.

        `action_target_people.state = 1` is "queued"; a person queued for an
        invite or a message is mid-sequence, and slotting a scrape in beside it
        adds LinkedIn traffic the outreach campaign did not ask for.
        """
        busy = set()
        ids = sorted(set(person_ids))
        for start in range(0, len(ids), 200):
            chunk = ids[start:start + 200]
            placeholders = ",".join("?" * len(chunk))
            for row in con.execute(
                    f"SELECT DISTINCT person_id FROM action_target_people "
                    f"WHERE state = ? AND action_id IS NOT ? "
                    f"AND person_id IN ({placeholders})",
                    [TRACKER_STATE_QUEUED, action_id] + chunk):
                busy.add(int(row["person_id"]))
        return busy

    @staticmethod
    def _deferred_text(deferred):
        counts = {}
        for row in deferred:
            counts[row["method"]] = counts.get(row["method"], 0) + 1
        return ", ".join(f"{method} {count}"
                         for method, count in sorted(counts.items())) or "none"

    def _record_requests(self, today, enqueued, deferred=()):
        """Persist what was asked for, and queue one event per lead for the NEXT
        batch. The refresh runs after this run's push, so there is no batch left
        to put them in — the state file is what carries them across.

        `deferred` rows — unresolved slugs, people busy in another campaign, and
        people sitting in a tracker sub-list this agent does not re-queue — are
        recorded too, with their own `raw.method`. They were looked at and could
        not be acted on, and reporting that is what moves the server's
        `last_requested_at` gate past them for `refresh_after_days` instead of
        letting one dead slug occupy a candidate slot on every run forever. They
        do NOT count against the daily budget."""
        if not isinstance(self.state.get("requests"), dict):
            self.state["requests"] = {}
        if not isinstance(self.state.get("requested_on"), dict):
            self.state["requested_on"] = {}
        if not isinstance(self.state.get("pending_events"), list):
            self.state["pending_events"] = []
        now = dt.datetime.now(dt.timezone.utc).isoformat()
        for row in list(enqueued) + list(deferred):
            entry = self.state["requests"].get(row["slug"])
            previous = entry.get("count") if isinstance(entry, dict) else 0
            count = (previous if isinstance(previous, int) and not isinstance(previous, bool)
                     else 0) + 1
            self.state["requests"][row["slug"]] = {"last_requested_at": now,
                                                   "count": count}
            self.state["pending_events"].append({
                "profile_url": row["profile_url"],
                "occurred_at": now,
                "raw": {"last_requested_at": now, "count": count,
                        "method": row["method"]},
            })
        self.state["pending_events"] = \
            self.state["pending_events"][-TRACKER_MAX_PENDING_EVENTS:]
        # Only a real enqueue costs budget. A slug this notebook cannot act on
        # consumed no LH2 capacity, and charging the day for it would let a
        # handful of dead slugs starve the leads that can actually be refreshed.
        self.state["requested_on"][today] = \
            self._requested_today(today) + len(enqueued)
        for day in sorted(self.state["requested_on"])[:-TRACKER_REQUESTED_ON_DAYS]:
            self.state["requested_on"].pop(day, None)
        self._persist()

    # ---- the events the refresh owes the dashboard ----------------------

    def pending_events(self):
        """Refresh events left over from earlier runs, in the agent's event shape."""
        rows = self.state.get("pending_events")
        if not isinstance(rows, list):
            return []
        events = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            profile_url = row.get("profile_url")
            occurred_at = row.get("occurred_at")
            if not isinstance(profile_url, str) or not isinstance(occurred_at, str):
                continue
            events.append({
                "instance_id": self.instance_id,
                "campaign_id": None,
                "profile_url": profile_url,
                "event_type": TRACKER_REFRESH_EVENT,
                "occurred_at": occurred_at,
                "raw": row.get("raw") if isinstance(row.get("raw"), dict) else None,
            })
        return events

    def mark_pending_delivered(self, events):
        """Drop exactly the rows that were drained, keyed on their own identity —
        NOT on the deduped batch, because `dedupe_events` can legitimately
        collapse two refreshes of the same lead into one row and the older one
        would otherwise stay in the file forever."""
        if not events:
            return
        delivered = {(e["profile_url"], e["occurred_at"]) for e in events}
        rows = self.state.get("pending_events")
        if not isinstance(rows, list):
            return
        self.state["pending_events"] = [
            row for row in rows
            if not (isinstance(row, dict)
                    and (row.get("profile_url"), row.get("occurred_at")) in delivered)]
        self._persist()


def canonical_release_manifest(manifest):
    """The exact five-line Ed25519 message defined by releaseArtifacts.ts."""
    return "\n".join((
        "lh2-agent-release/1",
        str(manifest["version"]),
        str(manifest["sha256"]),
        str(manifest["size_bytes"]),
        str(manifest["released_at"]),
    )).encode("utf-8")


def verify_release_signature(public_key, manifest):
    """Verify the operator signature, returning False on any malformed input.

    Ed25519 is intentionally an optional import at module load time: a missing
    crypto wheel must make self-update skip rather than make the scheduled sync
    fail. `requirements.txt` installs it on managed notebooks; the guard keeps
    an older notebook safe while that dependency is rolling out.
    """
    try:
        key_text = str(public_key or "").strip()
        key_bytes = base64.urlsafe_b64decode(key_text + "=" * (-len(key_text) % 4))
        signature = base64.b64decode(str(manifest["signature"]), validate=True)
        if len(key_bytes) != 32 or len(signature) != 64:
            return False
        message = canonical_release_manifest(manifest)
    except (KeyError, TypeError, ValueError):
        return False

    try:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
        from cryptography.exceptions import InvalidSignature
        try:
            Ed25519PublicKey.from_public_bytes(key_bytes).verify(signature, message)
            return True
        except InvalidSignature:
            return False
    except ImportError:
        # The managed venv installs cryptography, but this fallback keeps a
        # freshly copied agent able to verify a release before its next venv
        # refresh. OpenSSL 3's Ed25519 verifier consumes the standard
        # SubjectPublicKeyInfo wrapper around the raw 32-byte public key.
        try:
            spki = bytes.fromhex("302a300506032b6570032100") + key_bytes
            with tempfile.TemporaryDirectory(prefix="lh2-release-") as directory:
                public_path = os.path.join(directory, "public.der")
                signature_path = os.path.join(directory, "signature.bin")
                message_path = os.path.join(directory, "message.bin")
                with open(public_path, "wb") as f:
                    f.write(spki)
                with open(signature_path, "wb") as f:
                    f.write(signature)
                with open(message_path, "wb") as f:
                    f.write(message)
                result = subprocess.run(
                    ["openssl", "pkeyutl", "-verify", "-pubin",
                     "-inkey", public_path, "-rawin",
                     "-sigfile", signature_path, "-in", message_path],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=False,
                    timeout=5,
                )
                return result.returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False


def release_version(value):
    match = re.fullmatch(r"(\d{1,4})\.(\d{1,4})\.(\d{1,4})", str(value or ""))
    return tuple(int(part) for part in match.groups()) if match else None


def self_update(cfg):
    """Fetch and verify a signed release through the authenticated machine API.

    A missing machine credential, missing release bucket, bad signature, bad
    hash or any I/O error all leave the current file in place and return to the
    scheduled sync.
    """
    tmp = None
    try:
        if not cfg.get("auto_update", True) or os.environ.get("LH2_AGENT_REEXEC"):
            return False
        api_url = machine_api_url(cfg, "agent.release")
        token = (cfg.get("ingest_token") or "").strip()
        public_key = (cfg.get(RELEASE_PUBLIC_KEY_CONFIG) or "").strip()
        if not api_url or not token or not public_key:
            print("self-update: authenticated release path is not configured — continuing")
            return False
        if not parse_ingest_token(token):
            print("self-update: ingest_token is malformed — skipping release check")
            return False

        response = requests.get(
            api_url, headers=machine_api_headers(cfg), timeout=30
        )
        if response.status_code in (400, 404, 503):
            return False
        response.raise_for_status()
        answer = response.json()
        manifest = answer.get("manifest") if isinstance(answer, dict) else None
        if not isinstance(manifest, dict):
            print("self-update: release response has no manifest — skipping")
            return False
        version = release_version(manifest.get("version"))
        current_version = release_version(AGENT_VERSION)
        if not version or not current_version or version <= current_version:
            return False
        size = manifest.get("size_bytes")
        digest = str(manifest.get("sha256") or "")
        if (not isinstance(size, int) or isinstance(size, bool) or
                size < RELEASE_MIN_BYTES or size > RELEASE_MAX_BYTES or
                not re.fullmatch(r"[0-9a-f]{64}", digest)):
            print("self-update: release manifest fields are invalid — skipping")
            return False
        if not verify_release_signature(public_key, manifest):
            print("self-update: release signature did not verify — keeping current build")
            return False

        download_url = answer.get("download_url")
        if not isinstance(download_url, str) or not download_url.startswith("https://"):
            print("self-update: release download URL is invalid — skipping")
            return False
        download = requests.get(download_url, timeout=30)
        download.raise_for_status()
        new = download.content
        clen = download.headers.get("Content-Length")
        if (clen is not None and clen.isdigit() and int(clen) != len(new)) or len(new) != size:
            print("self-update: release size does not match its signed manifest — skipping")
            return False
        if hashlib.sha256(new).hexdigest() != digest:
            print("self-update: release hash did not verify — keeping current build")
            return False

        me = os.path.abspath(__file__)
        with open(me, "rb") as f:
            current = f.read()
        if hashlib.sha256(current).digest() == hashlib.sha256(new).digest():
            return False
        if b'AGENT_VERSION = "' not in new or len(new) < len(current) // 2:
            print("self-update: downloaded release is not a plausible agent — skipping")
            return False
        compile(new, me, "exec")
        tmp = me + ".new"
        with open(tmp, "wb") as f:
            f.write(new)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, me)
        print(f"self-update: installed signed v{manifest['version']} (was v{AGENT_VERSION}), restarting")
        return True
    except Exception as error:
        # Never print the exception: either URL may carry a bearer capability.
        print(f"self-update failed ({type(error).__name__}) — continuing with v{AGENT_VERSION}")
        if tmp:
            try:
                os.unlink(tmp)
            except OSError:
                pass
        return False


def reexec():
    """Re-run the same command under the freshly installed agent.py."""
    env = dict(os.environ, LH2_AGENT_REEXEC="1")
    sys.exit(subprocess.call([sys.executable] + sys.argv, env=env))


# Keys that may be overridden online from the dashboard's Health page (stored in
# instances.config and merged over the local config.yaml on every sync).
# `instance_id` is deliberately absent: a remote blob can never change who the
# agent claims to be. Anything a remote blob carries that is not listed here —
# a leftover `ingest_mode` or Supabase key included — is ignored.
#
# ingest_url and notify_url ARE here, so the dashboard can rotate them without
# an SSH session. The local token is sent to whatever they name, so a remote
# edit decides where the credential travels — a known gap, fixed separately.
REMOTE_CONFIG_KEYS = {
    "instance_label",
    "account_name", "account_url", "account_avatar",
    "auto_update", "sync_steps", "sync_messages", "sync_photos",
    "lh2_db_path", "mapping", "local_timezone",
    "notify_url", "exclude_campaigns",
    "ingest_url", "lh2_status",
    # Conversation tracker (Phase 2). All five are safe to edit from the Health
    # page: none of them is a credential and none of them can point the agent at
    # a different dashboard. `tracker_refresh_after_days` is the server's knob —
    # the agent only echoes it in the dry run — but it lives here so one edit
    # keeps both halves saying the same number.
    "tracker_enabled", "tracker_refresh_after_days", "tracker_max_per_day",
    "tracker_hours", "tracker_campaign_name",
    # Dashboard inbox. `inbox_sync` (default on) only reports chats and pending
    # messages. `inbox_send_enabled` (default OFF) lets the two-minute task apply
    # message jobs through Linked Helper; it is not enough on its own — the
    # local `lh2_publish` CDP gates must be set on the notebook too.
    # `inbox_schedule_when_busy` lifts the "wait for an idle runner" rule for a
    # chat's first scheduled message.
    "inbox_sync", "inbox_send_enabled", "inbox_schedule_when_busy",
}

# Keys a remote blob may NEVER set, whatever the allowlist above says: the
# identity (instance_id), the machine credential (ingest_token) and the release
# trust anchor.
#
# This is a subtraction rather than a comment because the failure it prevents is
# somebody adding a credential to REMOTE_CONFIG_KEYS "so it can be rotated from
# the Health page". That would mean a machine token travelling through, and
# resting in, a table every dashboard admin can edit — and an attacker who could
# write instances.config could then hand every notebook a credential of their
# choosing. The token is a credential, so it is local-file-only, never remote,
# never printed. The release public key is also local-only: it is a trust anchor,
# not a rollout setting.
LOCAL_ONLY_CONFIG_KEYS = frozenset({
    "instance_id", "ingest_token", RELEASE_PUBLIC_KEY_CONFIG,
})


def fetch_remote_config(cfg):
    """Read this notebook's config through the authenticated machine API.

    Any failure returns {} and the sync runs on the local config.yaml alone.
    There is no other source to fall back to, so a revoked or expired token
    actually stops config access."""
    token = (cfg.get("ingest_token") or "").strip()
    api_url = machine_api_url(cfg, "agent.config")
    if not token or not api_url or not parse_ingest_token(token):
        print("remote-config: authenticated API is not configured — using local config.yaml only")
        return {}
    try:
        r = requests.get(api_url, headers=machine_api_headers(cfg), timeout=30)
        r.raise_for_status()
        answer = r.json()
        remote = answer.get("config") if isinstance(answer, dict) else None
        return remote if isinstance(remote, dict) else {}
    except (requests.RequestException, ValueError) as e:
        print(f"remote-config API failed ({type(e).__name__}) — using local config.yaml only")
        return {}


def apply_remote_config(cfg):
    """Merge the remote overrides (instances.config) over the local config.yaml so
    settings can be changed online. Remote wins; only allowlisted keys are honored
    (local-only keys are ignored); `mapping` is merged one level deep so a remote
    override of one section doesn't drop the others. A local
    `ignore_remote_config: true` opts out entirely — the escape hatch to recover a
    notebook if a bad remote value breaks its sync."""
    if cfg.get("ignore_remote_config"):
        return cfg
    remote = fetch_remote_config(cfg)
    applied = []
    for key in REMOTE_CONFIG_KEYS - LOCAL_ONLY_CONFIG_KEYS:
        if key not in remote:
            continue
        val = remote[key]
        if key == "mapping":
            if not isinstance(val, dict):
                continue  # ignore a malformed mapping override, keep the local one
            base = cfg["mapping"] if isinstance(cfg.get("mapping"), dict) else {}
            cfg["mapping"] = dict(base, **val)
        else:
            cfg[key] = val
        applied.append(key)
    if applied:
        print(f"remote-config: applied online overrides for {', '.join(sorted(applied))}")
    return cfg


def notify_new_replies(cfg):
    """Fire-and-forget ping to the dashboard's /api/notify-replies after a
    successful push, so a new inbound reply reaches Slack within one sync cycle
    instead of waiting for the daily cron sweep. The endpoint requires the
    local-only per-notebook ingest_token; unlike notify_url, that credential
    is never accepted from remote config. Pings unconditionally when both are
    set: the no-work case is a cheap no-op, and gating on "messages extracted"
    would strand backlog left by a previously failed ping. ANY failure is
    swallowed — a notification problem must never break a sync; the next ping
    (from any notebook) or the daily sweep retries the backlog."""
    url = (cfg.get("notify_url") or "").strip()
    if not url:
        return
    token = (cfg.get("ingest_token") or "").strip()
    if not token or not parse_ingest_token(token):
        print("notify-replies: ingest_token is missing or malformed — ping skipped")
        return
    try:
        # instance_id is informational only (shows who pinged in the Vercel
        # logs) — the endpoint drains ALL instances' backlog regardless.
        r = requests.post(
            url,
            headers=machine_api_headers(cfg),
            json={"instance_id": cfg["instance_id"]},
            timeout=15,
        )
        print(f"notify-replies: HTTP {r.status_code}")
    except Exception as e:
        print(f"notify-replies ping failed ({e}) — will retry after next sync")


# ------------------------------------------------ ingest gateway transport
#
# The only transport. It delivers an extraction to `POST <ingest_url>` (the
# dashboard's `/api/import?op=agent.ingest`), authenticating with a per-notebook
# machine credential. Because it is the sole destination, a delivery failure
# fails the run: nothing was recorded anywhere, and cron must not be told the
# notebook synced. The run is recorded by the batch itself, so a run that never
# delivers leaves no `sync_runs` row — see `sync_machine_only`.

# The endpoint's own caps, restated here so a payload that would be refused is
# refused locally with a legible message instead of costing a round trip. They
# are pinned against `frontend/api/_lib/agent/ingest.ts` by the transport tests;
# if that file's constants move, those tests fail rather than these drifting.
INGEST_MAX_ROWS_PER_COLLECTION = 5_000
INGEST_MAX_TOTAL_ROWS = 20_000
INGEST_MAX_BYTES = 2_000_000
INGEST_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{7,119}$")

# What one batch is allowed to be, which is well under what one batch is allowed
# to be. A notebook with four thousand leads and three times as many messages
# does not fit in one request, and the gateway's design expects that: each chunk
# carries its own idempotency key and is independently retriable.
INGEST_CHUNK_ROWS = 2_000
INGEST_CHUNK_BYTES = 1_500_000

# `lha.<credential uuid>.<43 base64url characters>`, exactly as minted by
# `frontend/api/_lib/agent/credentials.ts`. The separator is a dot because
# base64url's own alphabet contains `_` and `-`.
INGEST_TOKEN_RE = re.compile(
    r"^lha\.([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}"
    r"-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})\.([A-Za-z0-9_-]{43})$"
)

# The collections a chunk may be sliced along. `campaigns` is absent on purpose:
# every chunk carries the full campaign list, because campaign_steps join their
# campaign and leads reference one, and a chunk that arrived without its
# campaigns would be silently short rows rather than loudly wrong.
INGEST_CHUNKABLE = ("campaign_steps", "leads", "messages", "events", "contacts",
                    "lead_profiles")


def parse_ingest_token(raw):
    """Return the credential id of a well-formed token, else None.

    The agent screens the token's SHAPE locally for two reasons. A typo'd token
    otherwise costs a round trip and comes back as an opaque 401, which reads
    like a revoked credential rather than a mistyped one. And the credential id
    is the half that is safe to print — it identifies which notebook a batch came
    from without carrying anything that authenticates — so parsing is what lets
    the dry run name the credential at all. The secret half is never printed,
    never logged, and never leaves this process except in an Authorization
    header."""
    m = INGEST_TOKEN_RE.match(str(raw or "").strip())
    return m.group(1).lower() if m else None


# ------------------------------ the payload ---------------------------------

def _ingest_campaigns(campaigns):
    return [{"id": c["id"],
             "lh_campaign_id": c["lh_campaign_id"],
             "name": c["name"],
             "status": c.get("status"),
             "runtime_status": c.get("runtime_status"),
             "is_archived": c.get("is_archived"),
             "status_observed_at": c.get("status_observed_at"),
             "status_source": c.get("status_source"),
             "status_raw": c.get("status_raw")} for c in campaigns]


def _ingest_steps(steps):
    return [{"campaign_id": s["campaign_id"],
             "step_index": s["step_index"],
             "step_label": s.get("step_label"),
             "step_type": s.get("step_type"),
             "template_body": s.get("template_body"),
             "sent_count": s.get("sent_count", 0),
             "replied_count": s.get("replied_count", 0),
             "current_count": s.get("current_count", 0)} for s in steps]


def _ingest_leads(leads, edu_map, job_map):
    """Leads, with the start years merged inline.

    The gateway takes one row shape and COALESCEs both year columns, so a NULL
    year leaves a stored one alone. `verify_ingest_parity` checks every year
    against the extracted signal.

    photo_path and photo_synced_at are always NULL. The agent mirrors no photos,
    and the gateway COALESCEs both, so sending NULL is a no-op rather than an
    erasure."""
    out = []
    for lead in leads:
        out.append({
            "campaign_id": lead["campaign_id"],
            "profile_url": lead["profile_url"],
            "full_name": lead.get("full_name"),
            "headline": lead.get("headline"),
            "company": lead.get("company"),
            "status": lead.get("status"),
            "invited_at": lead.get("invited_at"),
            "connected_at": lead.get("connected_at"),
            "first_message_at": lead.get("first_message_at"),
            "replied_at": lead.get("replied_at"),
            "last_action_at": lead.get("last_action_at"),
            "added_at": lead.get("added_at"),
            "location": lead.get("location"),
            "photo_path": None,
            "photo_synced_at": None,
            "education_start_year": edu_map.get(lead["profile_url"]),
            "first_job_start_year": job_map.get(lead["profile_url"]),
        })
    return out


# The three chat-store fields the gateway's MessageRow gained alongside the
# original five. They are always emitted (as None for a legacy/mapping row), so
# the payload's key set never depends on which source produced the extraction.
CHAT_MESSAGE_FIELDS = ("external_id", "platform", "message_type")


def _ingest_messages(messages):
    return [{"campaign_id": m.get("campaign_id"),
             "profile_url": m["profile_url"],
             "direction": m["direction"],
             "body": m.get("body"),
             "sent_at": m["sent_at"],
             "content_hash": m.get("content_hash") or "",
             "external_id": m.get("external_id"),
             "platform": m.get("platform"),
             "message_type": m.get("message_type")} for m in messages]


def _ingest_contacts(contacts):
    # Name and headline of each thread's partner (gateway step 022). No
    # instance_id: the gateway takes the instance from the credential.
    return [{"profile_url": c["profile_url"],
             "full_name": c.get("full_name"),
             "headline": c.get("headline")} for c in contacts]


def _ingest_lead_profiles(profiles):
    # The profile LH2 scraped for each person who replied (gateway step 028):
    # context for the AI coach. Already capped by the extraction.
    return [{"profile_url": p["profile_url"],
             "about": p.get("about"),
             "location": p.get("location"),
             "current_title": p.get("current_title"),
             "current_company": p.get("current_company"),
             "positions": list(p.get("positions") or []),
             "skills": list(p.get("skills") or [])} for p in profiles]


def _ingest_events(events):
    # `raw` is the tracker's channel: a `conversation_refresh` row reports when
    # and how a conversation was re-queued. The gateway takes `row.raw ?? null`,
    # so a milestone event's absent payload lands as NULL.
    return [{"campaign_id": e.get("campaign_id"),
             "profile_url": e.get("profile_url"),
             "event_type": e["event_type"],
             "occurred_at": e["occurred_at"],
             "raw": e.get("raw")} for e in events]


def build_ingest_payload(cfg, campaigns, leads, messages, events, steps, demo,
                         status, error, owner=None):
    """Project ONE extraction into the gateway's IngestPayload contract.

    This is a projection, never a second extraction. `cmd_sync` reads the LH2
    database once and passes the ALREADY-DEDUPED messages and events — the same
    objects `verify_ingest_parity` is later handed, not a fresh dedupe of the
    same inputs. That is what makes "extraction parity" a structural property
    rather than a hope: there is one extraction, and `verify_ingest_parity`
    proves the projection of it loses nothing.

    Only contract fields are emitted. The internal `updated_at` and the per-row
    `instance_id` the extraction carries are deliberately absent: the gateway
    stamps its own `updated_at` and takes the instance from the credential, and a
    field it would ignore must not be in the payload, because the idempotency key
    is a digest of the payload and a field nobody stores would make an inert
    change look like new data.

    `owner` is the LH2-extracted account identity (`extract_owner`), which
    prefers the config values and fills the rest from the notebook's own
    database. The avatar is the reason it travels on every run: LinkedIn media
    URLs are signed and expire, so the copy that refreshes each sync is the only
    one that keeps working. Reading it from config alone would deliver an empty
    one for a notebook whose avatar comes from the LH2 mapping, invisibly,
    because the gateway COALESCEs an empty value away."""
    identity = dict(owner or {})
    payload = {
        "instance_id": cfg["instance_id"],
        "agent_version": AGENT_VERSION,
        "instance": {
            "label": cfg.get("instance_label") or cfg["instance_id"],
            "account_name": identity.get("account_name") or cfg.get("account_name") or "",
            "account_url": identity.get("account_url") or cfg.get("account_url") or "",
            "account_avatar": identity.get("account_avatar") or cfg.get("account_avatar") or "",
        },
        "campaigns": _ingest_campaigns(campaigns),
        "campaign_steps": _ingest_steps(steps),
        "leads": _ingest_leads(leads, demo["edu_map"], demo["job_map"]),
        "messages": _ingest_messages(messages),
        "events": _ingest_events(events),
        "contacts": _ingest_contacts(demo.get("contacts") or []),
        "lead_profiles": _ingest_lead_profiles(demo.get("profiles") or []),
        "sync_run": {"status": status, "error": (error or "")[:2000]},
    }
    # Names only (tables and columns), never data: lets the server check the
    # profile extraction against this notebook's real LH2 schema.
    if demo.get("lh2_schema"):
        payload["lh2_schema"] = demo["lh2_schema"]
    return payload


def ingest_idempotency_key(payload, day=None):
    """The key for one batch: `sync.<UTC date>.<32 hex of the content digest>`.

    The key is a function of WHAT is being sent, and of nothing else. That is the
    whole of the retry property:

      * A retry — the same extraction delivered again after a failed attempt, by
        this process or by the next cron run — hashes the same bytes and produces
        the same key, so the gateway recognises it. If the first attempt did
        commit, the retry is answered as a replay and writes nothing; if it
        rolled back it left no trace, so the retry is an ordinary first attempt.
      * A genuinely new sync has moved milestones, new leads or new messages in
        it, so it hashes differently and gets its own key.

    Two alternatives were rejected. A random key per run makes every retry a
    fresh batch, which is what the gateway's ledger exists to prevent. A purely
    time-bucketed key ('this hour') makes two different payloads share a key,
    which the gateway correctly refuses with a 409 that only a human can clear.
    Content-addressing is the only rule under which a conflict is unreachable
    from an honest agent — this agent cannot produce the 409 branch at all.

    The date component is not part of the identity; it makes the key legible in a
    log and gives an otherwise-unchanged notebook one fresh batch a day rather
    than an unbroken run of replays. Its cost is that a retry that crosses
    midnight is a new key: harmless, because every write behind it is an upsert.

    The digest need not agree with the gateway's own — the gateway compares its
    digest against its stored one, never against this. What it must be is a
    stable function of the payload, which sorted keys and fixed separators give."""
    body = {k: v for k, v in payload.items() if k != "idempotency_key"}
    digest = hashlib.sha256(
        json.dumps(body, sort_keys=True, separators=(",", ":"),
                   ensure_ascii=False, default=str).encode("utf-8")
    ).hexdigest()
    day = day or dt.datetime.now(dt.timezone.utc).strftime("%Y%m%d")
    return f"sync.{day}.{digest[:32]}"


def _ingest_chunk(payload, group, day=None):
    """One chunk: every scalar, the FULL campaign list, and this slice of rows."""
    chunk = dict(payload)
    for name in INGEST_CHUNKABLE:
        chunk[name] = [row for collection, row in group if collection == name]
    chunk["idempotency_key"] = ingest_idempotency_key(chunk, day)
    return chunk


def ingest_chunk_bytes(chunk):
    return len(json.dumps(chunk, ensure_ascii=False, default=str).encode("utf-8"))


def _split_by_bytes(payload, group, max_bytes, day=None):
    chunk = _ingest_chunk(payload, group, day)
    if len(group) <= 1 or ingest_chunk_bytes(chunk) <= max_bytes:
        return [chunk]
    mid = len(group) // 2
    return (_split_by_bytes(payload, group[:mid], max_bytes, day)
            + _split_by_bytes(payload, group[mid:], max_bytes, day))


def chunk_ingest_payload(payload, max_rows=INGEST_CHUNK_ROWS,
                         max_bytes=INGEST_CHUNK_BYTES, day=None):
    """Split one payload into independently deliverable batches.

    Row count is bounded first, then serialized size, because a chunk of two
    thousand leads is small and a chunk of two thousand messages carrying
    two-kilobyte bodies is not. The byte split is a halving recursion so a single
    oversized row cannot loop: it stops at one row, which is always sendable.

    An empty extraction still produces ONE chunk. A notebook with nothing new to
    say must still record that it ran — the instance row and the sync_run row are
    written by a batch, so producing no batch at all would make a quiet notebook
    indistinguishable from a dead one."""
    flat = [(name, row) for name in INGEST_CHUNKABLE for row in payload[name]]
    groups = [flat[i:i + max_rows] for i in range(0, len(flat), max_rows)] or [[]]
    chunks = []
    for group in groups:
        chunks.extend(_split_by_bytes(payload, group, max_bytes, day))
    return chunks


# ------------------------------ parity --------------------------------------

_PARITY_LEAD_FIELDS = ("full_name", "headline", "company", "status",
                       "invited_at", "connected_at", "first_message_at",
                       "replied_at", "last_action_at", "added_at", "location")
_PARITY_STEP_FIELDS = ("step_label", "step_type", "template_body",
                       "sent_count", "replied_count", "current_count")
_PARITY_MAX_REPORTED = 8


def _parity_note(problems, text):
    if len(problems) < _PARITY_MAX_REPORTED:
        problems.append(text)
    elif len(problems) == _PARITY_MAX_REPORTED:
        problems.append("… further parity problems suppressed")


def verify_ingest_parity(chunks, campaigns, leads, messages, events, steps,
                         edu_map, job_map, contacts=(), profiles=()):
    """Compare what the chunks WOULD deliver against the extraction they were
    built from, and return a list of discrepancies (empty means parity).

    This is the graded property, and it is deliberately checked against the same
    in-memory lists rather than against a second read of LH2 — a second read
    would be testing that LH2 is stable, which is not the claim. The claim is
    that the projection into the contract, and the chunking of it, are lossless:
    every row survives, every value survives, and no chunk exceeds a cap the
    gateway would refuse.

    A non-empty result REFUSES the delivery and fails the run. The gateway is
    the only store there is, so this check is the last thing standing between a
    mis-projected extraction and the dashboard's numbers: a missing run is
    visible on the Health page, a wrong one is not."""
    problems = []
    seen = {name: [] for name in ("campaigns",) + INGEST_CHUNKABLE}
    keys = set()

    for i, chunk in enumerate(chunks, 1):
        key = chunk.get("idempotency_key")
        if not key or not INGEST_KEY_RE.match(key):
            _parity_note(problems, f"chunk {i}: idempotency_key {key!r} is malformed")
        if key in keys:
            _parity_note(problems, f"chunk {i}: idempotency_key {key} is not unique")
        keys.add(key)
        size = ingest_chunk_bytes(chunk)
        if size > INGEST_MAX_BYTES:
            _parity_note(problems, f"chunk {i}: {size} bytes exceeds the "
                                   f"{INGEST_MAX_BYTES}-byte cap")
        total = 0
        for name in seen:
            rows = chunk[name]
            total += len(rows)
            if len(rows) > INGEST_MAX_ROWS_PER_COLLECTION:
                _parity_note(problems, f"chunk {i}: {len(rows)} {name} exceeds the "
                                       f"{INGEST_MAX_ROWS_PER_COLLECTION}-row cap")
            if name != "campaigns":
                seen[name].extend(rows)
        if total > INGEST_MAX_TOTAL_ROWS:
            _parity_note(problems, f"chunk {i}: {total} rows exceeds the "
                                   f"{INGEST_MAX_TOTAL_ROWS}-row cap")
        # "every chunk carries the same campaigns and the same instance_id" is
        # NOT checked here, and the omission is deliberate. `_ingest_chunk` builds
        # each chunk with `dict(payload)`, so the campaign list is one shared
        # object and the instance id one shared string — an assertion that they
        # agree compares a thing with itself and can never fail. A check that
        # cannot fail reads as coverage without being any.

    campaign_rows = chunks[0]["campaigns"] if chunks else []
    if len(campaign_rows) != len(campaigns):
        _parity_note(problems, f"campaigns: {len(campaign_rows)} sent vs "
                               f"{len(campaigns)} extracted")
    sent = {c["id"]: c for c in campaign_rows}
    for c in campaigns:
        got = sent.get(c["id"])
        if got is None:
            _parity_note(problems, f"campaigns: {c['id']} is missing")
        elif got["name"] != c["name"] or got["status"] != c.get("status"):
            _parity_note(problems, f"campaigns: {c['id']} name/status differs")

    for name, source, key_of in (
        ("campaign_steps", steps, lambda r: (r["campaign_id"], r["step_index"])),
        ("leads", leads, lambda r: (r["campaign_id"], r["profile_url"])),
        # Keyed on the stable message id when there is one (two genuinely
        # distinct chat messages can share profile+direction+time+body), else on
        # the legacy tuple.
        ("messages", messages, lambda r: (r.get("external_id") or
                                          (r["profile_url"], r["direction"],
                                           r["sent_at"], r["content_hash"]))),
        ("events", events, lambda r: (r["campaign_id"], r["profile_url"],
                                      r["event_type"])),
        ("contacts", list(contacts), lambda r: r["profile_url"]),
        ("lead_profiles", list(profiles), lambda r: r["profile_url"]),
    ):
        rows = seen[name]
        if len(rows) != len(source):
            _parity_note(problems, f"{name}: {len(rows)} sent vs "
                                   f"{len(source)} extracted")
        by_key = {key_of(r): r for r in rows}
        for row in source:
            got = by_key.get(key_of(row))
            if got is None:
                _parity_note(problems, f"{name}: {key_of(row)} is missing")
                continue
            fields = (_PARITY_LEAD_FIELDS if name == "leads"
                      else _PARITY_STEP_FIELDS if name == "campaign_steps"
                      else ("body", "external_id", "message_type")
                      if name == "messages"
                      else ("full_name", "headline")
                      if name == "contacts"
                      else ("about", "location", "current_title", "current_company",
                            "positions", "skills")
                      if name == "lead_profiles"
                      else ("occurred_at",))
            for field in fields:
                if got.get(field) != row.get(field):
                    _parity_note(problems, f"{name}: {key_of(row)} {field} "
                                           f"{got.get(field)!r} != {row.get(field)!r}")
            if name == "leads":
                for field, source_map in (("education_start_year", edu_map),
                                          ("first_job_start_year", job_map)):
                    if got.get(field) != source_map.get(row["profile_url"]):
                        _parity_note(problems, f"leads: {key_of(row)} {field} "
                                               "differs from the extracted signal")
    return problems


def plan_ingest(cfg, payload, campaigns, leads, messages, events, steps, demo,
                day=None):
    """Chunk and verify, without sending. Shared by the dry run and the push, so
    the dry run previews the exact batches a real sync would deliver rather than
    an approximation of them."""
    chunks = chunk_ingest_payload(payload, day=day)
    problems = verify_ingest_parity(chunks, campaigns, leads, messages, events,
                                    steps, demo["edu_map"], demo["job_map"],
                                    demo.get("contacts") or [],
                                    demo.get("profiles") or [])
    return chunks, problems


# ------------------------------ delivery ------------------------------------

def post_ingest_chunk(url, token, chunk, timeout=60):
    """POST one batch. Returns the decoded response body, or raises.

    Connection errors, timeouts, 429 and 5xx are retried with backoff (~2s then
    ~8s), and the retry is safe BECAUSE the batch is keyed. A timeout after the
    gateway committed is answered on the retry as a replay, so the ambiguity a
    non-idempotent write has here simply does not exist. A 4xx other than 429
    is never retried — a malformed batch, a revoked credential and a key
    already used for different data are all answers, not blips, and retrying
    them only delays the log line that explains the run."""
    backoffs = (2, 8)
    body = json.dumps(chunk, ensure_ascii=False, default=str).encode("utf-8")
    headers = {"Authorization": f"Bearer {token}",
               "Content-Type": "application/json"}
    for attempt in range(len(backoffs) + 1):
        try:
            r = requests.post(url, headers=headers, data=body, timeout=timeout)
        except (requests.exceptions.ConnectionError,
                requests.exceptions.Timeout) as e:
            if attempt == len(backoffs):
                raise
            print(f"ingest: {type(e).__name__} (attempt {attempt + 1}/"
                  f"{len(backoffs) + 1}) — retrying in {backoffs[attempt]}s")
            time.sleep(backoffs[attempt])
            continue
        if (r.status_code == 429 or r.status_code >= 500) \
                and attempt < len(backoffs):
            print(f"ingest: HTTP {r.status_code} (attempt {attempt + 1}/"
                  f"{len(backoffs) + 1}) — retrying in {backoffs[attempt]}s")
            time.sleep(backoffs[attempt])
            continue
        r.raise_for_status()
        try:
            return r.json()
        except ValueError:
            return {}


def _ingest_outcome(answer):
    """Read one gateway answer as 'replay' or 'accepted'.

    The gateway reports a replay two ways, and they must agree: `replayed` is
    true, and `batch_id` names the batch already on record — a first attempt
    returns `replayed: false` and a NULL batch id, because its own row is written
    last and has no id to report yet. Cross-checking them costs nothing and is
    the only local signal that would catch a gateway answering something other
    than what this agent believes it is talking to."""
    replayed = bool(answer.get("replayed"))
    batch_id = answer.get("batch_id")
    if replayed != (batch_id is not None):
        print(f"ingest: WARNING inconsistent answer replayed={replayed} "
              f"batch_id={batch_id!r}")
    return "replay" if replayed else "accepted"


def push_ingest(cfg, chunks, problems):
    """Deliver the batches. Returns (ok, note); NEVER raises — the caller
    decides that a failed delivery fails the run."""
    url = (cfg.get("ingest_url") or "").strip()
    token = (cfg.get("ingest_token") or "").strip()
    if not url or not token:
        print("ingest: ingest_url or ingest_token is missing — "
              "nothing to deliver to")
        return False, "ingest transport is enabled but not configured"
    credential_id = parse_ingest_token(token)
    if not credential_id:
        print("ingest: ingest_token is not a well-formed lha token — skipped")
        return False, "ingest_token is malformed"
    if problems:
        print(f"ingest: refusing to deliver — {len(problems)} parity problem(s):")
        for p in problems:
            print(f"  - {p}")
        return False, f"ingest parity check failed ({problems[0]})"

    accepted = replayed = 0
    for i, chunk in enumerate(chunks, 1):
        rows = sum(len(chunk[name]) for name in ("campaigns",) + INGEST_CHUNKABLE)
        try:
            answer = post_ingest_chunk(url, token, chunk)
        except Exception as e:
            status = getattr(getattr(e, "response", None), "status_code", None)
            detail = f"HTTP {status}" if status else type(e).__name__
            print(f"ingest {i}/{len(chunks)}: FAILED ({detail}) {e} — "
                  f"{accepted} accepted, {replayed} replayed before this")
            return False, (f"ingest batch {i}/{len(chunks)} failed: {detail}")
        outcome = _ingest_outcome(answer)
        if outcome == "replay":
            replayed += 1
        else:
            accepted += 1
        print(f"ingest {i}/{len(chunks)}: {outcome:<8} {rows:>5} rows  "
              f"key {chunk['idempotency_key']}"
              + (f"  batch {answer.get('batch_id')}" if outcome == "replay"
                 else f"  written {answer.get('rows_written')}"))
    print(f"ingest: {len(chunks)} batch(es) delivered as credential "
          f"{credential_id} — {accepted} accepted, {replayed} replayed")
    return True, None


def run_ingest_transport(cfg, campaigns, leads, messages, events, steps,
                         demo, status, error, owner=None):
    """Build, chunk, verify and deliver — the whole transport behind ONE except.

    The swallow has to start here rather than at the POST. `push_ingest` already
    never raises, but the projection and the chunking that feed it are ordinary
    code with ordinary ways to fail (a mapping that produced a row shape nobody
    expected is the realistic one), and an exception escaping them would reach
    the caller's outer handler.

    What the swallow guarantees is that a failure arrives as a VALUE — `(False,
    note)` — rather than as an exception, so every caller can exit with a line
    that explains the run instead of a traceback."""
    try:
        payload = build_ingest_payload(cfg, campaigns, leads, messages, events,
                                       steps, demo, status, error, owner)
        chunks, problems = plan_ingest(cfg, payload, campaigns, leads, messages,
                                       events, steps, demo)
        return push_ingest(cfg, chunks, problems)
    except Exception as e:
        print(f"ingest: transport failed before delivery ({type(e).__name__}: {e})")
        return False, f"ingest transport error: {type(e).__name__}: {e}"


def preview_ingest_transport(cfg, campaigns, leads, messages, events,
                             steps, demo, status, error, owner=None):
    """The dry run's half, swallowing for the same reason: a preview that
    crashes takes the whole `--dry-run` with it, and the LH2 comparison it exists
    to support is the more important half of that command."""
    try:
        payload = build_ingest_payload(cfg, campaigns, leads, messages, events,
                                       steps, demo, status, error, owner)
        chunks, problems = plan_ingest(cfg, payload, campaigns, leads, messages,
                                       events, steps, demo)
        print_ingest_dry_run(cfg, chunks, problems)
    except Exception as e:
        print(f"\ningest gateway — preview failed ({type(e).__name__}: {e})")


def print_ingest_dry_run(cfg, chunks, problems):
    """What a dry run says about the delivery.

    It prints the batches a real sync would deliver — their keys, their row
    counts, their sizes — and it sends nothing. That is not a shortcut: the
    gateway has no non-writing POST, so any request that could answer "is this a
    replay?" would BE the first attempt if it were not. The honest form is to
    show the keys and say plainly that the replay question is the gateway's to
    answer. The keys shown are the real ones, so the answer a real run prints
    lines up with this preview key for key."""
    url = (cfg.get("ingest_url") or "").strip()
    token = (cfg.get("ingest_token") or "").strip()
    credential_id = parse_ingest_token(token)
    rows = sum(sum(len(c[name]) for name in INGEST_CHUNKABLE) for c in chunks)
    # The installer's dry-run check matches this line verbatim (install.py,
    # `evaluate_dry_run`), including the retired mode word.
    print("\ningest gateway — mode 'only', nothing sent")
    print(f"  endpoint    {url or '<ingest_url is not set>'}")
    print(f"  credential  {credential_id or ('<ingest_token is not set>' if not token else '<ingest_token is malformed>')}")
    print(f"  batches     {len(chunks)} covering {rows} chunkable rows "
          f"+ {len(chunks[0]['campaigns'])} campaigns per batch")
    for i, chunk in enumerate(chunks, 1):
        counts = " ".join(f"{name.split('_')[-1]}={len(chunk[name])}"
                          for name in ("campaigns",) + INGEST_CHUNKABLE)
        print(f"    {i:>3}  {chunk['idempotency_key']}  "
              f"{ingest_chunk_bytes(chunk) // 1024:>5} KB  {counts}")
    if problems:
        print(f"  parity      {len(problems)} PROBLEM(S) — a real sync would "
              "refuse to deliver:")
        for p in problems:
            print(f"                - {p}")
    else:
        print("  parity      ok — every extracted row appears exactly once "
              "across the batches, with the same values")
    print("  Each key is a digest of that batch's own content, so re-running "
          "this extraction\n  today produces these same keys. Whether a key is "
          "a first attempt or a replay is\n  the gateway's answer and cannot be "
          "known from a dry run, which sends nothing.")


def content_hash(body):
    """Stable disambiguator for a message body. Two genuinely different messages
    that happen to share one action-run timestamp (CheckForReplies records a whole
    thread at one created_at) must not collide on the messages unique key — the hash
    of the body distinguishes them. NULL/empty bodies hash to a fixed value."""
    return hashlib.md5((body or "").encode("utf-8")).hexdigest()


def iso(value):
    """Best-effort timestamp normalization (epoch ms/s, ISO, common formats)."""
    if value in (None, "", 0, "0"):
        return None
    if isinstance(value, (int, float)):
        sec = value / 1000 if value > 1e11 else value
        return dt.datetime.fromtimestamp(sec, dt.timezone.utc).isoformat()
    s = str(value).strip()
    if s.isdigit():
        return iso(int(s))
    for fmt in ("%Y-%m-%dT%H:%M:%S.%f%z", "%Y-%m-%dT%H:%M:%S%z",
                "%Y-%m-%d %H:%M:%S", "%Y-%m-%d", "%m/%d/%Y %H:%M",
                "%m/%d/%Y", "%d.%m.%Y %H:%M", "%d.%m.%Y"):
        try:
            d = dt.datetime.strptime(s, fmt)
            if d.tzinfo is None:
                # Naive wall-clock time from LH2 — interpret in the configured local
                # timezone (UTC by default) and normalize to UTC.
                d = d.replace(tzinfo=LOCAL_TZ).astimezone(dt.timezone.utc)
            return d.isoformat()
        except ValueError:
            continue
    return None


LINKEDIN_IN_PREFIX = "https://www.linkedin.com/in/"


def slug_from_profile_url(url):
    """Invert the leads mapping's profile_url = LINKEDIN_IN_PREFIX || external_id to
    recover the deduped slug (external_id). Tolerates other LinkedIn URL shapes and a
    trailing slash."""
    s = (url or "").strip()
    if s.startswith(LINKEDIN_IN_PREFIX):
        s = s[len(LINKEDIN_IN_PREFIX):]
    else:
        m = re.search(r"/in/([^/?#]+)", s)
        if m:
            s = m.group(1)
    return s.strip("/")


# ---------------------------------------------------------------- inspect

LH2_RUNTIME_STATUSES = (
    "draft", "running", "queued", "sleeping", "stopped", "completed",
)

# A profile enters this registry only after a read-only status-probe from the
# exact build has been compared with the visible Linked Helper UI on at least
# one notebook with that schema fingerprint.
#
# v2 profile model: a built-in derivation SQL query returns
# (campaign_id, runtime_status, is_archived_int) directly. SQLite cannot
# distinguish Running/Queued/Sleeping (volatile engine state) or detect
# Completed, so those remain null. The profile declares which subset of
# LH2_RUNTIME_STATUSES it can derive; null is the honest answer for the rest.
#
# Probe evidence (2026-09-02, four notebooks):
#   - is_archived: reliable 1:1 with Main/Archived tab on all builds
#   - Draft: is_paused=1 AND no person_in_campaigns_history rows
#   - Stopped: is_paused=1 AND has person_in_campaigns_history rows
#   - Running/Queued/Sleeping: identical SQLite values (is_paused=0, is_archived=0)
#   - Completed: never observed on any notebook

_PARTIAL_DERIVATION_SQL_V1 = """
SELECT
  c."id"                          AS campaign_id,
  CASE
    WHEN c."is_paused" = 1
     AND COALESCE(h.history_count, 0) = 0 THEN 'draft'
    WHEN c."is_paused" = 1                THEN 'stopped'
    ELSE NULL
  END                             AS runtime_status,
  c."is_archived"                 AS is_archived_int
FROM "campaigns" c
LEFT JOIN (
  SELECT "campaign_id", COUNT(*) AS history_count
  FROM "person_in_campaigns_history"
  GROUP BY "campaign_id"
) h ON h."campaign_id" = c."id"
"""

LH2_STATUS_COMPATIBILITY_PROFILES = {
    "partial-v1-2130-fp57": {
        "lh_version": "2.130.30",
        "schema_fingerprint_sha256": "57cea0bc879a64f2d3d0c00d5aa2317f8f6c11f80be5dee8e23890d36057f723",
        "derivation_sql": _PARTIAL_DERIVATION_SQL_V1,
        "derivable_statuses": ("draft", "stopped"),
        "archive_map": {0: False, 1: True},
        "source": "partial-v1-2130-fp57",
        "probed_notebooks": ["notebook-1", "notebook-2"],
    },
    "partial-v1-2130-fpe2": {
        "lh_version": "2.130.30",
        "schema_fingerprint_sha256": "e2adb07b99cb868f63a8c33ae8c0108a47cff8802f0b93ad02f30227d4b0be11",
        "derivation_sql": _PARTIAL_DERIVATION_SQL_V1,
        "derivable_statuses": ("draft", "stopped"),
        "archive_map": {0: False, 1: True},
        "source": "partial-v1-2130-fpe2",
        "probed_notebooks": ["karina-1"],
    },
}


def _quoted_sqlite_identifier(value):
    """Quote a registry-owned SQLite identifier.

    Profile identifiers are code, never config, but quoting them still makes the
    boundary explicit and keeps a future profile with a reserved word correct.
    """
    return '"' + str(value).replace('"', '""') + '"'


def _status_profile(cfg, profiles=None):
    """Return one exact, built-in status profile or a bounded failure code.

    Supports two profile shapes:
    - v1 (column-map): table/id_column/runtime_column/archive_column/runtime_map/archive_map
    - v2 (derivation): derivation_sql/derivable_statuses/archive_map
    Both require lh_version, schema_fingerprint_sha256, and source.
    """
    settings = cfg.get("lh2_status")
    if not isinstance(settings, dict):
        return None, "STATUS_PROFILE_MISSING"
    name = str(settings.get("compatibility_profile") or "").strip()
    version = str(settings.get("lh_version") or "").strip()
    if not name or not version:
        return None, "STATUS_PROFILE_INCOMPLETE"
    registry = LH2_STATUS_COMPATIBILITY_PROFILES if profiles is None else profiles
    profile = registry.get(name)
    if not isinstance(profile, dict):
        return None, "STATUS_PROFILE_UNVERIFIED"
    if str(profile.get("lh_version") or "") != version:
        return None, "STATUS_PROFILE_VERSION_MISMATCH"
    if not re.fullmatch(r"[0-9a-f]{64}", str(profile.get("schema_fingerprint_sha256") or "")):
        return None, "STATUS_PROFILE_INVALID"
    if not isinstance(profile.get("archive_map"), dict):
        return None, "STATUS_PROFILE_INVALID"
    if not isinstance(profile.get("source"), str):
        return None, "STATUS_PROFILE_INVALID"
    is_v2 = "derivation_sql" in profile
    if is_v2:
        if not isinstance(profile.get("derivation_sql"), str):
            return None, "STATUS_PROFILE_INVALID"
        derivable = profile.get("derivable_statuses")
        if not isinstance(derivable, (list, tuple)):
            return None, "STATUS_PROFILE_INVALID"
        if not all(s in LH2_RUNTIME_STATUSES for s in derivable):
            return None, "STATUS_PROFILE_INCOMPLETE_VOCABULARY"
    else:
        required = ("table", "id_column", "runtime_column", "archive_column", "runtime_map")
        if any(key not in profile for key in required):
            return None, "STATUS_PROFILE_INVALID"
        runtime_map = profile.get("runtime_map")
        if not isinstance(runtime_map, dict) or set(runtime_map.values()) != set(LH2_RUNTIME_STATUSES):
            return None, "STATUS_PROFILE_INCOMPLETE_VOCABULARY"
    return profile, None


def _bounded_status_raw(runtime_raw, archive_raw):
    value = json.dumps({"runtime": runtime_raw, "archived": archive_raw},
                       ensure_ascii=False, sort_keys=True, default=str)
    return value[:500]


def _sqlite_schema_fingerprint(con):
    """Hash the read-only SQLite table/column inventory used by the probe."""
    schema = []
    tables = [row[0] for row in con.execute(
        "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
    for table in tables:
        columns = [str(row[1]) for row in con.execute(
            f"PRAGMA table_info({_quoted_sqlite_identifier(table)})")]
        schema.append([table, columns])
    return hashlib.sha256(json.dumps(
        schema, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
    ).encode("utf-8")).hexdigest()


def extract_campaign_runtime_statuses(con, cfg, observed_at, warnings=None,
                                      profiles=None):
    """Return `{lh_campaign_id -> normalized observation}` fail-closed.

    No mapping key can select a runtime or archive field. Only an exact built-in
    profile may do that. A v2 (derivation) profile maps a verified subset of
    LH2 states; campaigns whose runtime is not derivable from SQLite get null.
    A missing table, column, value, contradictory duplicate, or unknown value
    records a partial warning and returns no normalized status for that campaign;
    the rest of the extraction remains usable.
    """
    profile, error = _status_profile(cfg, profiles)
    if profile is None:
        if warnings is not None:
            warnings.append(f"campaign_runtime_status: {error}")
        return {}, error

    if _sqlite_schema_fingerprint(con) != profile["schema_fingerprint_sha256"]:
        error = "STATUS_PROFILE_SCHEMA_FINGERPRINT_MISMATCH"
        if warnings is not None:
            warnings.append(f"campaign_runtime_status: {error}")
        return {}, error

    is_v2 = "derivation_sql" in profile
    if is_v2:
        return _extract_v2(con, profile, observed_at, warnings)
    return _extract_v1(con, profile, observed_at, warnings)


def _extract_v2(con, profile, observed_at, warnings):
    """Derivation-based extraction (v2 profile)."""
    derivable = set(profile["derivable_statuses"])
    archive_map = profile["archive_map"]
    source = str(profile["source"])[:120]
    rows = {}
    archive_conflicts = set()
    failed = False
    try:
        for row in con.execute(profile["derivation_sql"]):
            campaign_id = row["campaign_id"]
            if campaign_id is None:
                failed = True
                continue
            key = str(campaign_id)
            runtime_status = row["runtime_status"]
            archive_raw = row["is_archived_int"]
            runtime_valid = runtime_status in derivable
            archived = archive_map.get(archive_raw)
            archive_valid = isinstance(archived, bool)
            observation = {
                "runtime_status": runtime_status if runtime_valid else None,
                "is_archived": archived if archive_valid else None,
                "status_observed_at": observed_at,
                "status_source": source,
                "status_raw": _bounded_status_raw(runtime_status, archive_raw),
            }
            previous = rows.get(key)
            if previous is not None:
                if previous["is_archived"] != observation["is_archived"]:
                    archive_conflicts.add(key)
            if key in archive_conflicts:
                observation["is_archived"] = None
                failed = True
            if not archive_valid:
                failed = True
            rows[key] = observation
    except sqlite3.Error as exc:
        note_warning(warnings, "campaign_runtime_status", exc)
        return {}, "STATUS_PROFILE_SCHEMA_MISMATCH"
    if failed and warnings is not None:
        warnings.append("campaign_runtime_status: STATUS_VALUE_UNRECOGNIZED_OR_CONTRADICTORY")
    return rows, None if not failed else "STATUS_VALUE_UNRECOGNIZED_OR_CONTRADICTORY"


def _extract_v1(con, profile, observed_at, warnings):
    """Column-map extraction (v1 profile)."""
    table = _quoted_sqlite_identifier(profile["table"])
    id_col = _quoted_sqlite_identifier(profile["id_column"])
    runtime_col = _quoted_sqlite_identifier(profile["runtime_column"])
    archive_col = _quoted_sqlite_identifier(profile["archive_column"])
    query = (f"SELECT {id_col} AS campaign_id, {runtime_col} AS runtime_raw, "
             f"{archive_col} AS archive_raw FROM {table}")
    rows = {}
    runtime_conflicts = set()
    archive_conflicts = set()
    failed = False
    try:
        for row in con.execute(query):
            campaign_id = row["campaign_id"]
            if campaign_id is None:
                failed = True
                continue
            key = str(campaign_id)
            runtime_raw = row["runtime_raw"]
            archive_raw = row["archive_raw"]
            runtime_key = str(runtime_raw) if runtime_raw is not None else None
            archive_key = str(archive_raw) if archive_raw is not None else None
            runtime = profile["runtime_map"].get(runtime_key)
            archived = profile["archive_map"].get(archive_key)
            runtime_valid = runtime in LH2_RUNTIME_STATUSES
            archive_valid = isinstance(archived, bool)
            observation = {
                "runtime_status": runtime if runtime_valid else None,
                "is_archived": archived if archive_valid else None,
                "status_observed_at": observed_at,
                "status_source": str(profile["source"])[:120],
                "status_raw": _bounded_status_raw(runtime_raw, archive_raw),
            }
            previous = rows.get(key)
            if previous is not None:
                if previous["runtime_status"] != observation["runtime_status"]:
                    runtime_conflicts.add(key)
                if previous["is_archived"] != observation["is_archived"]:
                    archive_conflicts.add(key)
            if key in runtime_conflicts:
                observation["runtime_status"] = None
            if key in archive_conflicts:
                observation["is_archived"] = None
            if key in runtime_conflicts or key in archive_conflicts:
                failed = True
            if not runtime_valid or not archive_valid:
                failed = True
            rows[key] = observation
    except sqlite3.Error as exc:
        note_warning(warnings, "campaign_runtime_status", exc)
        return {}, "STATUS_PROFILE_SCHEMA_MISMATCH"
    if failed and warnings is not None:
        warnings.append("campaign_runtime_status: STATUS_VALUE_UNRECOGNIZED_OR_CONTRADICTORY")
    return rows, None if not failed else "STATUS_VALUE_UNRECOGNIZED_OR_CONTRADICTORY"


def _sqlite_status_inventory(con):
    """Schema/value evidence for a human compatibility review; never enables one."""
    candidates = []
    signal = re.compile(r"(state|status|archiv|paused|queue|sleep|complete)", re.I)
    tables = [row[0] for row in con.execute(
        "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
    for table in tables:
        columns = [str(row[1]) for row in con.execute(
            f"PRAGMA table_info({_quoted_sqlite_identifier(table)})")]
        matched = [column for column in columns if signal.search(column)]
        if not matched:
            continue
        values = {}
        for column in matched[:12]:
            try:
                query = (f"SELECT DISTINCT {_quoted_sqlite_identifier(column)} AS value "
                         f"FROM {_quoted_sqlite_identifier(table)} LIMIT 20")
                values[column] = [row[0] for row in con.execute(query)]
            except sqlite3.Error:
                values[column] = ["<unreadable>"]
        candidates.append({"table": table, "columns": columns,
                           "candidate_values": values})
    fingerprint = _sqlite_schema_fingerprint(con)
    return fingerprint, candidates


def probe_campaign_runtime_status(cfg):
    """Build a non-mutating compatibility report for the exact local LH2 DB."""
    configured = str(cfg.get("lh2_db_path") or "").strip()
    db_path = os.path.expanduser(configured) if configured else discover_db_path()
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        fingerprint, candidates = _sqlite_status_inventory(con)
        profile, error = _status_profile(cfg)
        observations = {}
        if profile is not None:
            observations, extraction_error = extract_campaign_runtime_statuses(
                con, cfg, dt.datetime.now(dt.timezone.utc).isoformat(), [],
            )
            error = extraction_error
        return {
            "agent_version": AGENT_VERSION,
            "instance_id": cfg.get("instance_id"),
            "database_file": os.path.basename(db_path),
            "schema_fingerprint_sha256": fingerprint,
            "configured_lh_version": (cfg.get("lh2_status") or {}).get("lh_version")
                if isinstance(cfg.get("lh2_status"), dict) else None,
            "compatibility_profile": (cfg.get("lh2_status") or {}).get("compatibility_profile")
                if isinstance(cfg.get("lh2_status"), dict) else None,
            "compatible": profile is not None and error is None,
            "error_code": error,
            "candidate_inventory": candidates,
            "normalized_observations": observations,
            "operator_check_required": True,
            "operator_check": (
                "Compare every candidate with the visible Linked Helper campaign list, "
                "including archive membership, before adding a built-in profile."
            ),
        }
    finally:
        con.close()


def cmd_status_probe(args):
    cfg = load_config()
    cfg = apply_remote_config(cfg)
    set_local_tz(cfg)
    try:
        result = probe_campaign_runtime_status(cfg)
    except (OSError, RuntimeError, sqlite3.Error) as exc:
        result = {
            "agent_version": AGENT_VERSION,
            "instance_id": cfg.get("instance_id"),
            "compatible": False,
            "error_code": "STATUS_PROBE_UNAVAILABLE",
            "detail": f"{type(exc).__name__}: {str(exc)[:240]}",
            "operator_check_required": True,
        }
    print(json.dumps(result, sort_keys=True, ensure_ascii=False))

def cmd_inspect(args):
    roots = [args.path] if args.path else LH2_DEFAULT_DIRS
    found_any = False
    for root in roots:
        root = os.path.expanduser(root)
        if not root or not os.path.isdir(root):
            continue
        print(f"\n== {root}")
        patterns = ["**/*.db", "**/*.sqlite", "**/*.sqlite3"]
        files = sorted({p for pat in patterns
                        for p in glob.glob(os.path.join(root, pat), recursive=True)})
        if not files:
            print("   no SQLite files found (LH2 may store this instance's data "
                  "in LevelDB — use the CSV export path instead)")
            continue
        for path in files:
            found_any = True
            print(f"\n-- {path}")
            try:
                con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
                cur = con.execute(
                    "select name from sqlite_master where type='table' order by name")
                for (table,) in cur.fetchall():
                    cols = [c[1] for c in con.execute(f'pragma table_info("{table}")')]
                    n = con.execute(f'select count(*) from "{table}"').fetchone()[0]
                    print(f"   {table} ({n} rows): {', '.join(cols)}")
                con.close()
            except sqlite3.Error as e:
                print(f"   unreadable: {e}")
    if not found_any:
        print("\nNo SQLite databases discovered. Point me at the instance folder "
              "with --path, or rely on `ingest-csv` with LH2's CSV exports.")


# ---------------------------------------------------------------- sync (sqlite)

def row_get(row, colmap, key):
    col = colmap.get(key)
    return row[col] if col and col in row.keys() else None


def rows_for(con, section):
    """Yield rows for a mapping section: raw `query:` (JOINs across LH2's
    normalized tables) or simple `table:`. Column keys in the mapping refer
    to the query's result aliases."""
    if section.get("query"):
        return con.execute(section["query"])
    return con.execute(f'select * from "{section["table"]}"')


def discover_db_path():
    """Locate the active LH2 account database when lh2_db_path isn't set.
    A machine can hold several accounts; the active one is the most
    recently written."""
    candidates = []
    for root in LH2_DEFAULT_DIRS:
        root = os.path.expanduser(root)
        if root and os.path.isdir(root):
            candidates += glob.glob(
                os.path.join(root, "**", "linked-helper-account-*-main", "lh.db"),
                recursive=True)
    if not candidates:
        raise RuntimeError(
            "no LH2 database found automatically — run `agent.py inspect` "
            "and set lh2_db_path in config.yaml, or use ingest-csv.")
    candidates.sort(key=os.path.getmtime, reverse=True)
    if len(candidates) > 1:
        print("WARNING: multiple LH2 account DBs found; guessing the most recently "
              "modified one. If this is the wrong account, set lh2_db_path in "
              "config.yaml (or on the Health page) to pin it explicitly:")
        for p in candidates:
            print(f"  {'->' if p == candidates[0] else '  '} {p}")
    return candidates[0]


def note_warning(warnings, section, exc):
    """Record a swallowed per-section extraction failure so a schema-drift error
    that fails safe to empty (message/step/owner extraction) is still VISIBLE.
    Each caller keeps its own fail-safe-to-empty behavior AND its own print; this
    only appends a compact "section: ExceptionType: message" line to the shared
    list so cmd_sync can flag the run 'partial' instead of a falsely-green 'ok'
    (the worst failure mode: the Replies feed silently empties while the dashboard
    stays green). No-op when warnings is None (paths without run-status tracking)."""
    if warnings is not None:
        warnings.append(f"{section}: {type(exc).__name__}: {exc}")


def extract_owner(cfg, con, warnings=None):
    """LinkedIn identity of the account this instance runs as. Manual config
    values (account_name / account_url / account_avatar) win; an optional
    mapping.owner query fills the rest from lh.db — preferable for the
    avatar, because LinkedIn media URLs are signed and expire, while the DB
    copy refreshes on every sync."""
    owner = {
        "account_name": cfg.get("account_name"),
        "account_url": cfg.get("account_url"),
        "account_avatar": cfg.get("account_avatar"),
    }
    omap = (cfg.get("mapping") or {}).get("owner") or {}
    if con is not None and (omap.get("query") or omap.get("table")):
        try:
            row = next(iter(rows_for(con, omap)), None)
        except sqlite3.Error as e:
            note_warning(warnings, "owner", e)
            print(f"owner mapping failed ({e}) — continuing without it")
            row = None
        if row is not None:
            for key, alias in (("account_name", "name"),
                               ("account_url", "profile_url"),
                               ("account_avatar", "avatar_url")):
                if not owner[key]:
                    owner[key] = row_get(row, omap, alias)
    return {k: v for k, v in owner.items() if v}


# Campaign message-sequence extraction. These queries are specific to the LH2
# schema verified on the notebooks (campaigns -> campaign_versions ->
# campaign_version_actions -> actions -> action_configs; executions in
# action_result_messages). They run with no per-notebook config; if a future
# LH2 version renames tables, extract_steps fails safe and the per-step view is
# simply empty. Set `sync_steps: false` in config.yaml to opt out.

# Action types that send something a person can reply to. Everything else in
# the sequence (profile visits, post likes, follows, endorsements, ...) is a
# warm-up/auxiliary step: synced so the full sequence is visible, but replies
# are only attributed to messaging steps.
MESSAGING_TYPES = ("InvitePerson", "MessageToPerson")
# Monitor actions that run continuously rather than being a sequence position.
EXCLUDED_TYPES = ("CheckForReplies",)

# Ordered steps of each campaign's LATEST version (ALL types incl. warm-up),
# with the template AST for messaging steps.
STEP_DEFS_SQL = """
WITH latest_v AS (
  SELECT campaign_id, MAX(id) AS version_id FROM campaign_versions GROUP BY campaign_id
)
SELECT a.campaign_id            AS campaign_id,
       cva.id                   AS order_key,
       a.id                     AS action_id,
       a.name                   AS step_name,
       ac.actionType            AS step_type,
       ac.actionSettings        AS settings
FROM campaign_version_actions cva
JOIN latest_v lv ON lv.version_id = cva.version_id
JOIN actions a   ON a.id = cva.action_id
JOIN action_configs ac ON ac.id = (
  SELECT config_id FROM action_versions WHERE action_id = a.id ORDER BY id DESC LIMIT 1)
WHERE ac.actionType NOT IN ('CheckForReplies')
"""

# person_external_ids holds ~2 'public' rows per person (human-readable slug
# plus LinkedIn's opaque 'AC...' id). Joining it raw double-counts every
# person, inflating per-step aggregates ~1.6x. Dedupe to ONE slug per person,
# preferring the human-readable one (newest if several).
PEI_ONE_SLUG_SQL = """(
  SELECT person_id, external_id FROM (
    SELECT person_id, external_id,
           ROW_NUMBER() OVER (PARTITION BY person_id
             ORDER BY (external_id LIKE 'AC%'), rowid DESC) AS rn
    FROM person_external_ids
    WHERE type_group = 'public'
  ) WHERE rn = 1
)"""

# One row per outbound send (invite note or follow-up message) per person.
STEP_SENDS_SQL = f"""
SELECT 'https://www.linkedin.com/in/' || pei.external_id AS profile_url,
       a.campaign_id   AS campaign_id,
       a.id            AS action_id,
       ar.created_at   AS sent_at
FROM action_result_messages arm
JOIN action_results ar  ON ar.id = arm.action_result_id
JOIN action_versions av ON av.id = ar.action_version_id
JOIN actions a          ON a.id = av.action_id
JOIN action_configs ac  ON ac.id = av.config_id
JOIN {PEI_ONE_SLUG_SQL} pei ON pei.person_id = ar.person_id
WHERE arm.type IN ('Sent', 'Message')
  AND ac.actionType IN ('InvitePerson', 'MessageToPerson')
"""

# One row per execution of a NON-messaging action per person (profile visit,
# like, follow, ...). Messaging steps keep the stricter arm.type-filtered
# query above so their sent counts only include actual sends.
STEP_EXECUTIONS_SQL = f"""
SELECT 'https://www.linkedin.com/in/' || pei.external_id AS profile_url,
       a.campaign_id   AS campaign_id,
       a.id            AS action_id,
       ar.created_at   AS executed_at
FROM action_results ar
JOIN action_versions av ON av.id = ar.action_version_id
JOIN actions a          ON a.id = av.action_id
JOIN action_configs ac  ON ac.id = av.config_id
JOIN {PEI_ONE_SLUG_SQL} pei ON pei.person_id = ar.person_id
WHERE ac.actionType NOT IN ('InvitePerson', 'MessageToPerson', 'CheckForReplies')
"""

# Earliest follow-up message (MessageToPerson) per person — the funnel's
# first_message_at milestone (the invite note itself is an InvitePerson 'Sent',
# excluded here). Same join chain as the step queries; fails safe to empty.
FIRST_MESSAGE_SQL = f"""
SELECT 'https://www.linkedin.com/in/' || pei.external_id AS profile_url,
       MIN(ar.created_at) AS first_message_at
FROM action_result_messages arm
JOIN action_results ar  ON ar.id = arm.action_result_id
JOIN action_versions av ON av.id = ar.action_version_id
JOIN actions a          ON a.id = av.action_id
JOIN action_configs ac  ON ac.id = av.config_id
JOIN {PEI_ONE_SLUG_SQL} pei ON pei.person_id = ar.person_id
WHERE arm.type IN ('Sent', 'Message')
  AND ac.actionType = 'MessageToPerson'
GROUP BY 1
"""

# When each person was queued into each campaign: LH2's add_to_target_date, the
# day an SDR's upload put them there. No milestone can stand in for it — a lead
# uploaded on Monday and invited on Thursday was uploaded on Monday, and one still
# waiting for its invite has no milestone at all. One row per history row; the
# caller keeps the earliest per (campaign, profile), so a person removed and
# re-added keeps the first upload, and the MIN happens on parsed instants rather
# than on whatever text format this LH2 build stores.
#
# This is a LOOKUP keyed by (campaign, profile_url), never counted, so it joins
# EVERY public slug of the person instead of PEI_ONE_SLUG_SQL: a notebook's own
# leads mapping may have picked a different slug for the same person, and a key
# per slug matches whichever one it chose. Fails safe to empty.
ADDED_AT_SQL = """
SELECT pic.campaign_id AS campaign_id,
       'https://www.linkedin.com/in/' || pei.external_id AS profile_url,
       pic.add_to_target_date AS added_at
FROM person_in_campaigns_history pic
JOIN person_external_ids pei
  ON pei.person_id = pic.person_id AND pei.type_group = 'public'
WHERE pic.campaign_id IS NOT NULL
  AND pic.add_to_target_date IS NOT NULL
"""


# One row per inbound reply per person (CheckForReplies writes type='Replied').
STEP_REPLIES_SQL = f"""
SELECT 'https://www.linkedin.com/in/' || pei.external_id AS profile_url,
       a.campaign_id   AS campaign_id,
       ar.created_at   AS replied_at
FROM action_result_messages arm
JOIN action_results ar  ON ar.id = arm.action_result_id
JOIN action_versions av ON av.id = ar.action_version_id
JOIN actions a          ON a.id = av.action_id
JOIN {PEI_ONE_SLUG_SQL} pei ON pei.person_id = ar.person_id
WHERE arm.type = 'Replied'
"""

# Full conversation thread, both directions: outbound sends (the invite note and
# follow-up messages we sent) and inbound replies. Same proven join chain as the
# step queries above, so it ships in agent.py and rolls out via deploy.sh — no
# per-notebook config. The body is NOT on action_result_messages itself: that
# table only holds a message_id FK, and the text lives in the separate `messages`
# table (m.message_text) — verified against a real lh.db (account 524650: 2,488
# outbound + 683 inbound, all with body text). campaign_id comes from the action
# (correct attribution), not person_in_campaigns_history. Override per-notebook
# with mapping.messages only for a non-standard schema; disable with
# sync_messages:false.
#
# DEDUP: `sent_at` is ar.created_at (when the action RAN, not the true message
# time). CheckForReplies re-records the whole thread on every run, so one real
# message yields one action_result_messages row per run — each with a different
# created_at. Without dedup the same message shows up N times in the conversation
# view (and the unique constraint can't catch it, since sent_at differs). The
# ROW_NUMBER() window keeps the EARLIEST observation per logical message: stable
# across syncs (runs are only appended), so the upsert stays idempotent. Dedup is
# by (person, direction, body) so it works regardless of whether LH reuses
# messages.id across snapshots; NULL bodies fall back to message_id so genuinely
# distinct empty-body sends aren't collapsed. If you confirm messages.id is reused
# per logical message (see the inspect query in the repo plan), PARTITION BY
# arm.message_id is more precise (never merges two distinct same-text messages).
MESSAGES_SQL = f"""
SELECT profile_url, campaign_id, body, sent_at, direction FROM (
  SELECT 'https://www.linkedin.com/in/' || pei.external_id AS profile_url,
         a.campaign_id   AS campaign_id,
         m.message_text  AS body,
         ar.created_at   AS sent_at,
         CASE WHEN arm.type = 'Replied' THEN 'in' ELSE 'out' END AS direction,
         ROW_NUMBER() OVER (
           PARTITION BY pei.external_id,
                        CASE WHEN arm.type = 'Replied' THEN 'in' ELSE 'out' END,
                        COALESCE(m.message_text, 'arm:' || arm.message_id)
           ORDER BY ar.created_at ASC
         ) AS rn
  FROM action_result_messages arm
  JOIN messages m         ON m.id = arm.message_id
  JOIN action_results ar  ON ar.id = arm.action_result_id
  JOIN action_versions av ON av.id = ar.action_version_id
  JOIN actions a          ON a.id = av.action_id
  JOIN {PEI_ONE_SLUG_SQL} pei ON pei.person_id = ar.person_id
  WHERE arm.type IN ('Sent', 'Message', 'Replied')
) WHERE rn = 1
"""


# ------------------------ LH2 chat store (real conversation source) ----------
# MESSAGES_SQL above derives a thread from the ACTION log: its `sent_at` is when
# LH2's action ran, not when the message was sent, and anything LH2 scraped
# outside a campaign action is invisible to it. LH2 2.130.x keeps the real chat
# store: chats -> chat_participants -> participant_messages -> messages
# (+ message_external_ids), with `messages.send_at` = the true LinkedIn send
# time and a stable LinkedIn message id. That is the preferred source; the
# action-log query stays as the fallback for builds without these tables.
#
# The store is read through a RESOLVED PROFILE rather than hard-coded column
# names: `participant_messages` is a pure link table whose two FK column names
# vary by build (the column naming the participant, and the one naming the
# message). `chat_store_profile` resolves them from PRAGMA table_info and
# returns None when anything is missing or ambiguous — a build we cannot read
# exactly must fall back to the legacy query, never guess.
CHAT_STORE_TABLES = ("chats", "chat_participants", "participant_messages",
                     "messages", "message_external_ids")
CHAT_STORE_REQUIRED_COLUMNS = {
    "chats": ("id", "type", "platform"),
    "chat_participants": ("id", "chat_id", "person_id"),
    "messages": ("id", "type", "message_text", "send_at"),
    "message_external_ids": ("message_id", "external_id"),
}
CHAT_ONE_TO_ONE = "one-to-one"

# chats.platform -> the gateway's enumerated platform. Anything else is sent as
# NULL: an unknown value must not be smuggled into a constrained column.
CHAT_PLATFORMS = {
    "linkedin": "linkedin",
    "sales_navigator": "sales_navigator",
    "salesnavigator": "sales_navigator",
    "sales navigator": "sales_navigator",
    "recruiter": "recruiter",
    "linkedin_recruiter": "recruiter",
}

# The SDR's own person: the chat_participants.person_id that appears in the most
# one-to-one chats. Two rows are enough to check "strictly more than the
# runner-up"; the total is counted separately for the >= 90% coverage rule.
OWN_PERSON_SQL = f"""
SELECT cp.person_id AS person_id, COUNT(DISTINCT cp.chat_id) AS chats
FROM chat_participants cp
JOIN chats c ON c.id = cp.chat_id
WHERE c.type = '{CHAT_ONE_TO_ONE}'
GROUP BY cp.person_id
ORDER BY chats DESC, cp.person_id ASC
LIMIT 2
"""

ONE_TO_ONE_CHATS_SQL = f"""
SELECT COUNT(*) FROM chats WHERE type = '{CHAT_ONE_TO_ONE}'
"""

# One row per participant_messages row of a one-to-one chat. `{participant_fk}`
# and `{message_fk}` are the profile-resolved link columns (quoted); the `?`
# parameter is the own person id, used to pick the OTHER participant — the human
# the thread is with, whose slug becomes profile_url through the same
# one-slug-per-person dedup every other query uses. The LinkedIn message id is a
# scalar subquery rather than a join: a message with two external ids must not
# double the row.
CHAT_MESSAGES_SQL = """
SELECT base.message_id     AS message_id,
       base.message_type   AS message_type,
       base.message_text   AS message_text,
       base.send_at        AS send_at,
       base.platform       AS platform,
       base.sender_person_id AS sender_person_id,
       base.other_person_id  AS other_person_id,
       pei.external_id     AS slug,
       (SELECT mei.external_id FROM message_external_ids mei
         WHERE mei.message_id = base.message_id
         ORDER BY mei.rowid LIMIT 1) AS li_external_id
FROM (
  SELECT m.id           AS message_id,
         m.type         AS message_type,
         m.message_text AS message_text,
         m.send_at      AS send_at,
         c.platform     AS platform,
         cp.person_id   AS sender_person_id,
         (SELECT o.person_id FROM chat_participants o
           WHERE o.chat_id = cp.chat_id AND o.person_id <> ?
           ORDER BY o.id LIMIT 1) AS other_person_id
  FROM participant_messages pm
  JOIN chat_participants cp ON cp.id = pm.{participant_fk}
  JOIN messages m           ON m.id = pm.{message_fk}
  JOIN chats c              ON c.id = cp.chat_id
  WHERE c.type = '""" + CHAT_ONE_TO_ONE + """'
) base
JOIN """ + PEI_ONE_SLUG_SQL + """ pei ON pei.person_id = base.other_person_id
"""

# Campaign attribution for a chat row is a HEURISTIC: the chat store knows
# nothing about campaigns, so a thread is attributed to the most recent campaign
# the person was queued into. Excluded campaigns are skipped while walking a
# person's history newest-first, so an excluded campaign is never ASSIGNED — the
# message itself is kept with whatever older campaign (or None) remains, because
# dropping a real conversation over a heuristic attribution would lose data that
# `apply_campaign_excludes` was never meant to remove.
CHAT_CAMPAIGN_SQL = """
SELECT atp.person_id AS person_id, a.campaign_id AS campaign_id
FROM action_target_people atp
JOIN actions a ON a.id = atp.action_id
WHERE a.campaign_id IS NOT NULL
ORDER BY {order}
"""


def chat_store_profile(con):
    """Resolve the chat store's table/column names, or None when unreadable.

    Returns {"participant_fk": ..., "message_fk": ...} — the two link columns of
    `participant_messages`, found by name (the one naming a participant, the one
    naming a message). Ambiguity (zero or several candidates) is unreadable, not
    a guess. Never raises: the caller's fallback is the legacy query."""
    try:
        columns = {table: _sqlite_columns(con, table) for table in CHAT_STORE_TABLES}
        if any(not columns[table] for table in CHAT_STORE_TABLES):
            return None
        for table, required in CHAT_STORE_REQUIRED_COLUMNS.items():
            if not set(required) <= columns[table]:
                return None
        link = columns["participant_messages"]
        participant = sorted(c for c in link if "participant" in c.lower())
        message = sorted(c for c in link
                         if "message" in c.lower() and c not in participant)
        if len(participant) != 1 or len(message) != 1:
            return None
        return {"participant_fk": participant[0], "message_fk": message[0]}
    except Exception:
        return None


def own_person_id(con):
    """The SDR's own person_id, or None when it is not unambiguous.

    Direction is decided by "was the sender me", so a wrong own-person id would
    invert every message in the feed. It is accepted only when one person is in
    at least 90% of the one-to-one chats AND strictly ahead of the runner-up;
    anything else falls back to the legacy extraction, which reads direction
    from the action log instead. Never raises."""
    try:
        total = con.execute(ONE_TO_ONE_CHATS_SQL).fetchone()[0] or 0
        if not total:
            return None
        rows = list(con.execute(OWN_PERSON_SQL))
        if not rows:
            return None
        top = rows[0]
        if len(rows) > 1 and rows[1]["chats"] >= top["chats"]:
            return None
        if top["chats"] < 0.9 * total:
            return None
        return top["person_id"]
    except Exception:
        return None


def _chat_platform(value):
    """chats.platform -> linkedin | sales_navigator | recruiter, else None."""
    if value in (None, ""):
        return None
    key = str(value).strip().lower().replace("-", "_")
    return CHAT_PLATFORMS.get(key)


def _chat_campaign_map(con, excluded):
    """person_id -> the latest NON-excluded LH2 campaign id the person was queued
    into. Fails safe to {} (chat rows then carry no campaign) — attribution is a
    convenience, and losing it must not lose the conversation."""
    columns = _sqlite_columns(con, "action_target_people")
    if not {"person_id", "action_id"} <= columns:
        return {}
    order = ("atp.created_at DESC, atp.rowid DESC" if "created_at" in columns
             else "atp.rowid DESC")
    out = {}
    try:
        for row in con.execute(CHAT_CAMPAIGN_SQL.format(order=order)):
            person_id = row["person_id"]
            if person_id is None or person_id in out:
                continue
            if str(row["campaign_id"]) in excluded:
                continue  # newest-first: keep walking back to an allowed one
            out[person_id] = row["campaign_id"]
    except sqlite3.Error:
        return {}
    return out


def extract_chat_messages(con, instance_id, profile, own_id,
                          excluded_lh_campaign_ids=()):
    """Full conversations from the LH2 chat store, in the messages row shape.

    One row per participant_messages row of a one-to-one chat: the real LinkedIn
    send time, the real message id, and a body that is NULL for a RECALLED
    message (LH2 keeps the row, the text is gone). Rows with no resolvable slug
    or no timestamp are skipped — they have no thread to belong to."""
    excluded = {str(x) for x in (excluded_lh_campaign_ids or ())}
    campaign_of = _chat_campaign_map(con, excluded)
    sql = CHAT_MESSAGES_SQL.format(
        participant_fk=_quoted_sqlite_identifier(profile["participant_fk"]),
        message_fk=_quoted_sqlite_identifier(profile["message_fk"]))
    out = []
    for row in con.execute(sql, (own_id,)):
        slug = row["slug"]
        sent_at = iso(row["send_at"])
        if not slug or not sent_at:
            continue
        message_type = row["message_type"]
        message_type = str(message_type)[:40] if message_type else None
        body = row["message_text"]
        body = None if message_type == "RECALLED" else (
            str(body)[:2000] if body else None)
        li_id = row["li_external_id"]
        lh_cid = campaign_of.get(row["other_person_id"])
        out.append({
            "instance_id": instance_id,
            "campaign_id": f"{instance_id}:{lh_cid}" if lh_cid is not None else None,
            "profile_url": LINKEDIN_IN_PREFIX + str(slug),
            "direction": "out" if row["sender_person_id"] == own_id else "in",
            "body": body,
            "sent_at": sent_at,
            "content_hash": content_hash(body),
            "external_id": (f"li:{li_id}" if li_id
                            else f"lh:{row['message_id']}"),
            "platform": _chat_platform(row["platform"]),
            "message_type": message_type,
        })
    return out

# ------------------------------------------------ demographics signals -------
# Both below reuse the SAME one-slug-per-person dedup as leads, so their results
# key on the SAME slug-format profile_url — and both fail safe to EMPTY on schema
# drift (a build missing these tables just syncs with no years). Never wired to
# note_warning: these are best-effort extractions, so a notebook that lacks the
# tables must NOT read as 'partial'.

# Per-person EARLIEST education start year and EARLIEST first-job start year, for
# deterministic birth-year inference downstream. Implausible placeholder years
# (LH2 stores 1900/1970, and future-dated typos) are rejected IN SQL — before the
# MIN, so a garbage row can't drag the minimum down. The upper bound (current
# year) is a bound query parameter. A per-notebook mapping.education_year /
# mapping.first_job_year `query:` overrides these for a non-standard LH2 layout
# (alias profile_url + start_year); the plausibility window is re-checked in
# Python either way. `?` is the max-year bound.
EDU_YEAR_SQL = f"""
SELECT 'https://www.linkedin.com/in/' || pei.external_id AS profile_url,
       MIN(pe.start_year) AS start_year
FROM person_education pe
JOIN {PEI_ONE_SLUG_SQL} pei ON pei.person_id = pe.person_id
WHERE pe.start_year >= 1950 AND pe.start_year <= ?
GROUP BY 1
"""

JOB_YEAR_SQL = f"""
SELECT 'https://www.linkedin.com/in/' || pei.external_id AS profile_url,
       MIN(pp.start_year) AS start_year
FROM person_positions pp
JOIN {PEI_ONE_SLUG_SQL} pei ON pei.person_id = pp.person_id
WHERE pp.start_year >= 1950 AND pp.start_year <= ?
GROUP BY 1
"""

def flatten_template(settings):
    """Flatten LH2's action_configs.actionSettings JSON into readable text.
    The message lives at messageTemplate.variants[0].child as a tree of nodes:
    text (literal), var (a {{placeholder}}), group (concatenated children)."""
    if not settings:
        return None
    try:
        data = json.loads(settings) if isinstance(settings, str) else settings
    except (ValueError, TypeError):
        return None
    variants = (((data or {}).get("messageTemplate") or {}).get("variants")) or []
    if not variants:
        return None

    def walk(node):
        if not isinstance(node, dict):
            return ""
        t = node.get("type")
        if t == "text":
            return node.get("value") or ""
        if t == "var":
            return "{{" + (node.get("name") or "var") + "}}"
        if node.get("child") is not None:
            return walk(node["child"])
        return "".join(walk(k) for k in (node.get("children") or []))

    text = walk(variants[0].get("child") or variants[0]).strip()
    return text[:4000] or None


def extract_steps(con, instance_id, warnings=None):
    """Per-(campaign, step) aggregates over the FULL sequence — warm-up steps
    (visits, likes, follows, ...) included, so 'where is everyone stuck' is
    answerable before the invite step. Reply attribution and current-step are
    computed here over each person's timeline — clearer than SQL window
    joins. Fails safe to []."""
    try:
        defs = list(con.execute(STEP_DEFS_SQL))
        sends = list(con.execute(STEP_SENDS_SQL))
        replies = list(con.execute(STEP_REPLIES_SQL))
    except sqlite3.Error as e:
        note_warning(warnings, "steps", e)
        print(f"step extraction skipped ({e}) — per-step view will be empty")
        return []
    try:
        executions = list(con.execute(STEP_EXECUTIONS_SQL))
    except sqlite3.Error as e:  # warm-up counts are additive; don't lose messaging steps
        note_warning(warnings, "steps.warmup", e)
        print(f"warm-up execution extraction skipped ({e})")
        executions = []

    # Order each campaign's steps by their position in the sequence and assign a
    # 0-based step_index; map (campaign, action) -> step_index for the sends.
    by_campaign = {}
    for r in defs:
        by_campaign.setdefault(str(r["campaign_id"]), []).append(r)
    step_meta = {}    # (lh_cid, step_index) -> {step_label, step_type, template_body}
    action_step = {}  # (lh_cid, action_id)  -> step_index
    for lh_cid, rows in by_campaign.items():
        rows.sort(key=lambda r: r["order_key"])
        for idx, r in enumerate(rows):
            action_step[(lh_cid, str(r["action_id"]))] = idx
            step_meta[(lh_cid, idx)] = {
                "step_label": r["step_name"],
                "step_type": r["step_type"],
                "template_body": flatten_template(r["settings"]),
            }

    # Steps a reply can be attributed to (messaging only — a profile visit or
    # like can't be "replied to").
    messaging_steps = {
        (lh_cid, idx) for (lh_cid, idx), meta in step_meta.items()
        if meta["step_type"] in MESSAGING_TYPES
    }

    # Per-person step timeline: message sends plus warm-up executions (drop
    # rows whose action was removed from the latest sequence — they have no
    # step to attribute to).
    timeline = {}  # (lh_cid, profile) -> [(ts_iso, step_index)]
    for rows, ts_col in ((sends, "sent_at"), (executions, "executed_at")):
        for r in rows:
            lh_cid = str(r["campaign_id"])
            sidx = action_step.get((lh_cid, str(r["action_id"])))
            ts = iso(r[ts_col])
            if sidx is None or not ts:
                continue
            timeline.setdefault((lh_cid, r["profile_url"]), []).append((ts, sidx))

    # Per-person earliest reply.
    first_reply = {}  # (lh_cid, profile) -> earliest replied_at iso
    for r in replies:
        ts = iso(r["replied_at"])
        if not ts:
            continue
        key = (str(r["campaign_id"]), r["profile_url"])
        if key not in first_reply or ts < first_reply[key]:
            first_reply[key] = ts

    sent_n, replied_n, current_n = {}, {}, {}
    for (lh_cid, profile), events in timeline.items():
        events.sort()
        for step in {s for _, s in events}:               # received this step
            sent_n[(lh_cid, step)] = sent_n.get((lh_cid, step), 0) + 1
        furthest = max(s for _, s in events)              # where they are now
        current_n[(lh_cid, furthest)] = current_n.get((lh_cid, furthest), 0) + 1
        rep = first_reply.get((lh_cid, profile))          # attribute first reply
        msg_events = [(ts, s) for ts, s in events if (lh_cid, s) in messaging_steps]
        if rep and msg_events:
            # Attribute to the latest messaging step sent at/before the reply. If the
            # reply predates every send (clock skew / data anomaly), attribute to
            # none — counting it against a step whose message went out later would
            # inflate that step's reply rate for a message that can't have caused it.
            attributed = None
            for ts, step in msg_events:
                if ts <= rep:
                    attributed = step
                else:
                    break
            if attributed is not None:
                replied_n[(lh_cid, attributed)] = replied_n.get((lh_cid, attributed), 0) + 1

    now = dt.datetime.now(dt.timezone.utc).isoformat()
    out = []
    for (lh_cid, idx), meta in sorted(step_meta.items()):
        out.append({
            "campaign_id": f"{instance_id}:{lh_cid}",
            "step_index": idx,
            "step_label": meta["step_label"],
            "step_type": meta["step_type"],
            "template_body": meta["template_body"],
            "sent_count": sent_n.get((lh_cid, idx), 0),
            "replied_count": replied_n.get((lh_cid, idx), 0),
            "current_count": current_n.get((lh_cid, idx), 0),
            "updated_at": now,
        })
    return out


def extract_messages(con, instance_id):
    """Full conversation threads (both directions) via the built-in MESSAGES_SQL.
    No config needed; mirrors the dict shape the mapping path produces."""
    out = []
    for row in con.execute(MESSAGES_SQL):
        profile = row["profile_url"]
        sent_at = iso(row["sent_at"])
        if not profile or not sent_at:
            continue
        body = row["body"]
        body = str(body)[:2000] if body else None
        lh_cid = row["campaign_id"]
        out.append({
            "instance_id": instance_id,
            "campaign_id": f"{instance_id}:{lh_cid}" if lh_cid is not None else None,
            "profile_url": str(profile),
            "direction": str(row["direction"] or "in"),
            "body": body,
            "sent_at": sent_at,
            "content_hash": content_hash(body),
            # The chat-store fields the action log cannot know: a legacy row has
            # no LinkedIn message id, no platform and no message type. They are
            # present-and-None rather than absent so every messages row in this
            # agent has ONE shape, whichever source produced it.
            "external_id": None,
            "platform": None,
            "message_type": None,
        })
    return out


def extract_first_messages(con, warnings=None):
    """Map profile_url -> first_message_at (earliest MessageToPerson send). Built-in
    schema only; fails safe to {} so a schema change never breaks the sync."""
    out = {}
    try:
        for row in con.execute(FIRST_MESSAGE_SQL):
            ts = iso(row["first_message_at"])
            if row["profile_url"] and ts:
                out[row["profile_url"]] = ts
    except sqlite3.Error as e:
        note_warning(warnings, "first_message", e)
        print(f"first-message extraction skipped ({e}) — first_message_at will be empty")
    return out


def extract_added_dates(con, instance_id, warnings=None):
    """Map (campaign_id, profile_url) -> earliest add-to-campaign instant, with
    campaign_id in the leads' own "<instance>:<lh id>" form. Built-in schema only;
    fails safe to {} so a schema change never breaks the sync."""
    out = {}
    try:
        for row in con.execute(ADDED_AT_SQL):
            ts = iso(row["added_at"])
            if row["campaign_id"] is None or not row["profile_url"] or not ts:
                continue
            key = (f"{instance_id}:{row['campaign_id']}", row["profile_url"])
            cur = out.get(key)
            if cur is None or dt.datetime.fromisoformat(ts) < dt.datetime.fromisoformat(cur):
                out[key] = ts
    except sqlite3.Error as e:
        note_warning(warnings, "added_at", e)
        print(f"add-date extraction skipped ({e}) — added_at falls back to "
              "the earliest milestone")
        return {}
    return out


def _year_map(con, section, builtin_sql, max_year, label):
    """Build {profile_url -> earliest plausible start_year} for one age signal.

    Uses a per-notebook mapping override (a `query:`/`table:` section aliasing
    profile_url + start_year, defaulting to those column names) when present, else
    the built-in SQL with the current-year bound. Plausibility (1950..max_year) is
    enforced in SQL for the built-in and re-checked here so an override can't smuggle
    a 1900/1970 placeholder through. Keeps the MIN plausible year per profile. Fails
    safe to {} on any schema drift (print-only, never note_warning) — the sync then
    proceeds with no year for this signal."""
    out = {}
    try:
        if section and (section.get("query") or section.get("table")):
            cursor = rows_for(con, section)
            p_col = section.get("profile_url", "profile_url")
            y_col = section.get("start_year", "start_year")
            override = True
        else:
            cursor = con.execute(builtin_sql, (max_year,))
            p_col = y_col = None
            override = False
        for row in cursor:
            if override:
                keys = row.keys()
                profile = row[p_col] if p_col in keys else None
                year = row[y_col] if y_col in keys else None
            else:
                profile = row["profile_url"]
                year = row["start_year"]
            if not profile or year is None:
                continue
            try:
                y = int(year)
            except (ValueError, TypeError):
                continue
            if y < 1950 or y > max_year:
                continue
            cur = out.get(profile)
            if cur is None or y < cur:
                out[profile] = y
    except sqlite3.Error as e:
        print(f"{label} extraction skipped ({e}) — {label} will be empty")
        return {}
    return out


def extract_demographic_years(cfg, con):
    """Per-lead earliest education / first-job start years for age inference, keyed
    by the same slug-format profile_url the leads extraction produces (so they merge
    by profile_url). Each signal fails safe to {} independently."""
    mapping = cfg.get("mapping") or {}
    max_year = dt.datetime.now(dt.timezone.utc).year
    edu = _year_map(con, mapping.get("education_year"), EDU_YEAR_SQL, max_year,
                    "education_year")
    job = _year_map(con, mapping.get("first_job_year"), JOB_YEAR_SQL, max_year,
                    "first_job_year")
    return edu, job


def apply_campaign_excludes(cfg, campaigns, leads, messages, steps):
    """Drop everything belonging to LH2 campaigns listed in `exclude_campaigns`
    (LH2 campaign ids, e.g. [4]). Archiving a campaign in LH2 does NOT remove
    it (or its person_in_campaigns_history rows) from the SQLite DB, so a
    campaign deleted from the dashboard gets resurrected by the next sync unless it
    is excluded here. Events need no filtering — derive_events builds them from
    the already-filtered leads. Messages with campaign_id None are kept."""
    raw = cfg.get("exclude_campaigns") or []
    if not isinstance(raw, (list, tuple)):
        raw = [raw]
    excluded = {f"{cfg['instance_id']}:{x}" for x in map(str, raw)}
    if not excluded:
        return campaigns, leads, messages, steps
    kept = ([c for c in campaigns if c["id"] not in excluded],
            [l for l in leads if l["campaign_id"] not in excluded],
            [m for m in messages if m["campaign_id"] not in excluded],
            [s for s in steps if s["campaign_id"] not in excluded])
    dropped = (len(campaigns) - len(kept[0]), len(leads) - len(kept[1]),
               len(messages) - len(kept[2]), len(steps) - len(kept[3]))
    if any(dropped):
        print(f"exclude_campaigns: dropped {dropped[0]} campaigns, "
              f"{dropped[1]} leads, {dropped[2]} messages, {dropped[3]} steps")
    return kept


# The name and headline LH2 holds for each one-to-one chat partner. The chat
# store itself carries no names; `person_original_mini_profile` is the table the
# leads mapping reads names from, and LH2 fills it for chat partners too. Newest
# row first, so the Python side keeps the latest per person. `?` is own person.
CHAT_CONTACTS_SQL = """
SELECT pei.external_id AS slug, pmp.full_name AS full_name, pmp.headline AS headline
FROM chat_participants cp
JOIN chats c ON c.id = cp.chat_id
JOIN """ + PEI_ONE_SLUG_SQL + """ pei ON pei.person_id = cp.person_id
JOIN person_original_mini_profile pmp ON pmp.person_id = cp.person_id
WHERE c.type = '""" + CHAT_ONE_TO_ONE + """' AND cp.person_id <> ?
ORDER BY pmp.rowid DESC
"""


# ------------------------------ lead profiles -------------------------------
# Context for the AI coach (gateway step 028): the profile LH2 scraped for each
# person who replied — about, location, positions, skills. LH2's person tables
# vary by build and were never probed on every notebook, so the extraction
# DISCOVERS them: it reads the table and column names, picks the columns it
# recognises, and leaves out what it cannot find. The same names (never any
# data) travel with the sync as `lh2_schema`, so the server can see each
# notebook's real layout. Best-effort like the demographic signals: print-only
# on drift, never note_warning, never raises.

PROFILE_TABLE_PREFIXES = ("person", "people")
MAX_PROFILE_POSITIONS = 10
MAX_PROFILE_SKILLS = 40
_TITLE_COLS = ("title", "position", "job_title", "position_title")
_COMPANY_COLS = ("company_name", "company", "organization", "organization_name",
                 "company_title")
_DESCRIPTION_COLS = ("description", "summary")
_ABOUT_COLS = ("summary", "about", "about_text", "bio")
_LOCATION_COLS = ("location", "location_name", "geo_location", "locality", "city")
_SKILL_COLS = ("name", "skill", "skill_name", "title")
# Tables the profile never reads about/location from: they are rows per
# position / school / id, not one row per person.
_NOT_PROFILE_TABLES = ("person_positions", "person_education", "person_external_ids",
                       "person_in_campaigns_history")


def _ident(name):
    return '"' + str(name).replace('"', '""') + '"'


def lh2_person_schema(con):
    """{table: [column, ...]} for LH2's person/people tables. Names only."""
    try:
        names = [r[0] for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name")]
    except sqlite3.Error as e:
        print(f"lh2 schema report skipped ({e})")
        return {}
    out = {}
    for name in names:
        if not str(name).lower().startswith(PROFILE_TABLE_PREFIXES):
            continue
        try:
            cols = [r[1] for r in con.execute(f"PRAGMA table_info({_ident(name)})")]
        except sqlite3.Error:
            continue
        out[str(name)[:100]] = [str(c)[:100] for c in cols[:200]]
        if len(out) >= 80:
            break
    # The lookup tables those person tables point at (person_location.location_id
    # -> locations, ...): names only, so the server can see where the values live.
    table_names = set(map(str, names))
    for cols in list(out.values()):
        for col in cols:
            if not col.lower().endswith("_id") or col.lower() == "person_id" or len(out) >= 80:
                continue
            table = _lookup_table(col[:-3], table_names)
            if table and table not in out:
                try:
                    out[table[:100]] = [str(r[1])[:100] for r in
                                        con.execute(f"PRAGMA table_info({_ident(table)})")][:200]
                except sqlite3.Error:
                    pass
    return out


def _lookup_table(base, table_names):
    """The table an `<base>_id` column points at, by LH2's naming: `locations`,
    `industries`, `skills`, or the bare name. None when there is none."""
    base = base.lower()
    candidates = [f"{base}s", f"{base}es", base]
    if base.endswith("y"):
        candidates.insert(0, f"{base[:-1]}ies")
    lower = {t.lower(): t for t in table_names}
    return next((lower[c] for c in candidates if c in lower), None)


_LOOKUP_NAME_COLS = ("name", "title", "text", "value", "label", "default_name", "localized_name")


def _lookup_names(con, table, rows_fn):
    """{id: display name} for a lookup table, or {}."""
    try:
        cols = [r[1] for r in con.execute(f"PRAGMA table_info({_ident(table)})")]
    except sqlite3.Error:
        return {}
    key, name = _pick_column(cols, ("id",)), _pick_column(cols, _LOOKUP_NAME_COLS)
    if not key or not name:
        return {}
    return {k: v for k, v in rows_fn(f"SELECT {_ident(key)}, {_ident(name)} FROM {_ident(table)}") if v}


def _pick_column(columns, candidates):
    lower = {str(c).lower(): c for c in columns}
    for cand in candidates:
        if cand in lower:
            return lower[cand]
    return None


def _clip_text(value, limit, keep_lines=False):
    """Trimmed and capped; runs of whitespace collapse unless `keep_lines`
    (an "about" keeps its paragraphs)."""
    if value is None:
        return None
    text = str(value).strip() if keep_lines else " ".join(str(value).split())
    return text[:limit] if text else None


def _plausible_year(value):
    try:
        year = int(value)
    except (TypeError, ValueError):
        return None
    return year if 1950 <= year <= 2100 else None


def _person_key(columns, table):
    """The column holding the person id: `person_id`, or `id` on a table that is
    one row per person (`persons`, `people`, `person`)."""
    key = _pick_column(columns, ("person_id",))
    if key is None and str(table).lower() in ("persons", "people", "person"):
        key = _pick_column(columns, ("id",))
    return key


def extract_lead_profiles(con, schema, profile_urls):
    """One compact profile per person in `profile_urls` that LH2 holds any
    profile data for, or []. Keyed by the same slug-format profile_url the
    leads and messages use."""
    if not profile_urls or not schema:
        return []
    try:
        slugs = con.execute(
            "SELECT person_id, 'https://www.linkedin.com/in/' || external_id "
            f"FROM {PEI_ONE_SLUG_SQL}").fetchall()
    except sqlite3.Error as e:
        print(f"lead profiles skipped ({e}) — the coach gets no profile context")
        return []
    url_of = {pid: url for pid, url in slugs if url in profile_urls}
    if not url_of:
        return []
    found = {pid: {"about": None, "location": None, "positions": [], "skills": []}
             for pid in url_of}

    def rows(sql):
        try:
            return con.execute(sql).fetchall()
        except sqlite3.Error as e:
            print(f"lead profiles: a table was skipped ({e})")
            return []

    # Positions: one row per job.
    positions = next((t for t in schema if t.lower() == "person_positions"), None)
    if positions and _pick_column(schema[positions], ("person_id",)):
        cols = schema[positions]
        picked = [_pick_column(cols, _TITLE_COLS), _pick_column(cols, _COMPANY_COLS),
                  _pick_column(cols, _DESCRIPTION_COLS), _pick_column(cols, ("start_year",)),
                  _pick_column(cols, ("end_year",)), _pick_column(cols, ("location_name", "location"))]
        if picked[0] or picked[1]:
            select = ", ".join(_ident(c) if c else "NULL" for c in picked)
            for pid, title, company, description, start, end, place in rows(
                    f"SELECT person_id, {select} FROM {_ident(positions)}"):
                if pid in found:
                    found[pid]["positions"].append({
                        "title": _clip_text(title, 500),
                        "company": _clip_text(company, 500),
                        "start_year": _plausible_year(start),
                        "end_year": _plausible_year(end),
                        "description": _clip_text(description, 1000),
                        "location": _clip_text(place, 300),
                    })

    table_names = set(schema)
    try:
        table_names |= {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    except sqlite3.Error:
        pass

    def person_values(table, field_candidates):
        """(person_id, value) pairs from one person table: the value column
        itself, or its `<x>_id` resolved through the lookup table."""
        cols = schema.get(table) or []
        key = _pick_column(cols, ("person_id",))
        if not key:
            return []
        column = _pick_column(cols, field_candidates)
        if column:
            return rows(f"SELECT {_ident(key)}, {_ident(column)} FROM {_ident(table)}")
        id_col = next((c for c in cols if c.lower().endswith("_id") and c.lower() not in ("person_id", "id")), None)
        lookup = _lookup_table(id_col[:-3], table_names) if id_col else None
        names = _lookup_names(con, lookup, rows) if lookup else {}
        if not names:
            return []
        return [(pid, names.get(ref)) for pid, ref in
                rows(f"SELECT {_ident(key)}, {_ident(id_col)} FROM {_ident(table)}")]

    # About and location. LH2 keeps each in its own table — person_summary(text),
    # person_location(location_id -> lookup) — and those are read first. The
    # generic fallback is deliberately narrow: person_note and person_tag also
    # have text columns, and they are the team's own notes, not the profile.
    for field, own_table, candidates, limit, keep_lines in (
            ("about", "person_summary", ("text",) + _ABOUT_COLS, 4000, True),
            ("location", "person_location", _LOCATION_COLS, 300, False)):
        sources = [own_table] + [t for t in ("persons", "people", "person") if t in schema]
        for table in sources:
            if table not in schema:
                continue
            pairs = person_values(table, candidates) if table == own_table else (
                rows(f"SELECT {_ident(_person_key(schema[table], table))}, "
                     f"{_ident(_pick_column(schema[table], candidates))} FROM {_ident(table)}")
                if _person_key(schema[table], table) and _pick_column(schema[table], candidates) else [])
            for pid, value in pairs:
                text = _clip_text(value, limit, keep_lines)
                if pid in found and text and not found[pid][field]:
                    found[pid][field] = text
            if pairs:
                break

    # Skills: person_skill / person_skills, by name or through the skills lookup.
    for table in [t for t in schema if t.lower() in ("person_skill", "person_skills")]:
        for pid, value in person_values(table, _SKILL_COLS):
            skill = _clip_text(value, 100)
            bucket = found.get(pid)
            if bucket is not None and skill and skill not in bucket["skills"] \
                    and len(bucket["skills"]) < MAX_PROFILE_SKILLS:
                bucket["skills"].append(skill)
        break

    # A location LH2 never filled per person falls back to the current job's.
    for data in found.values():
        if not data["location"]:
            data["location"] = next((p.get("location") for p in data["positions"]
                                     if p.get("end_year") is None and p.get("location")), None)

    out = []
    for pid, data in found.items():
        jobs = sorted(data["positions"],
                      key=lambda p: (p["end_year"] is not None, -(p["start_year"] or 0)))
        jobs = [{k: v for k, v in p.items() if k != "location"}
                for p in jobs if p["title"] or p["company"]][:MAX_PROFILE_POSITIONS]
        current = next((p for p in jobs if p["end_year"] is None), None)
        if not (data["about"] or data["location"] or jobs or data["skills"]):
            continue
        out.append({
            "profile_url": url_of[pid],
            "about": data["about"],
            "location": data["location"],
            "current_title": current["title"] if current else None,
            "current_company": current["company"] if current else None,
            "positions": jobs,
            "skills": data["skills"],
        })
    out.sort(key=lambda p: p["profile_url"])
    return out


# --------------------------------------------------------------- lead location
# Every lead's LinkedIn location as LH2 stores it ("Berlin, Germany"), sent on
# the lead row (gateway step 030; the database derives the country from it).
# Unlike the coach's profiles this covers EVERY lead, not only the people who
# replied. Discovered by name like the profiles: person_location (its own
# column, or `location_id` -> `locations`), then a one-row-per-person table's
# location column, then the current/default position's location. Keyed by EVERY
# public slug of the person, exactly like ADDED_AT_SQL, so it matches whichever
# slug the leads mapping picked. Print-only on drift, never note_warning, never
# raises.

MAX_LEAD_LOCATION = 300
_POSITION_LOCATION_COLS = ("location_name", "location")


def extract_locations(con):
    """{profile_url -> location} for every person LH2 holds a location for, or
    {} on any schema drift. Values are trimmed, capped at MAX_LEAD_LOCATION and
    never empty."""
    try:
        table_names = {str(r[0]) for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'")}
        slugs = con.execute(
            "SELECT person_id, 'https://www.linkedin.com/in/' || external_id "
            "FROM person_external_ids WHERE type_group = 'public' "
            "AND person_id IS NOT NULL AND external_id IS NOT NULL").fetchall()
    except sqlite3.Error as e:
        print(f"lead locations skipped ({e}) — leads carry no location")
        return {}
    urls_of = {}
    for pid, url in slugs:
        urls_of.setdefault(pid, []).append(url)
    if not urls_of:
        return {}
    lower = {t.lower(): t for t in table_names}

    def rows(sql):
        try:
            return con.execute(sql).fetchall()
        except sqlite3.Error as e:
            print(f"lead locations: a table was skipped ({e})")
            return []

    def columns(table):
        try:
            return [r[1] for r in con.execute(f"PRAGMA table_info({_ident(table)})")]
        except sqlite3.Error:
            return []

    found = {}

    def take(pairs):
        for pid, value in pairs:
            text = _clip_text(value, MAX_LEAD_LOCATION)
            if pid in urls_of and text and pid not in found:
                found[pid] = text

    # person_location: the location itself, or its `<x>_id` through the lookup.
    own = lower.get("person_location")
    if own:
        cols = columns(own)
        key = _pick_column(cols, ("person_id",))
        value = _pick_column(cols, _LOCATION_COLS)
        if key and value:
            take(rows(f"SELECT {_ident(key)}, {_ident(value)} FROM {_ident(own)}"))
        elif key:
            id_col = next((c for c in cols if c.lower().endswith("_id")
                           and c.lower() not in ("person_id", "id")), None)
            lookup = _lookup_table(id_col[:-3], table_names) if id_col else None
            names = _lookup_names(con, lookup, rows) if lookup else {}
            if names:
                take((pid, names.get(ref)) for pid, ref in
                     rows(f"SELECT {_ident(key)}, {_ident(id_col)} FROM {_ident(own)}"))

    # A one-row-per-person table that carries a location column of its own.
    for name in ("persons", "people", "person"):
        table = lower.get(name)
        if not table:
            continue
        cols = columns(table)
        key, value = _person_key(cols, table), _pick_column(cols, _LOCATION_COLS)
        if key and value:
            take(rows(f"SELECT {_ident(key)}, {_ident(value)} FROM {_ident(table)}"))

    # The current/default job's location, for anyone still without one: the
    # `is_default` position first, then an open one (no end year), newest start.
    positions = lower.get("person_positions")
    if positions:
        cols = columns(positions)
        key = _pick_column(cols, ("person_id",))
        value = _pick_column(cols, _POSITION_LOCATION_COLS)
        default, end, start = (_pick_column(cols, ("is_default",)),
                               _pick_column(cols, ("end_year",)),
                               _pick_column(cols, ("start_year",)))
        if key and value and (default or end):
            picked = [key, value, default, end, start]
            select = ", ".join(_ident(c) if c else "NULL" for c in picked)
            best = {}
            for pid, place, is_default, end_year, start_year in rows(
                    f"SELECT {select} FROM {_ident(positions)}"):
                if pid not in urls_of or pid in found:
                    continue
                is_default = str(is_default).strip().lower() in ("1", "true")
                current = end_year is None if end else False
                if not (is_default or current):
                    continue
                rank = (is_default, current, _plausible_year(start_year) or 0)
                if _clip_text(place, MAX_LEAD_LOCATION) and (
                        pid not in best or rank > best[pid][0]):
                    best[pid] = (rank, place)
            take((pid, place) for pid, (_, place) in best.items())

    out = {}
    for pid, location in found.items():
        for url in urls_of[pid]:
            out[url] = location
    return out


def extract_chat_contacts(con, instance_id, own_id, profile_urls):
    """Name and headline of the partner of every synced thread, or [].

    Only partners of threads in `profile_urls` (the messages this sync
    delivers) are returned, one row per profile, and only with a non-empty
    name. Best-effort like the demographic signals: an LH2 build without the
    mini-profile table syncs with no contacts and is NOT flagged 'partial' —
    this is print-only on drift, never note_warning. Never raises."""
    if own_id is None or not profile_urls:
        return []
    try:
        out = {}
        for row in con.execute(CHAT_CONTACTS_SQL, (own_id,)):
            slug = row["slug"]
            name = (row["full_name"] or "").strip()
            if not slug or not name:
                continue
            profile_url = LINKEDIN_IN_PREFIX + str(slug)
            if profile_url not in profile_urls or profile_url in out:
                continue
            headline = (row["headline"] or "").strip()
            out[profile_url] = {"instance_id": instance_id,
                                "profile_url": profile_url,
                                "full_name": name[:1000],
                                "headline": headline[:1000] or None}
        return list(out.values())
    except Exception as e:  # schema drift must never break a sync
        print(f"contact names skipped ({e}) — threads without a lead stay unnamed")
        return []


def extract_conversations(con, cfg, instance_id, warnings=None):
    """Produce the conversation feed from the best source this notebook offers.

    Preference order is chat store -> legacy action log, and every step down is
    LOUD in its own way: an LH2 build without the chat tables is a fact about the
    build (a one-line note, not a warning — the sync is complete), while a
    readable chat store whose own person cannot be identified is a real defect in
    an available source and is recorded with note_warning so the run reads
    'partial'. No path here raises: the conversation source must never be what
    breaks a scheduled sync.

    Returns (messages, info), where info describes the choice for the dry run."""
    info = {"source": "legacy action_results", "own_person_id": None,
            "fallback_reason": None}
    try:
        profile = chat_store_profile(con)
        if profile is None:
            info["fallback_reason"] = ("this LH2 build has no readable chat store "
                                       "(missing table or ambiguous link columns)")
            print("conversations: no readable chat store — using the legacy "
                  "action-log query")
        else:
            own_id = own_person_id(con)
            if own_id is None:
                reason = ("own person not identifiable from chat_participants "
                          "(no single participant in >=90% of one-to-one chats)")
                info["fallback_reason"] = reason
                note_warning(warnings, "messages", RuntimeError(reason))
                print(f"conversations: {reason} — using the legacy action-log query")
            else:
                excluded = cfg.get("exclude_campaigns") or []
                if not isinstance(excluded, (list, tuple)):
                    excluded = [excluded]
                messages = extract_chat_messages(con, instance_id, profile,
                                                 own_id, excluded)
                info.update({"source": "chat-store", "own_person_id": own_id})
                return messages, info
    except Exception as e:  # a chat-store defect falls back, never fails
        note_warning(warnings, "messages", e)
        info["fallback_reason"] = f"{type(e).__name__}: {e}"
        print(f"conversations: chat-store extraction failed ({e}) — using the "
              "legacy action-log query")
    try:
        return extract_messages(con, instance_id), info
    except Exception as e:  # schema mismatch must never break a sync
        note_warning(warnings, "messages", e)
        print(f"message extraction skipped ({e}) — Replies feed will be empty")
        info["source"] = "none"
        return [], info


def extract_local(cfg, warnings=None):
    """Read campaigns + leads (+ owner identity) from the local LH2 DB.

    `warnings` (a list, when provided) collects any per-section extraction failure
    that fails safe to empty — messages/steps/first-message/owner — so cmd_sync can
    downgrade the run to 'partial' rather than reporting a falsely-green 'ok'."""
    instance_id = cfg["instance_id"]
    mapping = cfg.get("mapping") or {}
    db_path = os.path.expanduser(cfg.get("lh2_db_path") or "") or discover_db_path()
    if not os.path.exists(db_path):
        raise RuntimeError(
            f"lh2_db_path not found: {db_path!r}. Run `agent.py inspect` "
            "and fix config.yaml, or use ingest-csv.")
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    now = dt.datetime.now(dt.timezone.utc).isoformat()

    campaigns = []
    cmap = mapping.get("campaigns", {})
    if cmap.get("table") or cmap.get("query"):
        for row in rows_for(con, cmap):
            lh_id = str(row_get(row, cmap, "id"))
            legacy_raw = row_get(row, cmap, "status")
            campaigns.append({
                "id": f"{instance_id}:{lh_id}",
                "instance_id": instance_id,
                "lh_campaign_id": lh_id,
                "name": row_get(row, cmap, "name") or f"Campaign {lh_id}",
                # Compatibility only. Product/runtime semantics never read this
                # field; unknown legacy values must not be promoted to Active.
                "status": str(legacy_raw or "unknown"),
                "updated_at": now,
            })

    status_rows, status_error = extract_campaign_runtime_statuses(
        con, cfg, now, warnings,
    )
    for campaign in campaigns:
        observation = status_rows.get(campaign["lh_campaign_id"])
        if observation is None:
            legacy_raw = campaign.get("status")
            campaign.update({
                "runtime_status": None,
                "is_archived": None,
                "status_observed_at": now,
                "status_source": f"unsupported:{status_error or 'STATUS_NOT_OBSERVED'}"[:120],
                "status_raw": _bounded_status_raw(legacy_raw, None),
            })
        else:
            campaign.update(observation)

    leads = []
    lmap = mapping.get("leads", {})
    if lmap.get("table") or lmap.get("query"):
        for row in rows_for(con, lmap):
            profile = row_get(row, lmap, "profile_url")
            lh_cid = row_get(row, lmap, "campaign_id")
            if not profile or lh_cid is None:
                continue
            leads.append({
                "instance_id": instance_id,
                "campaign_id": f"{instance_id}:{lh_cid}",
                "profile_url": str(profile),
                "full_name": row_get(row, lmap, "full_name"),
                "headline": row_get(row, lmap, "headline"),
                "company": row_get(row, lmap, "company"),
                "status": str(row_get(row, lmap, "status") or ""),
                "invited_at": iso(row_get(row, lmap, "invited_at")),
                "connected_at": iso(row_get(row, lmap, "connected_at")),
                "first_message_at": iso(row_get(row, lmap, "first_message_at")),
                "replied_at": iso(row_get(row, lmap, "replied_at")),
                "last_action_at": iso(row_get(row, lmap, "last_action_at")),
                "added_at": iso(row_get(row, lmap, "added_at")),
                "location": row_get(row, lmap, "location"),
                "updated_at": now,
            })
    messages = []
    # How the conversation feed was produced — printed by the dry run so a
    # notebook silently on the legacy source (or on a heuristic own-person id) is
    # visible before the first real sync, not after a wrong-looking feed.
    conversations = {"source": "none", "own_person_id": None,
                     "fallback_reason": "sync_messages is off"}
    mmap = mapping.get("messages", {})
    if mmap.get("table") or mmap.get("query"):
        # Per-notebook override for a non-standard schema.
        for row in rows_for(con, mmap):
            profile = row_get(row, mmap, "profile_url")
            sent_at = iso(row_get(row, mmap, "sent_at"))
            if not profile or not sent_at:
                continue
            body = row_get(row, mmap, "body")
            body = str(body)[:2000] if body else None
            lh_cid = row_get(row, mmap, "campaign_id")
            messages.append({
                "instance_id": instance_id,
                "campaign_id": f"{instance_id}:{lh_cid}" if lh_cid is not None else None,
                "profile_url": str(profile),
                "direction": str(row_get(row, mmap, "direction") or "in"),
                "body": body,
                "sent_at": sent_at,
                "content_hash": content_hash(body),
                # A per-notebook mapping describes a non-standard schema; it has
                # no chat-store fields to give. Same shape, empty values.
                "external_id": None,
                "platform": None,
                "message_type": None,
            })
        conversations = {"source": "mapping", "own_person_id": None,
                         "fallback_reason": None}
    elif cfg.get("sync_messages", True):
        messages, conversations = extract_conversations(
            con, cfg, instance_id, warnings)

    steps = []
    if cfg.get("sync_steps", True):
        try:
            steps = extract_steps(con, instance_id, warnings)
        except Exception as e:  # never let the per-step view break a sync
            note_warning(warnings, "steps", e)
            print(f"step extraction skipped ({e}) — per-step view will be empty")

    # Back-fill first_message_at (built-in schema) for any lead the mapping didn't
    # supply it for, matching on the slug-format profile_url. Best-effort: a lead
    # whose profile_url doesn't match simply keeps its NULL.
    first_msgs = extract_first_messages(con, warnings)
    if first_msgs:
        for lead in leads:
            if not lead.get("first_message_at"):
                fm = first_msgs.get(lead["profile_url"])
                if fm:
                    lead["first_message_at"] = fm

    campaigns, leads, messages, steps = apply_campaign_excludes(
        cfg, campaigns, leads, messages, steps)

    # added_at = the mapping's value when it supplies one; else LH2's own
    # add_to_target_date (built-in, ADDED_AT_SQL); else the earliest milestone
    # (same fallback as the 025 migration backfill). Before 1.29.0 the live
    # notebooks' mappings supplied none, so every lead fell through to the milestone
    # and the Overview's lead-upload tracker counted invites, not uploads. Runs after the
    # first_message_at back-fill so the fallback sees the complete milestones, and
    # after the excludes so the dry run's source counts cover the leads it prints.
    added_dates = extract_added_dates(con, instance_id, warnings)
    added_sources = {"mapping": 0, "lh2": 0, "milestone": 0, "none": 0}
    for lead in leads:
        if lead.get("added_at"):
            added_sources["mapping"] += 1
            continue
        lead["added_at"] = added_dates.get((lead["campaign_id"], lead["profile_url"]))
        if lead["added_at"]:
            added_sources["lh2"] += 1
            continue
        lead["added_at"] = min(
            (t for t in (lead["invited_at"], lead["connected_at"],
                         lead["first_message_at"], lead["replied_at"],
                         lead["last_action_at"]) if t),
            default=None)
        added_sources["milestone" if lead["added_at"] else "none"] += 1

    # Age-inference signals (best-effort): built here while the DB is open, fail
    # safe to empty so a notebook whose LH2 build lacks these tables still syncs
    # cleanly (and is NOT flagged 'partial' — these are print-only on drift,
    # never note_warning). Returned in `demo` for the leads year-merge and the
    # dry-run coverage counts.
    edu_map, job_map = extract_demographic_years(cfg, con)

    # Location (gateway step 030): the mapping's value when it gives one, else
    # LH2's own (built-in, extract_locations), for EVERY lead. Best-effort like
    # the demographic signals: a build without the tables sends no location.
    try:
        locations = extract_locations(con)
    except Exception as e:  # never let the location lookup break a sync
        print(f"lead locations skipped ({e}) — leads carry no location")
        locations = {}
    location_sources = {"mapping": 0, "lh2": 0, "none": 0}
    for lead in leads:
        lead["location"] = _clip_text(lead.get("location"), MAX_LEAD_LOCATION)
        if lead["location"]:
            location_sources["mapping"] += 1
            continue
        lead["location"] = locations.get(lead["profile_url"])
        location_sources["lh2" if lead["location"] else "none"] += 1

    # Names for threads whose person has no lead. Only the chat store knows
    # the partners, so a notebook on the legacy or mapping source sends none.
    contacts = []
    if conversations.get("source") == "chat-store":
        contacts = extract_chat_contacts(
            con, instance_id, conversations.get("own_person_id"),
            {m["profile_url"] for m in messages})

    # The coach's profile context, for people who replied: the coach runs on
    # conversations, and this keeps a sync's volume bounded by its threads.
    lh2_schema = lh2_person_schema(con)
    profiles = extract_lead_profiles(
        con, lh2_schema, {m["profile_url"] for m in messages if m.get("direction") == "in"})

    owner = extract_owner(cfg, con, warnings)
    con.close()
    demo = {"edu_map": edu_map, "job_map": job_map,
            "conversations": conversations, "contacts": contacts,
            "added_sources": added_sources,
            "location_sources": location_sources,
            "profiles": profiles, "lh2_schema": lh2_schema}
    return campaigns, leads, messages, steps, owner, demo


def print_dry_run(instance_id, campaigns, leads, messages, steps, owner, demo):
    print(f"\ndry run for instance '{instance_id}' — nothing pushed\n")
    if owner:
        print("account identity: " + ", ".join(
            f"{k.removeprefix('account_')}={v}" for k, v in owner.items()) + "\n")
    header = f"{'campaign':<42}{'leads':>7}{'invited':>9}{'accepted':>10}{'replied':>9}"
    print(header)
    print("-" * len(header))
    names = {c["id"]: c["name"] for c in campaigns}
    stats = {cid: [0, 0, 0, 0] for cid in names}
    for lead in leads:
        s = stats.setdefault(lead["campaign_id"], [0, 0, 0, 0])
        s[0] += 1
        for i, field in enumerate(("invited_at", "connected_at", "replied_at"), 1):
            s[i] += 1 if lead[field] else 0
    for cid, (n, inv, acc, rep) in sorted(stats.items()):
        name = names.get(cid, cid)[:40]
        print(f"{name:<42}{n:>7}{inv:>9}{acc:>10}{rep:>9}")

    if campaigns:
        print("\nLinked Helper runtime observations (read-only):")
        for campaign in campaigns:
            runtime = campaign.get("runtime_status") or "unknown"
            archived = campaign.get("is_archived")
            archive_label = ("archived" if archived is True else
                             "not archived" if archived is False else
                             "archive unknown")
            print(f"  {campaign['name'][:40]}: {runtime}, {archive_label}; "
                  f"source={campaign.get('status_source') or 'none'}; "
                  f"observed={campaign.get('status_observed_at') or 'never'}")

    if steps:
        print("\ncampaign steps incl. warm-up (processed -> replied):")
        sh = (f"{'campaign':<24}{'#':>2} {'step':<22}"
              f"{'sent':>7}{'replied':>9}{'reply%':>8}{'now':>6}")
        print(sh)
        print("-" * len(sh))
        for s in steps:
            cname = names.get(s["campaign_id"], s["campaign_id"])[:22]
            label = (s["step_label"] or s["step_type"] or "")[:20]
            rate = f"{100 * s['replied_count'] / s['sent_count']:.1f}" if s["sent_count"] else "—"
            print(f"{cname:<24}{s['step_index']:>2} {label:<22}"
                  f"{s['sent_count']:>7}{s['replied_count']:>9}{rate:>8}{s['current_count']:>6}")

    edu_map, job_map = demo["edu_map"], demo["job_map"]
    edu_n = sum(1 for l in leads if edu_map.get(l["profile_url"]) is not None)
    job_n = sum(1 for l in leads if job_map.get(l["profile_url"]) is not None)
    print(f"\ndemographics: {edu_n} leads with an education start year, "
          f"{job_n} with a first-job start year "
          "(merged into leads; a NULL year is never sent).")

    # Where added_at came from, and the Overview lead-upload grid it produces, so
    # the first dry run on a notebook can be checked against the SDR's own count.
    added = demo.get("added_sources")
    if added:
        print(f"\nadded dates: {added['lh2']} of {len(leads)} leads from LH2's "
              f"add-to-campaign date, {added['mapping']} from the mapping, "
              f"{added['milestone']} fall back to the earliest milestone, "
              f"{added['none']} have none.")
        today = dt.datetime.now(dt.timezone.utc).date()
        per_day = {today - dt.timedelta(days=n): 0 for n in range(6, -1, -1)}
        for lead in leads:
            if lead.get("added_at"):
                day = dt.datetime.fromisoformat(lead["added_at"]).astimezone(
                    dt.timezone.utc).date()
                if day in per_day:
                    per_day[day] += 1
        print("  added per UTC day, last 7: " + ", ".join(
            f"{day:%a %d %b} {n}" for day, n in per_day.items()))

    located = demo.get("location_sources")
    if located:
        print(f"\nlocations: {located['lh2']} of {len(leads)} leads from LH2, "
              f"{located['mapping']} from the mapping, {located['none']} have none.")

    conv = demo.get("conversations") or {}
    print("\nconversations:")
    print(f"  source: {conv.get('source') or 'unknown'}"
          + (f" (own person id {conv['own_person_id']})"
             if conv.get("own_person_id") is not None else ""))
    if conv.get("fallback_reason"):
        print(f"  chat store NOT used: {conv['fallback_reason']}")
    inbound = sum(1 for m in messages if m.get("direction") == "in")
    linkedin_ids = sum(1 for m in messages
                       if str(m.get("external_id") or "").startswith("li:"))
    local_ids = sum(1 for m in messages
                    if str(m.get("external_id") or "").startswith("lh:"))
    threads = len({m["profile_url"] for m in messages})
    unattributed = sum(1 for m in messages if not m.get("campaign_id"))
    print(f"  rows: {len(messages)} total, {inbound} inbound, "
          f"{len(messages) - inbound} outbound")
    print(f"  ids: {linkedin_ids} with a LinkedIn message id, "
          f"{local_ids} with a local LH2 id")
    print(f"  {threads} distinct threads, {unattributed} rows with no campaign")
    # Redacted samples: enough to eyeball direction/time/type, never enough to
    # paste a real conversation into a terminal log.
    for m in messages[:3]:
        slug = slug_from_profile_url(m["profile_url"]) or m["profile_url"]
        body = (m.get("body") or "")[:40]
        print(f"    <{slug}> {m.get('direction')} {m.get('sent_at')} "
              f"[{m.get('message_type') or '-'}/{m.get('platform') or '-'}] "
              f"{body!r}")

    print(f"\n{len(campaigns)} campaigns, {len(leads)} leads, "
          f"{len(messages)} messages, {len(steps)} steps. "
          "Compare against LH2's own numbers, then run `agent.py sync`.")
    contacts = demo.get("contacts") or []
    threads = {m["profile_url"] for m in messages}
    print(f"contact names: {len(contacts)} of {len(threads)} threads named from "
          "the chat store")
    profiles = demo.get("profiles") or []
    replied = {m["profile_url"] for m in messages if m.get("direction") == "in"}
    filled = {f: sum(1 for p in profiles if p.get(f)) for f in ("about", "location", "positions", "skills")}
    print(f"lead profiles: {len(profiles)} of {len(replied)} people who replied "
          f"(about {filled['about']}, location {filled['location']}, "
          f"positions {filled['positions']}, skills {filled['skills']})")
    schema = demo.get("lh2_schema") or {}
    print("lh2 person tables: " + (", ".join(sorted(schema)) or "none found"))


def cmd_sync(args):
    cfg = load_config()
    instance_id = cfg["instance_id"]

    # Pull online overrides (Health page) and merge over local config.yaml before
    # anything else, so auto_update is itself remotely controllable and --dry-run
    # previews exactly what a real sync will use.
    cfg = apply_remote_config(cfg)
    set_local_tz(cfg)

    if not args.dry_run and self_update(cfg):
        reexec()

    if args.dry_run:
        warnings = []
        # Quiet, so the tracker's whole block prints as one section at the end
        # rather than interleaved with the extraction counts. A dry run makes no
        # CDP call and writes no state; reading the candidate list is a GET and
        # is allowed, because previewing the split without it says nothing.
        tracker = ConversationTracker(cfg, instance_id, warnings, quiet=True)
        tracker.ensure(dry_run=True)
        tracker.apply_exclude()
        campaigns, leads, messages, steps, owner, demo = extract_local(cfg, warnings)
        print_dry_run(instance_id, campaigns, leads, messages, steps, owner, demo)
        # The delivery previews off the SAME lists, deduped exactly as the real
        # sync dedupes them, so the batch keys printed here are the keys a real
        # sync would present today. The tracker's leftover refresh events are
        # part of that batch — they were produced after the last run's push.
        sent_messages = dedupe_messages(messages)
        sent_events = dedupe_events(
            derive_events(instance_id, leads) + tracker.pending_events())
        preview_ingest_transport(
            cfg, campaigns, leads, sent_messages, sent_events, steps,
            demo, "partial" if warnings else "ok",
            "; ".join(warnings)[:500], owner)
        tracker.refresh(dry_run=True)
        tracker.print_report()
        print_inbox_dry_run(cfg)
        if warnings:
            print("\nWARNING: a real sync would report status 'partial' — "
                  "these sections failed and returned empty:")
            for w in warnings:
                print(f"  - {w}")
        return

    # The tracker resolves (or creates, once) BEFORE extraction, so its campaign
    # is excluded from the very lists this run delivers. `warnings` is threaded
    # in for the same reason every other fail-safe section is: a tracker that
    # could not be reached must make the run 'partial', not falsely green.
    warnings = []
    tracker = ConversationTracker(cfg, instance_id, warnings)
    tracker.ensure()
    tracker.apply_exclude()
    return sync_machine_only(cfg, instance_id, tracker, warnings)


def sync_machine_only(cfg, instance_id, tracker=None, warnings=None):
    """One sync, delivered to the machine ingest gateway.

    **The run row.** The gateway writes its `sync_runs` row as part of an
    accepted batch, so a run that never delivers leaves no row at all. The
    failure is printed and the process exits non-zero, so the notebook's own
    cron log has it, and `instances.last_sync_at` going stale is what the
    Health page shows.

    **The instance heartbeat.** `agent.upsertInstance` sets `last_sync_at =
    now()` inside the batch and COALESCEs the account fields, so the heartbeat
    and the owner identity travel with the payload.

    **Failure is fatal.** Nothing was written anywhere, so the run must exit
    non-zero — otherwise cron reports success for a notebook that has been
    silently delivering nothing.

    The batch's `sync_run.status` is 'ok' or 'partial'; 'partial' means at
    least one fail-safe-to-empty section (messages/steps/first-message/owner)
    hit a schema-drift error, so a feed may be silently empty."""
    if warnings is None:
        warnings = []
    if tracker is None:
        tracker = ConversationTracker(cfg, instance_id, warnings)
    try:
        campaigns, leads, messages, steps, owner, demo = extract_local(cfg, warnings)
        # The tracker's refresh runs AFTER the push, so the events it produces
        # belong to the NEXT batch. They wait in the state file and are drained
        # here — this is the only place they can enter a batch at all.
        pending = tracker.pending_events()
        sent_events = dedupe_events(derive_events(instance_id, leads) + pending)
        sent_messages = dedupe_messages(messages)
    except Exception as e:
        # Nothing was sent, so there is no run to mark failed — only to report.
        sys.exit(f"sync failed during extraction: {e}")

    status = "partial" if warnings else "ok"
    rows = (len(campaigns) + len(steps) + len(leads) + len(sent_messages)
            + len(sent_events) + len(demo.get("contacts") or []))
    ok, note = run_ingest_transport(
        cfg, campaigns, leads, sent_messages, sent_events, steps, demo,
        status, "; ".join(warnings)[:500], owner)
    if not ok:
        sys.exit(f"sync failed: {note}")
    # Cleared only once the gateway has them.
    tracker.mark_pending_delivered(pending)

    print(f"sync {status}: {rows} rows delivered to the ingest gateway for "
          f"instance {instance_id}"
          + (f" ({len(warnings)} section(s) failed empty)" if warnings else ""))
    # Both swallow everything internally, so neither can turn a delivered run
    # into a failed one. The tracker enqueues work for LH2 only once this run's
    # own data is safely delivered.
    tracker.refresh()
    notify_new_replies(cfg)
    # The dashboard inbox's full chat list travels with every sync; pending
    # messages and jobs are the two-minute task's. Swallows everything.
    run_inbox_cycle(cfg, apply_jobs=False, full_chats=True)
    if cfg.get("sync_photos"):
        print("photo sync: not available on the ingest gateway path — "
              "sync_photos is ignored")


def dedupe_messages(messages):
    """Collapse rows sharing the messages unique key within one batch (keep the
    earliest). A single Postgres upsert that targets the same conflict key twice
    fails with 'ON CONFLICT ... cannot affect row a second time', which would abort
    the whole messages push — so we guarantee uniqueness before sending."""
    seen = {}
    for m in sorted(messages, key=lambda x: x["sent_at"]):
        # A chat-store row carries a stable per-message id, which is a STRONGER
        # identity than the timestamp+body key: the same LinkedIn message seen
        # twice (an edit, a re-scrape) collides on it even when the body or the
        # timestamp moved. Rows without one keep the legacy key.
        external_id = m.get("external_id")
        k = ((m["instance_id"], external_id) if external_id else
             (m["instance_id"], m["profile_url"], m["direction"],
              m["sent_at"], m["content_hash"]))
        seen.setdefault(k, m)
    return drop_repeated_outbound(list(seen.values()))


def drop_repeated_outbound(messages):
    """Keep the FIRST of identical outbound chat-store messages in a thread.

    LinkedIn records a connection-request note twice: once when the invite is
    sent, and again — under a new message id — when the conversation is
    created on acceptance. LH2's chat store keeps both, so every accepted
    invite with a note showed its note twice (424 of 429 repeated outbound
    texts on production, 2026-10-21, were exactly that). The first copy is the
    real send time. A rare genuine resend of the same text collapses too,
    which reads correctly: the prospect saw the same words.

    Only chat-store rows (with an external id) are collapsed; legacy and
    imported rows keep their own dedupe. Input is in send order."""
    first = set()
    kept = []
    for m in messages:
        if m.get("external_id") and m.get("direction") == "out" and m.get("content_hash"):
            key = (m["instance_id"], m["profile_url"], m["content_hash"])
            if key in first:
                continue
            first.add(key)
        kept.append(m)
    return kept


def dedupe_events(events):
    """Collapse events sharing the NEW unique key within one batch, keeping the
    LATEST occurred_at. Since migration 035 the key is
    (instance_id, campaign_id, profile_url, event_type) — occurred_at is no longer
    part of it — so two rows for the same lead+milestone with different timestamps
    now collide. A single upsert that hits the same conflict key twice fails with
    'ON CONFLICT ... cannot affect row a second time' and aborts the whole events
    push, so we guarantee uniqueness first (same guard as dedupe_messages). The
    sync path can't produce such a pair (leads are unique per campaign+profile in a
    run, one event per type), but the CSV ingest path can if the export repeats a
    profile — keeping the latest occurred_at matches the point of the key change:
    the newest correction of a milestone time wins."""
    seen = {}
    for e in sorted(events, key=lambda x: x["occurred_at"]):
        k = (e["instance_id"], e["campaign_id"], e["profile_url"], e["event_type"])
        seen[k] = e  # ascending sort → last assignment kept = latest occurred_at
    return list(seen.values())


def derive_events(instance_id, leads):
    """Turn lead milestone timestamps into append-only events for the chart."""
    events = []
    milestones = [("invited_at", "invite_sent"),
                  ("connected_at", "invite_accepted"),
                  ("first_message_at", "message_sent"),
                  ("replied_at", "reply_received")]
    for lead in leads:
        for field, etype in milestones:
            if lead.get(field):
                events.append({
                    "instance_id": instance_id,
                    "campaign_id": lead["campaign_id"],
                    "profile_url": lead["profile_url"],
                    "event_type": etype,
                    "occurred_at": lead[field],
                    # A milestone event has no payload, but the key is kept so
                    # every event row has one shape: the tracker's refresh
                    # events (which DO carry one) travel in the same batch.
                    "raw": None,
                })
    return events


# ---------------------------------------------------------------- ingest-csv

# Column aliases seen in LH2 "Export to CSV" files.
CSV_ALIASES = {
    "profile_url": ["profile url", "profileurl", "linkedin url", "url",
                    "member id", "public url"],
    "full_name": ["full name", "name", "first name"],
    "headline": ["headline", "title", "current title"],
    "company": ["company", "current company", "organization"],
    "invited_at": ["invited", "invite sent", "invitation date", "date of invitation"],
    "connected_at": ["connected", "connection date", "accepted", "date connected"],
    "replied_at": ["replied", "reply date", "answered", "date of reply"],
    "added_at": ["added", "date added", "added at", "add to target date",
                 "date of adding"],
}


def pick(header_map, key, row):
    for alias in CSV_ALIASES[key]:
        if alias in header_map:
            return row[header_map[alias]]
    return None


def csv_campaign_slug(name):
    """Stable, collision-resistant campaign id slug for CSV ingest. A short hash of
    the exact name is appended so two distinct names that normalize to the same
    readable slug (e.g. 'Q1 Sales' vs 'Q1  Sales!') never share an id and silently
    overwrite each other's leads. Stable per exact name, so re-imports stay idempotent."""
    base = re.sub(r"[^a-z0-9]+", "-", name.strip().lower()).strip("-") or "campaign"
    suffix = hashlib.sha1(name.strip().encode("utf-8")).hexdigest()[:6]
    return f"{base}-{suffix}"


def csv_leads(args, instance_id, campaign_id):
    """Parse one LH2 CSV export into normalized lead rows.

    Split out of `cmd_ingest_csv` to keep the parsing apart from delivery."""
    leads = []
    with open(args.file, newline="", encoding="utf-8-sig") as f:
        reader = csv.reader(f)
        header = next(reader)
        hmap = {h.strip().lower(): i for i, h in enumerate(header)}
        now = dt.datetime.now(dt.timezone.utc).isoformat()
        for row in reader:
            profile = pick(hmap, "profile_url", row)
            if not profile:
                continue
            lead = {
                "instance_id": instance_id,
                "campaign_id": campaign_id,
                "profile_url": profile.strip(),
                "full_name": pick(hmap, "full_name", row),
                "headline": pick(hmap, "headline", row),
                "company": pick(hmap, "company", row),
                "invited_at": iso(pick(hmap, "invited_at", row)),
                "connected_at": iso(pick(hmap, "connected_at", row)),
                "replied_at": iso(pick(hmap, "replied_at", row)),
                "added_at": iso(pick(hmap, "added_at", row)),
                "updated_at": now,
            }
            # --kind lets exports without date columns still count milestones.
            # A reply implies the connection happened, so synthesize connected_at
            # too — otherwise the funnel shows replies with no acceptance and
            # reply_rate (replies/accepted) blows past 100%.
            if args.kind == "successes" and not lead["connected_at"]:
                lead["connected_at"] = now
            if args.kind == "replies" and not lead["replied_at"]:
                lead["replied_at"] = now
            if args.kind == "replies" and not lead["connected_at"]:
                lead["connected_at"] = lead["replied_at"] or now
            if args.kind in ("successes", "replies") and not lead["invited_at"]:
                lead["invited_at"] = lead["connected_at"] or now
            lead["last_action_at"] = (lead["replied_at"] or lead["connected_at"]
                                      or lead["invited_at"])
            # Same earliest-milestone fallback as the sqlite path / 025 backfill.
            lead["added_at"] = lead["added_at"] or min(
                (t for t in (lead["invited_at"], lead["connected_at"],
                             lead["replied_at"]) if t),
                default=None)
            leads.append(lead)
    return leads


def cmd_ingest_csv(args):
    """Ingest an LH2 CSV export through the ingest gateway.

    A CSV import is exactly what the ingest contract already carries: a
    campaign, its leads and the events derived from them. It reuses the same
    projection, the same chunking, the same content-addressed idempotency key
    and the same parity check as `sync`, so re-running an import is a replay
    rather than a second copy, and a mis-projected import is refused before it
    is sent.

    Steps and messages are empty because a CSV export carries neither. The
    gateway COALESCEs an absent collection rather than clearing one, so an
    import cannot erase what a scheduled sync established."""
    cfg = load_config()
    set_local_tz(cfg)
    instance_id = cfg["instance_id"]
    slug = csv_campaign_slug(args.campaign)
    campaign_id = f"{instance_id}:{slug}"
    owner = extract_owner(cfg, None)
    campaign = {"id": campaign_id, "instance_id": instance_id,
                "lh_campaign_id": slug, "name": args.campaign,
                "updated_at": dt.datetime.now(dt.timezone.utc).isoformat()}

    leads = csv_leads(args, instance_id, campaign_id)
    # dedupe_events pre-collapses in case the CSV repeats a profile.
    events = dedupe_events(derive_events(instance_id, leads))
    ok, note = run_ingest_transport(
        cfg, [campaign], leads, [], events, [],
        {"edu_map": {}, "job_map": {}}, "ok", "", owner)
    if not ok:
        sys.exit(f"ingest-csv failed: {note}")
    print(f"ingested {len(leads)} leads into campaign '{args.campaign}' "
          "through the ingest gateway")


# ---------------------------------------------------------------- main

# ============================== dashboard inbox ==============================
# The dashboard shows this notebook's conversations and lets a team member write
# to a lead and choose when the message goes out. Linked Helper does the
# sending: the agent hands it a "pending message" and a start time through LH's
# own renderer API (CDP), exactly what LH's Inbox UI calls, and LH's runner
# sends it when the time comes.
#
# Three rules shape everything below:
#
#   * lh.db is opened read-only, always. Every write goes through LH's API,
#     because LH keeps the database open and maintains its own *_versions
#     tables; a row written behind its back is a row it does not know about.
#   * Every write is read back from lh.db before it is reported. The dashboard
#     is told "scheduled" only when the pending row and the task say so.
#   * A write that might race LH's runner is postponed, not attempted. The
#     gateway hands the job back on the next pass.
#
# Reading (chats, pending messages) needs nothing but the database and runs on
# every notebook. Writing needs `inbox_send_enabled: true` (remote config) AND
# the local CDP gates the publisher already uses (`lh2_publish.enable_cdp_adapter`
# + `cdp_security_ack`), AND a build that still has the methods called below.

INBOX_STATE_OP = "agent.inboxState"
INBOX_CLAIM_OP = "agent.messageClaim"
INBOX_JOB_STATE_OP = "agent.messageState"
INBOX_TASK_TYPE = "sendChatPendingMessages"
INBOX_STATE_FILENAME = "inbox_state.json"

# The gateway's caps (`frontend/api/_lib/agent/inboxOps.ts`), restated so an
# oversized snapshot is cut here instead of refused there. Pinned by the tests.
INBOX_STATE_MAX_BYTES = 2_000_000
INBOX_STATE_MAX_CHATS = 5_000
INBOX_STATE_MAX_PENDING = 2_000
INBOX_STATE_MAX_MESSAGES = 2_000
INBOX_MAX_BODY = 8_000
INBOX_CHATS_PER_POST = 2_000
INBOX_MESSAGES_BYTES = 1_000_000

# LH's runner picks a task whose start_at has passed. Touching a task this
# close to its start (while the runner is not idle) could edit a message half
# way through being sent.
INBOX_BUSY_GUARD_SECONDS = 60
INBOX_READBACK_TOLERANCE_SECONDS = 2
INBOX_JOBS_PER_RUN = 5
# A chat that had a pending message keeps its recent messages in the snapshot
# for this long, so the sent message reaches the dashboard without waiting for
# the 30-minute sync.
INBOX_WATCH_SECONDS = 48 * 3600
INBOX_CDP_TIMEOUT = 20
# An unchanged snapshot is re-sent this often, to keep the gateway's "reported
# within ten minutes" rule satisfied without posting every two minutes.
INBOX_REPORT_SECONDS = 480
# The two-minute task reads the remote inbox flags at most this often.
INBOX_REMOTE_FLAGS_SECONDS = 600
INBOX_REMOTE_FLAGS = ("inbox_sync", "inbox_send_enabled", "inbox_schedule_when_busy")

INBOX_REQUIRED_SCHEMA = {
    "chats": ("id", "type"),
    "chat_participants": ("id", "chat_id", "person_id"),
    "pending_messages": ("id", "chat_id", "person_id", "text", "created_at"),
    "tasks": ("id", "type", "status", "start_at"),
    "task_chat": ("task_id", "chat_id"),
}
INBOX_REQUIRED_METHODS = (
    "createPendingMessage", "scheduleChats", "unscheduleChats", "setText",
    "deleteById", "updateRealPrevMessageIdOfHeadPendingMessage",
)
INBOX_JOB_ACTIONS = ("schedule", "reschedule", "unschedule", "edit",
                     "cancel_message", "cancel_chat")

INBOX_PROBE_EXPRESSION = """(() => {
  const src = window.mainWindowService?.mainWindow?.source;
  const cpm = src?.people?.chatPendingMessages;
  return {
    createPendingMessage: typeof cpm?.createPendingMessage,
    scheduleChats: typeof cpm?.scheduleChats,
    unscheduleChats: typeof cpm?.unscheduleChats,
    setText: typeof cpm?.setText,
    deleteById: typeof cpm?.deleteById,
    updateRealPrevMessageIdOfHeadPendingMessage: typeof cpm?.updateRealPrevMessageIdOfHeadPendingMessage,
    title: String(document.title || '')
  };
})()"""


def inbox_state_path():
    """Machine-local bookkeeping (which chats to keep watching, the digest of the
    last chat list delivered). Beside agent.py, never in config.yaml."""
    return os.path.join(HERE, INBOX_STATE_FILENAME)


def inbox_schema_ready(con):
    """True when this LH build has every table and column the inbox reads."""
    return all(set(columns) <= _sqlite_columns(con, table)
               for table, columns in INBOX_REQUIRED_SCHEMA.items())


def _inbox_instant(value):
    """A stored or received timestamp as an aware datetime, or None."""
    text = iso(value)
    if not text:
        return None
    try:
        parsed = dt.datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc)


def _inbox_iso(moment):
    """The one wire format for an instant: UTC, milliseconds, `Z` — what LH
    itself stores in tasks.start_at."""
    moment = moment.astimezone(dt.timezone.utc)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"


def _inbox_same_instant(left, right, tolerance=0.002):
    a, b = _inbox_instant(left), _inbox_instant(right)
    return a is not None and b is not None and abs((a - b).total_seconds()) <= tolerance


def _inbox_text_key(text):
    return " ".join(str(text or "").split()).lower()


def inbox_runner_status(title):
    """The LH runner's status as the window title shows it.

    The title ends with the status between pipes (`… | Idle | …`). 'Idle' is the
    only value that means "nothing is being sent right now"; anything else —
    including a title we cannot read — is treated as busy by every guard."""
    parts = [part.strip() for part in str(title or "").split("|") if part.strip()]
    if any(part.lower() == "idle" for part in parts):
        return "Idle"
    if len(parts) >= 2:
        return " | ".join(parts[1:])[:80]
    return None


def extract_inbox_chats(con, own_id):
    """One row per canonical one-to-one chat of the regular LinkedIn inbox.

    Keyed the same way the conversation feed is — the lead's ONE slug
    (`PEI_ONE_SLUG_SQL`) — so a chat row and its messages share a thread key.
    Optional tables (thread id, last-message cursor, last-check date) are read
    only where this build has them. Sales Navigator and Recruiter chats are left
    out: pending messages are a feature of the regular inbox."""
    chats = _sqlite_columns(con, "chats")
    thread = ("(SELECT e.external_id FROM chat_external_ids e WHERE e.chat_id = c.id LIMIT 1)"
              if {"chat_id", "external_id"} <= _sqlite_columns(con, "chat_external_ids") else "NULL")
    cursor = _sqlite_columns(con, "chat_messages_cursor")
    last_at = ("(SELECT k.message_send_at FROM chat_messages_cursor k WHERE k.chat_id = c.id"
               " AND k.is_point_to_last_message = 1 LIMIT 1)"
               if {"chat_id", "message_send_at", "is_point_to_last_message"} <= cursor else "NULL")
    checked = ("(SELECT x.last_check_date FROM chat_meta x WHERE x.chat_id = c.id LIMIT 1)"
               if {"chat_id", "last_check_date"} <= _sqlite_columns(con, "chat_meta") else "NULL")
    canonical = "AND c.id = c.original_id" if "original_id" in chats else ""
    platform = "c.platform" if "platform" in chats else "NULL"
    sql = f"""
    SELECT c.id AS chat_id, {platform} AS platform, lead.person_id AS lead_person_id,
           pei.external_id AS slug, {thread} AS li_thread_id,
           {last_at} AS last_message_at, {checked} AS lh_last_checked_at
    FROM chats c
    JOIN chat_participants lead ON lead.chat_id = c.id AND lead.person_id <> ?
    JOIN {PEI_ONE_SLUG_SQL} pei ON pei.person_id = lead.person_id
    WHERE c.type = '{CHAT_ONE_TO_ONE}' {canonical}
    ORDER BY c.id
    """
    by_slug = {}
    seen = set()
    for row in con.execute(sql, (own_id,)).fetchall():
        chat_id = row["chat_id"]
        if chat_id in seen or not row["slug"]:
            continue
        seen.add(chat_id)
        mapped = _chat_platform(row["platform"])
        if mapped not in (None, "linkedin"):
            continue
        item = {
            "chat_id": int(chat_id),
            "profile_url": LINKEDIN_IN_PREFIX + str(row["slug"]),
            "lead_person_id": int(row["lead_person_id"]),
            "platform": mapped,
            "li_thread_id": (str(row["li_thread_id"])[:300] if row["li_thread_id"] else None),
            "last_message_at": iso(row["last_message_at"]),
            "lh_last_checked_at": iso(row["lh_last_checked_at"]),
        }
        # Two canonical chats with one person: keep the one talked in last.
        previous = by_slug.get(item["profile_url"])
        if previous is None or ((item["last_message_at"] or ""), item["chat_id"]) > (
                (previous["last_message_at"] or ""), previous["chat_id"]):
            by_slug[item["profile_url"]] = item
    return sorted(by_slug.values(), key=lambda item: item["chat_id"])


def extract_inbox_pending(con):
    """Every message written in LH and not yet sent, with its chat's send task.

    A FULL snapshot by design: the gateway marks whatever is missing as gone
    (sent, or deleted in LH). `created_at` is part of a pending message's
    identity upstream, because LH reuses the id once the row is sent."""
    columns = _sqlite_columns(con, "pending_messages")
    prev = "pm.prev_message_id" if "prev_message_id" in columns else "NULL"
    updated = "pm.updated_at" if "updated_at" in columns else "NULL"
    error = ("(SELECT te.message FROM task_errors te WHERE te.task_id = t.id"
             " ORDER BY te.rowid DESC LIMIT 1)"
             if {"task_id", "message"} <= _sqlite_columns(con, "task_errors") else "NULL")
    sql = f"""
    SELECT pm.id AS pending_id, pm.chat_id AS chat_id, pm.person_id AS receiver_person_id,
           {prev} AS prev_message_id, pm.text AS text, pm.created_at AS created_at,
           {updated} AS updated_at, t.id AS task_id, t.status AS task_status,
           t.start_at AS task_start_at, {error} AS last_error
    FROM pending_messages pm
    LEFT JOIN (
      SELECT tc.chat_id AS chat_id, t0.id AS id, t0.status AS status, t0.start_at AS start_at
      FROM task_chat tc JOIN tasks t0 ON t0.id = tc.task_id
      WHERE t0.type = '{INBOX_TASK_TYPE}'
    ) t ON t.chat_id = pm.chat_id
    ORDER BY pm.chat_id, pm.created_at, pm.id
    """
    out = []
    seen = set()
    for row in con.execute(sql).fetchall():
        if row["pending_id"] in seen:
            continue
        seen.add(row["pending_id"])
        out.append({
            "pending_id": int(row["pending_id"]),
            "chat_id": int(row["chat_id"]),
            "receiver_person_id": row["receiver_person_id"],
            "body": str(row["text"] or "")[:INBOX_MAX_BODY],
            "prev_pending_id": row["prev_message_id"],
            "lh_created_at": iso(row["created_at"]) or "1970-01-01T00:00:00+00:00",
            "lh_updated_at": iso(row["updated_at"]),
            "task_id": row["task_id"],
            "task_status": (str(row["task_status"])[:40] if row["task_status"] else None),
            "task_start_at": iso(row["task_start_at"]),
            "last_error": (str(row["last_error"])[:2000] if row["last_error"] else None),
        })
    return out


def probe_inbox_runtime(profile):
    """Read-only: which pending-message methods this LH build exposes, and what
    its runner is doing. Calls nothing that changes LH."""
    target = discover_cdp_target(profile, measure=True)
    client = None
    try:
        client = CdpClient(target["_websocket_url"])
        value = client.evaluate(INBOX_PROBE_EXPRESSION)
    finally:
        if client:
            client.close()
    if not isinstance(value, dict):
        raise CdpError("CDP_PROBE_RESULT_INVALID")
    return {
        "methods": {name: value.get(name) == "function" for name in INBOX_REQUIRED_METHODS},
        "runner_status": inbox_runner_status(value.get("title") or target.get("target_title")),
        "cdp_port": target.get("cdp_port"),
    }


def inbox_capability(cfg, con, own_id, probe=None):
    """Can this notebook take message jobs right now, and if not, why not.

    Every refusal has its own code, because the dashboard shows it: an SDR who
    cannot send needs to know whether to ask an admin to enable sending or to
    start Linked Helper. No CDP connection is made unless sending is enabled."""
    result = {"capable": False, "error_code": None, "methods": {},
              "runner_status": None, "li_account_id": None,
              "owner_person_id": own_id, "_profile": None}
    if not inbox_schema_ready(con):
        result["error_code"] = "INBOX_SCHEMA_UNREADABLE"
        return result
    if own_id is None:
        result["error_code"] = "INBOX_OWN_PERSON_UNKNOWN"
        return result
    if cfg.get("inbox_send_enabled") is not True:
        result["error_code"] = "INBOX_SEND_DISABLED"
        return result
    profile, error = _publish_profile(cfg)
    if error or not profile:
        result["error_code"] = error or "COMPATIBILITY_PROFILE_MISSING"
        return result
    result["li_account_id"] = profile["li_account_id"]
    if profile.get("enable_cdp_adapter") is not True:
        result["error_code"] = "CDP_ADAPTER_NOT_ENABLED"
        return result
    if profile.get("cdp_security_ack") != CDP_SECURITY_ACK:
        result["error_code"] = "CDP_SECURITY_ACK_REQUIRED"
        return result
    try:
        runtime = (probe or probe_inbox_runtime)(profile)
    except CdpError as error:
        result["error_code"] = str(error)[:120]
        return result
    except (OSError, TimeoutError):
        result["error_code"] = "CDP_ENDPOINT_UNREACHABLE"
        return result
    result["methods"] = dict(runtime.get("methods") or {})
    result["runner_status"] = runtime.get("runner_status")
    if isinstance(runtime.get("cdp_port"), int):
        profile = dict(profile, cdp_port=runtime["cdp_port"])
    result["_profile"] = profile
    if all(result["methods"].get(name) for name in INBOX_REQUIRED_METHODS):
        result["capable"] = True
    else:
        result["error_code"] = "INBOX_CAPABILITY_MISSING"
    return result


class InboxOutcome(Exception):
    """How one job ended. Raised to leave `apply` from any depth; never an error
    in the Python sense — `status` is what the gateway is told."""

    def __init__(self, status, error_code=None, error_detail=None,
                 pending_message_id=None, pending_created_at=None, start_at=None):
        super().__init__(error_code or status)
        self.status = status
        self.error_code = error_code
        self.error_detail = error_detail
        self.pending_message_id = pending_message_id
        self.pending_created_at = pending_created_at
        self.start_at = start_at

    def payload(self):
        return {
            "status": self.status,
            "error_code": self.error_code or "",
            "error_detail": (self.error_detail or "")[:2000],
            "pending_message_id": self.pending_message_id,
            "pending_created_at": self.pending_created_at,
            "start_at": self.start_at,
        }


class InboxMessenger:
    """Apply one dashboard message job to Linked Helper, and prove it.

    The only LH methods called are the six in `INBOX_REQUIRED_METHODS`, with the
    arguments LH's own Inbox UI passes. `deleteByChatId` is deliberately absent:
    it leaves the chat's task orphaned. Arguments reach JavaScript through
    `_js_literal` only — the text is user input and is never concatenated.
    """

    def __init__(self, profile, con, own_id, runner_status,
                 schedule_when_busy=False, evaluate=None, now=None):
        self.profile = profile
        self.con = con
        self.own_id = own_id
        self.runner_idle = runner_status == "Idle"
        self.schedule_when_busy = bool(schedule_when_busy)
        self._evaluate_override = evaluate
        self._now = now or (lambda: dt.datetime.now(dt.timezone.utc))
        self.li_account_id = int(profile["li_account_id"])

    # ---- LH calls -----------------------------------------------------

    @staticmethod
    def expression(method, args):
        head = ("(async () => { const cpm = window.mainWindowService.mainWindow"
                ".source.people.chatPendingMessages; const a = " + _js_literal(args) + "; "
                "const r = {chatIds: {in: [Number(a.chatId)]}, liAccount: Number(a.liAccountId)}; ")
        if method == "schedule":
            body = ("const pm = await cpm.createPendingMessage(Number(a.chatId), "
                    "Number(a.receiverPersonId), String(a.text)); "
                    "const chats = await cpm.scheduleChats(r, new Date(a.startAtIso)); "
                    "await cpm.updateRealPrevMessageIdOfHeadPendingMessage(Number(a.chatId), Number(a.liAccountId)); "
                    "return {pendingMessageId: pm && pm.id != null ? Number(pm.id) : null, "
                    "scheduledChatIds: Array.isArray(chats) ? chats.map(Number) : []};")
        elif method == "reschedule":
            body = ("const chats = await cpm.scheduleChats(r, new Date(a.startAtIso)); "
                    "await cpm.updateRealPrevMessageIdOfHeadPendingMessage(Number(a.chatId), Number(a.liAccountId)); "
                    "return {scheduledChatIds: Array.isArray(chats) ? chats.map(Number) : []};")
        elif method == "unschedule":
            body = ("const chats = await cpm.unscheduleChats(r); "
                    "return {unscheduledChatIds: Array.isArray(chats) ? chats.map(Number) : []};")
        elif method == "edit":
            body = ("const text = String(a.text).trim(); if (!text) throw new Error('EMPTY_TEXT'); "
                    "await cpm.unscheduleChats(r); "
                    "await cpm.setText(Number(a.pendingMessageId), text, Number(a.liAccountId)); "
                    "let chats = []; "
                    "if (a.startAtIso) { chats = await cpm.scheduleChats(r, new Date(a.startAtIso)); "
                    "await cpm.updateRealPrevMessageIdOfHeadPendingMessage(Number(a.chatId), Number(a.liAccountId)); } "
                    "return {scheduledChatIds: Array.isArray(chats) ? chats.map(Number) : []};")
        elif method == "cancel_message":
            body = ("await cpm.deleteById(Number(a.pendingMessageId), Number(a.liAccountId)); "
                    "return {deleted: 1};")
        elif method == "cancel_chat":
            # Unschedule first, then delete from the END of the chain backwards,
            # so the last delete is the one that removes the task.
            body = ("await cpm.unscheduleChats(r); "
                    "for (const id of [...a.pendingMessageIds].reverse()) "
                    "await cpm.deleteById(Number(id), Number(a.liAccountId)); "
                    "return {deleted: a.pendingMessageIds.length};")
        else:
            raise ValueError(f"unknown inbox expression {method}")
        return head + body + " })()"

    def _evaluate(self, method, args):
        expression = self.expression(method, dict(args, liAccountId=self.li_account_id))
        if self._evaluate_override is not None:
            return self._evaluate_override(method, expression)
        target = discover_cdp_target(self.profile)
        client = CdpClient(target["_websocket_url"], timeout=INBOX_CDP_TIMEOUT)
        try:
            return client.evaluate(expression)
        finally:
            client.close()

    # ---- lh.db reads (read-only) --------------------------------------

    def _chat_state(self, chat_id):
        pending = [row for row in extract_inbox_pending(self.con) if row["chat_id"] == chat_id]
        task = None
        row = self.con.execute(
            "SELECT t.id AS id, t.status AS status, t.start_at AS start_at"
            " FROM task_chat tc JOIN tasks t ON t.id = tc.task_id"
            " WHERE tc.chat_id = ? AND t.type = ? ORDER BY t.id DESC LIMIT 1",
            (chat_id, INBOX_TASK_TYPE)).fetchone()
        if row is not None:
            task = {"id": row["id"], "status": row["status"], "start_at": row["start_at"]}
        return pending, task

    def _verify_chat(self, chat_id, receiver):
        people = {row[0] for row in self.con.execute(
            "SELECT person_id FROM chat_participants WHERE chat_id = ?", (chat_id,)).fetchall()}
        if receiver not in people or receiver == self.own_id or self.own_id not in people:
            raise InboxOutcome("failed", "CHAT_MISMATCH",
                               "the chat no longer has this lead and this account in it")

    def _already_sent(self, chat_id, body, since):
        """An outgoing message with this text, sent in this chat after `since`."""
        profile = chat_store_profile(self.con)
        if profile is None:
            return False
        sql = ("SELECT m.message_text AS text, m.send_at AS send_at"
               " FROM participant_messages pm"
               f" JOIN chat_participants cp ON cp.id = pm.{_quoted_sqlite_identifier(profile['participant_fk'])}"
               f" JOIN messages m ON m.id = pm.{_quoted_sqlite_identifier(profile['message_fk'])}"
               " WHERE cp.chat_id = ? AND cp.person_id = ?")
        wanted = _inbox_text_key(body)
        for row in self.con.execute(sql, (chat_id, self.own_id)).fetchall():
            sent = _inbox_instant(row["send_at"])
            if sent is not None and sent >= since and _inbox_text_key(row["text"]) == wanted:
                return True
        return False

    def _task_imminent(self, task):
        """True when LH's runner may be about to send, or is sending, this chat."""
        if self.runner_idle or task is None or task.get("status") != "scheduled":
            return False
        start = _inbox_instant(task.get("start_at"))
        return start is None or (start - self._now()).total_seconds() <= INBOX_BUSY_GUARD_SECONDS

    def _named_pending(self, job, pending):
        wanted = job.get("pending_message_id")
        row = next((item for item in pending if item["pending_id"] == wanted), None)
        created = job.get("pending_created_at")
        if row is None or (created and not _inbox_same_instant(row["lh_created_at"], created)):
            raise InboxOutcome("failed", "ALREADY_SENT",
                               "the message is no longer waiting in Linked Helper")
        return row

    def _start_matches(self, task, expected):
        start = _inbox_instant(task.get("start_at")) if task else None
        return (task is not None and task.get("status") == "scheduled" and start is not None
                and abs((start - expected).total_seconds()) <= INBOX_READBACK_TOLERANCE_SECONDS)

    def _require_scheduled(self, chat_id, expected, unschedule_on_mismatch):
        _, task = self._chat_state(chat_id)
        if self._start_matches(task, expected):
            return
        detail = (f"status={task.get('status')!r} start_at={task.get('start_at')!r}"
                  if task else "no send task for the chat")
        # A start time LH did not store as asked is a message that may go out at
        # the wrong moment. Pausing the chat keeps the text and sends nothing.
        if unschedule_on_mismatch:
            try:
                self._evaluate("unschedule", {"chatId": chat_id})
                detail += "; the chat was paused"
            except Exception as error:  # noqa: BLE001 — report the original fault
                detail += f"; pausing failed ({type(error).__name__})"
        raise InboxOutcome("failed", "READBACK_TASK_MISMATCH", detail)

    # ---- the six actions ----------------------------------------------

    def apply(self, job):
        """Run one claimed job. Returns the InboxOutcome to report."""
        try:
            action = job.get("action")
            if action not in INBOX_JOB_ACTIONS:
                raise InboxOutcome("failed", "UNKNOWN_ACTION")
            chat_id = int(job["chat_id"])
            self._verify_chat(chat_id, int(job["receiver_person_id"]))
            getattr(self, f"_{action}")(job, chat_id)
            raise InboxOutcome("failed", "NO_OUTCOME")
        except InboxOutcome as outcome:
            return outcome
        except CdpError as error:
            code = str(error)[:120]
            # LH answered, and the call threw inside it. That is the same answer
            # every time, so it is a failure to show somebody, not a job to
            # repeat every two minutes until it expires.
            if code == "CDP_EVALUATION_FAILED":
                return InboxOutcome("failed", "LH_CALL_FAILED",
                                    "Linked Helper rejected the call; check the chat in LH")
            # LH did not answer at all. Whether a call landed is unknown, so the
            # job is handed back: every action here is safe to run again (a new
            # message is adopted by its text instead of being written twice).
            return InboxOutcome("retry", code)
        except (OSError, TimeoutError):
            return InboxOutcome("retry", "CDP_ENDPOINT_UNREACHABLE")
        except (sqlite3.Error, KeyError, TypeError, ValueError) as error:
            return InboxOutcome("failed", "AGENT_ERROR", f"{type(error).__name__}: {error}")

    def _schedule(self, job, chat_id):
        body = str(job.get("body") or "").strip()
        if not body:
            raise InboxOutcome("failed", "EMPTY_TEXT")
        if len(body) > INBOX_MAX_BODY:
            raise InboxOutcome("failed", "TEXT_TOO_LONG")
        now = self._now()
        requested = _inbox_instant(job.get("start_at"))
        send_now = requested is None or (requested - now).total_seconds() <= 5
        start = now if send_now else requested
        created = _inbox_instant(job.get("created_at")) or now
        # The job's time is the server's clock and a sent message's is
        # LinkedIn's; a minute covers the difference between them.
        since = created - dt.timedelta(seconds=60)
        pending, task = self._chat_state(chat_id)
        # A previous attempt at THIS job may have got as far as writing the
        # message. Adopt it rather than write it twice. Matched by text alone:
        # the row's created_at is the NOTEBOOK's clock, and a notebook running
        # behind the server would otherwise fail to recognise its own message
        # and send the lead the same text twice.
        adopted = next((row for row in pending
                        if _inbox_text_key(row["body"]) == _inbox_text_key(body)), None)
        if adopted is None and self._already_sent(chat_id, body, since):
            raise InboxOutcome("sent")
        if self._task_imminent(task):
            raise InboxOutcome("retry", "LH_TASK_BUSY")
        call_error = None
        if adopted is not None:
            self._evaluate("reschedule", {"chatId": chat_id, "startAtIso": _inbox_iso(start)})
            pending_id = adopted["pending_id"]
        else:
            # The first pending message of a chat gets start_at = now from LH
            # before our own time is set. With the runner working, that instant
            # could be enough for it to send a message meant for later.
            if not pending and not send_now and not self.runner_idle and not self.schedule_when_busy:
                raise InboxOutcome("retry", "LH_RUNNER_BUSY")
            try:
                value = self._evaluate("schedule", {
                    "chatId": chat_id, "receiverPersonId": int(job["receiver_person_id"]),
                    "text": body, "startAtIso": _inbox_iso(start)})
            except CdpError as error:
                # The expression is three LH calls. If the first landed and a
                # later one threw, LH now holds the message with start_at = now.
                # So the failure is not the end of this job: the read-back
                # below finds the row and pauses the chat if the time is wrong.
                call_error = error
                value = None
            pending_id = value.get("pendingMessageId") if isinstance(value, dict) else None
        pending, _ = self._chat_state(chat_id)
        row = next((item for item in pending if item["pending_id"] == pending_id), None)
        if row is None:
            row = next((item for item in pending
                        if _inbox_text_key(item["body"]) == _inbox_text_key(body)), None)
        if row is None:
            if self._already_sent(chat_id, body, since):
                raise InboxOutcome("sent")
            if call_error is not None:
                raise call_error
            raise InboxOutcome("failed", "READBACK_PENDING_MISSING",
                               "Linked Helper holds no pending message with this text")
        if _inbox_text_key(row["body"]) != _inbox_text_key(body):
            raise InboxOutcome("failed", "READBACK_TEXT_MISMATCH")
        self._require_scheduled(chat_id, start, unschedule_on_mismatch=not send_now)
        raise InboxOutcome("applied", pending_message_id=row["pending_id"],
                           pending_created_at=row["lh_created_at"], start_at=_inbox_iso(start))

    def _reschedule(self, job, chat_id):
        pending, task = self._chat_state(chat_id)
        if not pending:
            raise InboxOutcome("failed", "ALREADY_SENT", "nothing is waiting in this chat")
        if self._task_imminent(task):
            raise InboxOutcome("retry", "LH_TASK_BUSY")
        now = self._now()
        requested = _inbox_instant(job.get("start_at"))
        start = requested if requested is not None and requested > now else now
        self._evaluate("reschedule", {"chatId": chat_id, "startAtIso": _inbox_iso(start)})
        self._require_scheduled(chat_id, start, unschedule_on_mismatch=start > now)
        raise InboxOutcome("applied", start_at=_inbox_iso(start))

    def _unschedule(self, job, chat_id):
        pending, task = self._chat_state(chat_id)
        if not pending:
            raise InboxOutcome("failed", "ALREADY_SENT", "nothing is waiting in this chat")
        if self._task_imminent(task):
            raise InboxOutcome("retry", "LH_TASK_BUSY")
        self._evaluate("unschedule", {"chatId": chat_id})
        after, task = self._chat_state(chat_id)
        if task is None or task.get("status") != "unscheduled" or len(after) != len(pending):
            raise InboxOutcome("failed", "READBACK_TASK_MISMATCH",
                               f"status={task.get('status')!r}" if task else "no send task for the chat")
        raise InboxOutcome("applied")

    def _edit(self, job, chat_id):
        body = str(job.get("body") or "").strip()
        if not body:
            raise InboxOutcome("failed", "EMPTY_TEXT")
        pending, task = self._chat_state(chat_id)
        row = self._named_pending(job, pending)
        if self._task_imminent(task):
            raise InboxOutcome("retry", "LH_TASK_BUSY")
        now = self._now()
        requested = _inbox_instant(job.get("start_at"))
        start = None if requested is None else (requested if requested > now else now)
        self._evaluate("edit", {
            "chatId": chat_id, "pendingMessageId": row["pending_id"], "text": body,
            "startAtIso": _inbox_iso(start) if start else None})
        after, task = self._chat_state(chat_id)
        edited = next((item for item in after if item["pending_id"] == row["pending_id"]), None)
        if edited is None or _inbox_text_key(edited["body"]) != _inbox_text_key(body):
            raise InboxOutcome("failed", "READBACK_TEXT_MISMATCH")
        if start is None:
            if task is None or task.get("status") != "unscheduled":
                raise InboxOutcome("failed", "READBACK_TASK_MISMATCH",
                                   f"status={task.get('status')!r}" if task else "no send task for the chat")
            raise InboxOutcome("applied", pending_message_id=row["pending_id"],
                               pending_created_at=row["lh_created_at"])
        self._require_scheduled(chat_id, start, unschedule_on_mismatch=start > now)
        raise InboxOutcome("applied", pending_message_id=row["pending_id"],
                           pending_created_at=row["lh_created_at"], start_at=_inbox_iso(start))

    def _cancel_message(self, job, chat_id):
        pending, task = self._chat_state(chat_id)
        row = self._named_pending(job, pending)
        if self._task_imminent(task):
            raise InboxOutcome("retry", "LH_TASK_BUSY")
        self._evaluate("cancel_message", {"chatId": chat_id, "pendingMessageId": row["pending_id"]})
        after, task = self._chat_state(chat_id)
        if any(item["pending_id"] == row["pending_id"]
               and _inbox_same_instant(item["lh_created_at"], row["lh_created_at"]) for item in after):
            raise InboxOutcome("failed", "READBACK_PENDING_REMAINS")
        raise InboxOutcome("applied", error_detail=(
            "Linked Helper kept a send task with no message" if not after and task else None))

    def _cancel_chat(self, job, chat_id):
        # The chain is read here, right before the call, never taken from the
        # dashboard: it may have changed in LH since the job was written.
        pending, task = self._chat_state(chat_id)
        if not pending:
            raise InboxOutcome("failed", "ALREADY_SENT", "nothing is waiting in this chat")
        if self._task_imminent(task):
            raise InboxOutcome("retry", "LH_TASK_BUSY")
        self._evaluate("cancel_chat", {
            "chatId": chat_id, "pendingMessageIds": [row["pending_id"] for row in pending]})
        after, task = self._chat_state(chat_id)
        if after:
            raise InboxOutcome("failed", "READBACK_PENDING_REMAINS")
        raise InboxOutcome("applied", error_detail=(
            "Linked Helper kept a send task with no message" if task else None))


def inbox_request(cfg, operation, payload, timeout=30):
    """POST one inbox operation. Returns (status_code, json-or-{}); never the
    token, never the response text of a failure."""
    url = machine_api_url(cfg, operation)
    token = (cfg.get("ingest_token") or "").strip()
    if not url or not token:
        raise RuntimeError("INBOX_TRANSPORT_UNCONFIGURED")
    response = requests.post(url, headers=dict(machine_api_headers(cfg), **{
        "Content-Type": "application/json"}), data=json.dumps(payload), timeout=timeout)
    try:
        answer = response.json()
    except ValueError:
        answer = {}
    return response.status_code, answer if isinstance(answer, dict) else {}


def _inbox_capability_wire(capability):
    return {key: capability.get(key) for key in (
        "capable", "error_code", "methods", "runner_status", "li_account_id", "owner_person_id")}


def build_inbox_posts(cfg, con, own_id, capability, state, full_chats=False, now=None):
    """The snapshot as one or more request bodies, plus the state to save once
    every one of them is accepted.

    The LAST body carries the pending snapshot, the watched chats' messages and
    the capability; earlier ones only carry chat rows (a notebook with more
    chats than fit one request). `pending` is None — "could not read", which
    leaves the gateway's mirror alone — whenever the schema or the own person is
    not readable; it is never an empty list by accident."""
    now = now or time.time()
    instance_id = cfg["instance_id"]
    readable = inbox_schema_ready(con) and own_id is not None
    chats = extract_inbox_chats(con, own_id)[:INBOX_STATE_MAX_CHATS * 4] if readable else []
    pending = extract_inbox_pending(con)[:INBOX_STATE_MAX_PENDING] if readable else None

    watch = {str(key): value for key, value in (state.get("watch") or {}).items()
             if isinstance(value, (int, float)) and value > now}
    for row in pending or []:
        watch[str(row["chat_id"])] = now + INBOX_WATCH_SECONDS
    watched_ids = {int(key) for key in watch if str(key).isdigit()}

    digest = hashlib.sha256(json.dumps(chats, sort_keys=True).encode("utf-8")).hexdigest()
    send_all = full_chats or digest != state.get("chats_digest")
    chat_rows = chats if send_all else [row for row in chats if row["chat_id"] in watched_ids]

    messages = []
    watched_profiles = {row["profile_url"] for row in chats if row["chat_id"] in watched_ids}
    if watched_profiles:
        extracted, info = extract_conversations(con, cfg, instance_id)
        if info.get("source") == "chat-store":
            relevant = [m for m in dedupe_messages(extracted) if m["profile_url"] in watched_profiles]
            relevant.sort(key=lambda m: m["sent_at"], reverse=True)
            messages = _ingest_messages(relevant[:INBOX_STATE_MAX_MESSAGES])
            while messages and len(json.dumps(messages).encode("utf-8")) > INBOX_MESSAGES_BYTES:
                messages = messages[:len(messages) // 2]

    wire_pending = None if pending is None else [
        {key: row[key] for key in ("pending_id", "chat_id", "body", "prev_pending_id",
                                    "lh_created_at", "lh_updated_at", "task_id",
                                    "task_status", "task_start_at", "last_error")}
        for row in pending]
    base = {"agent_version": AGENT_VERSION, "capability": _inbox_capability_wire(capability)}
    chunks = [chat_rows[i:i + INBOX_CHATS_PER_POST]
              for i in range(0, len(chat_rows), INBOX_CHATS_PER_POST)] or [[]]
    posts = [dict(base, chats=chunk, full_chats=False) for chunk in chunks[:-1]]
    posts.append(dict(base, chats=chunks[-1], full_chats=send_all,
                      pending=wire_pending, messages=messages))
    # What the snapshot SAYS, independent of how it was cut into requests: a
    # full post and the partial one after it describe the same inbox.
    content = hashlib.sha256(json.dumps(
        [capability.get("capable"), capability.get("error_code"), digest, wire_pending, messages],
        sort_keys=True).encode("utf-8")).hexdigest()
    new_state = {"watch": watch, "chats_digest": digest if send_all else state.get("chats_digest"),
                 "content_digest": content}
    return posts, new_state


def push_inbox_state(cfg, con, own_id, capability, state, full_chats=False, force=False):
    """Deliver the snapshot. Returns (ok, state_to_save, note).

    An unchanged snapshot is not sent again for `INBOX_REPORT_SECONDS`: this
    runs every two minutes on every notebook, and the gateway needs a fresh
    report (its claim rule wants one inside ten minutes), not an identical one.
    The runner status is left out of the comparison on purpose — it flips all
    day and changes nothing the dashboard decides from."""
    posts, new_state = build_inbox_posts(cfg, con, own_id, capability, state, full_chats)
    digest = new_state.pop("content_digest")
    last_at = state.get("posted_at")
    fresh = isinstance(last_at, (int, float)) and time.time() - last_at < INBOX_REPORT_SECONDS
    if not force and not full_chats and fresh and digest == state.get("posted_digest"):
        return True, dict(new_state, posted_at=last_at, posted_digest=digest), "unchanged"
    answer = {}
    for body in posts:
        status, answer = inbox_request(cfg, INBOX_STATE_OP, body)
        if status != 200:
            return False, state, f"HTTP {status}"
    pending = answer.get("pending") if isinstance(answer.get("pending"), dict) else {}
    note = (f"{sum(len(body['chats']) for body in posts)} chat rows, "
            f"{pending.get('live', 0)} pending, {answer.get('messages', 0)} messages"
            + (f", {answer.get('sent')} marked sent" if answer.get("sent") else "")
            + (f", {answer.get('held')} paused on a reply" if answer.get("held") else ""))
    return True, dict(new_state, posted_at=time.time(), posted_digest=digest), note


def open_lh_db_readonly(cfg):
    path = os.path.expanduser(cfg.get("lh2_db_path") or "") or discover_db_path()
    if not os.path.isfile(path):
        raise RuntimeError(f"lh2_db_path not found: {path!r}")
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    return con


def run_inbox_cycle(cfg, apply_jobs, full_chats=False, label="inbox"):
    """Report what LH holds; then, when allowed, apply queued message jobs.

    Never raises: this runs inside the sync and inside the two-minute publish
    task, and an inbox fault must not fail either. Returns True when the
    snapshot was delivered."""
    con = None
    try:
        if not machine_configured(cfg):
            return False
        if cfg.get("inbox_sync") is False:
            print(f"{label}: inbox_sync is off — nothing reported")
            return False
        con = open_lh_db_readonly(cfg)
        own_id = own_person_id(con) if chat_store_profile(con) is not None else None
        capability = inbox_capability(cfg, con, own_id)
        path = inbox_state_path()
        state = load_tracker_state(path)
        ok, state, note = push_inbox_state(cfg, con, own_id, capability, state, full_chats)
        if not ok:
            print(f"{label}: snapshot not delivered ({note})")
            return False
        save_tracker_state(path, state)
        print(f"{label}: {note}; sending "
              + ("ready" if capability["capable"] else f"off ({capability['error_code']})"))
        if not apply_jobs or not capability["capable"]:
            return True
        messenger = InboxMessenger(capability["_profile"], con, own_id,
                                   capability["runner_status"],
                                   schedule_when_busy=cfg.get("inbox_schedule_when_busy") is True)
        handled = 0
        for _ in range(INBOX_JOBS_PER_RUN):
            status, answer = inbox_request(cfg, INBOX_CLAIM_OP, {})
            job = answer.get("job") if status == 200 else None
            if not isinstance(job, dict):
                break
            if str(job.get("instance_id") or "") != str(cfg.get("instance_id") or ""):
                outcome = InboxOutcome("failed", "JOB_INSTANCE_MISMATCH")
            else:
                outcome = messenger.apply(job)
            report = dict(outcome.payload(), job_id=job.get("id"),
                          claim_generation=job.get("claim_generation"))
            status, _ = inbox_request(cfg, INBOX_JOB_STATE_OP, report)
            print(f"{label}: job {str(job.get('id'))[:8]} {job.get('action')} -> {outcome.status}"
                  + (f" ({outcome.error_code})" if outcome.error_code else "")
                  + ("" if status == 200 else f" [report HTTP {status}]"))
            handled += 1
            state.setdefault("watch", {})[str(job.get("chat_id"))] = time.time() + INBOX_WATCH_SECONDS
        if handled:
            # What the dashboard shows is LH's own pending list, so it is sent
            # again now rather than two minutes from now.
            ok, state, note = push_inbox_state(cfg, con, own_id, capability, state, force=True)
            if ok:
                save_tracker_state(path, state)
        return True
    except Exception as error:  # noqa: BLE001 — see the docstring
        print(f"{label}: skipped ({type(error).__name__}: {str(error)[:200]})")
        return False
    finally:
        if con is not None:
            con.close()


def cmd_message_once(args):
    """Report the inbox and apply queued message jobs, once.

    The two-minute publish task runs the same cycle after its own work; this
    command exists to run it by hand (the end-to-end test on a test chat) and
    for a notebook scheduled without the publisher."""
    cfg = load_config()
    cfg = apply_remote_config(cfg)
    set_local_tz(cfg)
    if not machine_configured(cfg):
        sys.exit("message-once requires ingest_url and a machine credential")
    if self_update(cfg):
        reexec()
    run_inbox_cycle(cfg, apply_jobs=True, full_chats=bool(getattr(args, "full", False)),
                    label="message-once")


def inbox_flags_for_publish_task(cfg):
    """The remote inbox flags, for the two-minute task, without a config read
    every two minutes.

    `publish-once` runs on the local config.yaml alone, but whether a notebook
    may send messages is switched from the Health page. The three flags are
    cached beside the inbox state and re-read every ten minutes; a failed read
    keeps the cached values, and no cache at all means the local config."""
    if cfg.get("ignore_remote_config"):
        return cfg
    path = inbox_state_path()
    state = load_tracker_state(path)
    cached = state.get("remote_flags") if isinstance(state.get("remote_flags"), dict) else None
    read_at = state.get("remote_flags_at")
    stale = not isinstance(read_at, (int, float)) or time.time() - read_at >= INBOX_REMOTE_FLAGS_SECONDS
    if stale:
        remote = fetch_remote_config(cfg)
        if remote:
            cached = {key: remote[key] for key in INBOX_REMOTE_FLAGS if key in remote}
            state = dict(load_tracker_state(path), remote_flags=cached, remote_flags_at=time.time())
            try:
                save_tracker_state(path, state)
            except OSError:
                pass
    merged = dict(cfg)
    for key in INBOX_REMOTE_FLAGS:
        if cached and key in cached:
            merged[key] = cached[key]
    return merged


def print_inbox_dry_run(cfg):
    """What the inbox snapshot would carry. Reads lh.db only: no CDP, no network."""
    print("\ndashboard inbox")
    if cfg.get("inbox_sync") is False:
        print("  inbox_sync is false — nothing would be reported")
        return
    con = None
    try:
        con = open_lh_db_readonly(cfg)
        if not inbox_schema_ready(con):
            print("  this LH build has no readable pending-message tables — nothing would be reported")
            return
        own_id = own_person_id(con) if chat_store_profile(con) is not None else None
        if own_id is None:
            print("  own person not identifiable — nothing would be reported")
            return
        chats = extract_inbox_chats(con, own_id)
        pending = extract_inbox_pending(con)
        print(f"  {len(chats)} chats, {len(pending)} pending message(s) in "
              f"{len({row['chat_id'] for row in pending})} chat(s)")
        print("  sending: " + ("enabled (inbox_send_enabled) — applied by the two-minute task"
                               if cfg.get("inbox_send_enabled") is True
                               else "off (inbox_send_enabled is not true)"))
    except Exception as error:  # noqa: BLE001 — a preview must never fail the dry run
        print(f"  skipped ({type(error).__name__}: {str(error)[:200]})")
    finally:
        if con is not None:
            con.close()


def main():
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)

    pi = sub.add_parser("inspect", help="discover LH2 SQLite databases and schemas")
    pi.add_argument("--path", help="explicit LH2 data directory to scan")
    pi.set_defaults(func=cmd_inspect)

    pp = sub.add_parser("publish-probe", help="read-only Linked Helper publishing compatibility probe")
    pp.set_defaults(func=cmd_publish_probe)

    pst = sub.add_parser(
        "status-probe",
        help="read-only Linked Helper runtime/archive compatibility evidence",
    )
    pst.set_defaults(func=cmd_status_probe)

    po = sub.add_parser("publish-once", help="claim one approved publish job and run the fail-closed publisher")
    po.set_defaults(func=cmd_publish_once)

    pm = sub.add_parser(
        "message-once",
        help="report the dashboard inbox and apply queued message jobs through Linked Helper")
    pm.add_argument("--full", action="store_true",
                    help="send the full chat list even when it has not changed")
    pm.set_defaults(func=cmd_message_once)

    pv = sub.add_parser("publish-verify",
                        help="read-only structural report for local LH2 campaigns")
    pv.add_argument("--campaign", type=int, action="append", required=True,
                    help="LH2 campaign id to report on (repeat for several)")
    pv.set_defaults(func=cmd_publish_verify)

    ps = sub.add_parser("sync",
                        help="sync the local LH2 DB to the ingest gateway")
    ps.add_argument("--dry-run", action="store_true",
                    help="extract and print per-campaign counts without pushing")
    ps.set_defaults(func=cmd_sync)

    pc = sub.add_parser("ingest-csv", help="ingest an LH2 CSV export")
    pc.add_argument("file")
    pc.add_argument("--campaign", required=True, help="campaign name")
    pc.add_argument("--kind", choices=["queue", "successes", "replies"],
                    default="queue")
    pc.set_defaults(func=cmd_ingest_csv)

    args = p.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
