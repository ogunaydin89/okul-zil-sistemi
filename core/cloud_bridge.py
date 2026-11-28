"""Outbound HTTPS Cloud Bridge connecting Zil v3 to Firebase Firestore (sbay-ybo-pano).

Architecture & Safeguards:
  * 100% Python stdlib (`urllib.request` + `ssl.create_default_context()`):
    - Zero C-extension `.pyd` / `.dll` dependencies (100% Windows Smart App Control safe).
    - Automatically trusts the Windows System Certificate Store (MEB/FATİH TLS compatible).
  * Zero startup sound / Ghost-ring protection:
    - On startup (`_boot_sync = True`), records any existing `cmdId` in `bell_bridge/command`
      without executing it. Starting or restarting Zil v3 NEVER plays a leftover command.
    - Commands carry a strict 25-second TTL (`expiresAt`); stale commands are discarded.
  * Free-tier quota protection (< 10,000 reads/day out of 50,000 free daily quota):
    - 1.0s Turbo polling while the owner has the Pano `🔔 Zil & Anons` tab open
      (`viewerActiveUntil > now_ms`).
    - 4.0s Normal polling during school hours (07:30 - 17:30, Mon - Sat).
    - 30.0s Idle polling at night (17:30 - 07:30) and on Sundays.
"""
import base64
import ctypes
import ctypes.wintypes
import io
import json
import os
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import wave
from collections import deque
from datetime import datetime

from . import store

BRIDGE_CONFIG_PATH = os.path.join(store.DATA, "cloud_bridge.json")
DEFAULT_PROJECT_ID = "sbay-ybo-pano"
DEFAULT_API_KEY = "AIzaSyCDWOK-JqHH3e5a1_JvsiUtV5HU21zcwbc"

NIGHT_START_MINUTES = 19 * 60          # 19:00
NIGHT_END_MINUTES = 7 * 60 + 30        # 07:30
ROUTINE_KEYS = {"student", "teacher", "exit", "anthem_only", "anthem_1min", "anthem_2min"}
ALLOWED_ACTIONS = {"play", "stop", "set_enabled", "set_volumes", "announce"}


def _dpapi_protect(plaintext: str) -> str:
    """Encrypt secret string with Windows DPAPI (CurrentUser); stdlib-only."""
    if os.name != "nt" or not plaintext:
        return ""
    class DATA_BLOB(ctypes.Structure):
        _fields_ = [("cbData", ctypes.wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_byte))]

    raw = plaintext.encode("utf-8")
    in_buf = (ctypes.c_byte * len(raw)).from_buffer_copy(raw)
    in_blob = DATA_BLOB(len(raw), in_buf)
    out_blob = DATA_BLOB()
    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    if not crypt32.CryptProtectData(ctypes.byref(in_blob), None, None, None, None, 0x01, ctypes.byref(out_blob)):
        return ""
    try:
        enc = ctypes.string_at(out_blob.pbData, out_blob.cbData)
        return base64.b64encode(enc).decode("ascii")
    finally:
        kernel32.LocalFree(out_blob.pbData)


def _dpapi_unprotect(b64_cipher: str) -> str:
    """Decrypt Windows DPAPI CurrentUser blob back to UTF-8 string."""
    if os.name != "nt" or not b64_cipher:
        return ""
    class DATA_BLOB(ctypes.Structure):
        _fields_ = [("cbData", ctypes.wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_byte))]

    try:
        raw = base64.b64decode(b64_cipher)
    except Exception:
        return ""
    in_buf = (ctypes.c_byte * len(raw)).from_buffer_copy(raw)
    in_blob = DATA_BLOB(len(raw), in_buf)
    out_blob = DATA_BLOB()
    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    if not crypt32.CryptUnprotectData(ctypes.byref(in_blob), None, None, None, None, 0, ctypes.byref(out_blob)):
        return ""
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData).decode("utf-8")
    finally:
        kernel32.LocalFree(out_blob.pbData)


def _is_night_hours(dt=None):
    now = dt or datetime.now()
    mins = now.hour * 60 + now.minute
    return mins >= NIGHT_START_MINUTES or mins < NIGHT_END_MINUTES


def _valid_announcement_wav(wav_bytes: bytes) -> bool:
    """Validate 16 kHz mono 16-bit PCM WAV up to 16 seconds."""
    if not wav_bytes or len(wav_bytes) < 44 or len(wav_bytes) > 550000:
        return False
    try:
        with wave.open(io.BytesIO(wav_bytes), "rb") as w:
            return (
                w.getcomptype() == "NONE"
                and w.getnchannels() == 1
                and w.getsampwidth() == 2
                and w.getframerate() == 16000
                and 0 < w.getnframes() <= 16000 * 16
            )
    except (wave.Error, EOFError):
        return False


def load_bridge_config():
    try:
        with open(BRIDGE_CONFIG_PATH, encoding="utf-8") as fh:
            cfg = json.load(fh)
            if isinstance(cfg, dict):
                enc_rt = (cfg.get("refresh_token_dpapi") or "").strip()
                plain_rt = (cfg.get("refresh_token") or "").strip()
                if enc_rt and os.name == "nt":
                    dec = _dpapi_unprotect(enc_rt)
                    if dec:
                        cfg["refresh_token"] = dec
                elif plain_rt and os.name == "nt":
                    enc = _dpapi_protect(plain_rt)
                    if enc:
                        cfg["refresh_token_dpapi"] = enc
                        cfg.pop("refresh_token", None)
                        try:
                            store._write_atomic(BRIDGE_CONFIG_PATH, cfg)
                        except OSError:
                            pass
                        cfg["refresh_token"] = plain_rt
                return cfg
    except (OSError, ValueError):
        pass
    return {}


def save_bridge_config(refresh_token, project_id=DEFAULT_PROJECT_ID, api_key=DEFAULT_API_KEY):
    rt = (refresh_token or "").strip()
    cfg = {
        "project_id": (project_id or DEFAULT_PROJECT_ID).strip(),
        "api_key": (api_key or DEFAULT_API_KEY).strip(),
        "updated_at": datetime.now().isoformat(timespec="seconds"),
    }
    enc = _dpapi_protect(rt) if rt else ""
    if enc:
        cfg["refresh_token_dpapi"] = enc
    else:
        cfg["refresh_token"] = rt
    store._write_atomic(BRIDGE_CONFIG_PATH, cfg)
    out = dict(cfg)
    out["refresh_token"] = rt
    return out


def _to_fs_val(v):
    if v is None:
        return {"nullValue": None}
    if isinstance(v, bool):
        return {"booleanValue": v}
    if isinstance(v, int):
        return {"integerValue": str(v)}
    if isinstance(v, float):
        return {"doubleValue": v}
    if isinstance(v, str):
        return {"stringValue": v}
    if isinstance(v, list):
        return {"arrayValue": {"values": [_to_fs_val(x) for x in v]}}
    if isinstance(v, dict):
        return {"mapValue": {"fields": {str(k): _to_fs_val(val) for k, val in v.items()}}}
    return {"stringValue": str(v)}


def _from_fs_val(obj):
    if not isinstance(obj, dict):
        return None
    if "stringValue" in obj:
        return obj["stringValue"]
    if "booleanValue" in obj:
        return bool(obj["booleanValue"])
    if "integerValue" in obj:
        try:
            return int(obj["integerValue"])
        except (ValueError, TypeError):
            return 0
    if "doubleValue" in obj:
        try:
            return float(obj["doubleValue"])
        except (ValueError, TypeError):
            return 0.0
    if "nullValue" in obj:
        return None
    if "mapValue" in obj:
        fields = (obj["mapValue"] or {}).get("fields") or {}
        return {k: _from_fs_val(v) for k, v in fields.items()}
    if "arrayValue" in obj:
        vals = (obj["arrayValue"] or {}).get("values") or []
        return [_from_fs_val(v) for v in vals]
    return None


def _from_fs_doc(doc):
    fields = (doc or {}).get("fields") or {}
    return {k: _from_fs_val(v) for k, v in fields.items()}


class CloudBridge(threading.Thread):
    def __init__(self, engine, scheduler, get_settings, get_schedule, reload_cb):
        super().__init__(daemon=True, name="zil-cloud-bridge")
        self._engine = engine
        self._scheduler = scheduler
        self._get_settings = get_settings
        self._get_schedule = get_schedule
        self._reload_cb = reload_cb
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._ssl_ctx = ssl.create_default_context()

        self._id_token = ""
        self._token_expires_at = 0.0
        self._boot_sync = True
        self._last_cmd_id = ""
        self._last_state_push = 0.0
        self._last_state_hash = ""
        self._em_times = deque(maxlen=8)
        self._announce_times = deque(maxlen=8)
        self.connected = False
        self.last_error = ""
        self.last_poll_iso = None

    def stop(self):
        self._stop.set()
        self._wake.set()

    def wake(self):
        """Force immediate token/config reload and poll."""
        self._id_token = ""
        self._token_expires_at = 0.0
        self._wake.set()

    def status_dict(self):
        cfg = load_bridge_config()
        has_token = bool((cfg.get("refresh_token") or "").strip())
        return {
            "configured": has_token,
            "connected": bool(self.connected and has_token),
            "last_error": self.last_error,
            "last_poll": self.last_poll_iso,
        }

    def _ensure_token(self, cfg):
        now = time.time()
        if self._id_token and now < self._token_expires_at - 120:
            return self._id_token

        refresh_token = (cfg.get("refresh_token") or "").strip()
        api_key = (cfg.get("api_key") or DEFAULT_API_KEY).strip()
        if not refresh_token:
            self.connected = False
            return ""

        url = "https://securetoken.googleapis.com/v1/token?key=" + urllib.parse.quote(api_key)
        body = urllib.parse.urlencode({
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
        }).encode("utf-8")
        req = urllib.request.Request(
            url, data=body,
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=10, context=self._ssl_ctx) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                self._id_token = data.get("id_token", "")
                expires_in = int(data.get("expires_in", 3600))
                self._token_expires_at = now + expires_in
                new_rt = data.get("refresh_token", "")
                if new_rt and new_rt != refresh_token:
                    save_bridge_config(new_rt, cfg.get("project_id"), api_key)
                self.last_error = ""
                return self._id_token
        except Exception as exc:
            self.connected = False
            self.last_error = "Auth token error: %s" % exc
            return ""

    def _doc_url(self, cfg, doc_path):
        project_id = (cfg.get("project_id") or DEFAULT_PROJECT_ID).strip()
        return (
            "https://firestore.googleapis.com/v1/projects/%s/databases/(default)/documents/%s"
            % (urllib.parse.quote(project_id), doc_path)
        )

    def _get_doc(self, cfg, token, doc_path):
        req = urllib.request.Request(
            self._doc_url(cfg, doc_path),
            headers={"Authorization": "Bearer " + token},
            method="GET",
        )
        try:
            with urllib.request.urlopen(req, timeout=10, context=self._ssl_ctx) as resp:
                return _from_fs_doc(json.loads(resp.read().decode("utf-8")))
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return {}
            raise

    def _patch_doc(self, cfg, token, doc_path, fields_dict, mask_fields=None):
        url = self._doc_url(cfg, doc_path)
        if mask_fields:
            qs = "&".join("updateMask.fieldPaths=" + urllib.parse.quote(f) for f in mask_fields)
            url = url + "?" + qs
        payload = {"fields": {k: _to_fs_val(v) for k, v in fields_dict.items()}}
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=body,
            headers={
                "Authorization": "Bearer " + token,
                "Content-Type": "application/json; charset=utf-8",
            },
            method="PATCH",
        )
        with urllib.request.urlopen(req, timeout=12, context=self._ssl_ctx) as resp:
            return resp.status

    def _build_live_state(self, last_result=""):
        now = datetime.now()
        now_ms = int(time.time() * 1000)
        settings = self._get_settings() or {}
        audio_st = self._engine.status() if self._engine else {}
        nxt = self._scheduler.next_event(now) if self._scheduler else None
        return {
            "online": True,
            "lastSeenAt": now_ms,
            "hostTime": now.strftime("%H:%M:%S"),
            "enabled": bool(settings.get("enabled", True)),
            "volumes": settings.get("volumes") or {"bell": 90, "ceremony": 100, "emergency": 100},
            "playing": bool(audio_st.get("playing", False)),
            "playingKey": str(audio_st.get("key") or ""),
            "playingLabel": str(audio_st.get("label") or ""),
            "audioError": str(audio_st.get("audio_error") or ""),
            "nextBellTime": str(nxt.get("time") or "") if nxt else "",
            "nextBellKey": str(nxt.get("key") or "") if nxt else "",
            "lastCmdId": self._last_cmd_id,
            "lastResult": str(last_result or ""),
        }

    def _push_state_if_needed(self, cfg, token, force=False, last_result="", turbo=False):
        st = self._build_live_state(last_result=last_result)
        sig = json.dumps(
            [st["enabled"], st["volumes"], st["playing"], st["playingKey"],
             st["nextBellTime"], st["nextBellKey"], st["lastCmdId"], st["lastResult"]],
            sort_keys=True,
        )
        now = time.time()
        hb_interval = 12.0 if turbo else 45.0
        if not force and sig == self._last_state_hash and (now - self._last_state_push) < hb_interval:
            return
        self._patch_doc(cfg, token, "bell_bridge/state", st)
        self._last_state_hash = sig
        self._last_state_push = now

    def _execute_command(self, cfg, token, cmd_doc):
        cmd_id = str(cmd_doc.get("cmdId") or "").strip()
        if not cmd_id or cmd_id == self._last_cmd_id:
            return None

        now_ms = int(time.time() * 1000)

        # Safeguard 1: Never execute a leftover command sitting in Firestore when Zil v3 starts up
        if self._boot_sync:
            self._last_cmd_id = cmd_id
            return "boot-skipped"

        # Safeguard 2: Strict 25-second TTL so an offline command never rings later
        expires_at = int(cmd_doc.get("expiresAt") or 0)
        created_at = int(cmd_doc.get("createdAt") or 0)
        if (expires_at and now_ms > expires_at) or (created_at and (now_ms - created_at) > 25000):
            self._last_cmd_id = cmd_id
            store.log_event("skipped", "remote", "remote", "expired remote command discarded (%s)" % cmd_id)
            return "expired-skipped"

        self._last_cmd_id = cmd_id
        action = str(cmd_doc.get("action") or "").strip()
        if action not in ALLOWED_ACTIONS:
            return "ignored: " + action
        settings = self._get_settings() or {}
        now_dt = datetime.now()
        is_night = _is_night_hours(now_dt)

        if action == "play":
            key = str(cmd_doc.get("key") or "").strip()
            if key not in store.SOUND_KINDS:
                return "error: unknown key %s" % key
            if is_night and key in ROUTINE_KEYS:
                store.log_event("blocked", "remote", key, "night lock blocked routine bell")
                return "blocked: night lock (19:00-07:30)"
            if key.startswith("em_"):
                if is_night and cmd_doc.get("nightOverride") is not True:
                    store.log_event("blocked", "remote", key, "night emergency requires nightOverride")
                    return "blocked: night lock override required"
                now_mono = time.monotonic()
                while self._em_times and now_mono - self._em_times[0] > 60.0:
                    self._em_times.popleft()
                if len(self._em_times) >= 1:
                    return "blocked: rate limit (em_*)"
                self._em_times.append(now_mono)
            ok, msg = self._engine.play(key, settings, source="pano-remote")
            return "ok: %s (%s)" % (key, msg) if ok else "blocked: %s" % msg

        if action == "stop":
            self._engine.stop_all()
            return "ok: stopped all audio"

        if action == "set_enabled":
            merged = dict(settings)
            merged["enabled"] = bool(cmd_doc.get("enabled", True))
            store.save_settings(merged)
            if self._reload_cb:
                self._reload_cb()
            return "ok: enabled=%s" % merged["enabled"]

        if action == "set_volumes":
            vols = cmd_doc.get("volumes") or {}
            merged = dict(settings)
            cur_vols = dict(merged.get("volumes") or {})
            for k in ("bell", "ceremony", "emergency"):
                if k in vols:
                    cur_vols[k] = store.clamp_volume(vols.get(k), 100)
            merged["volumes"] = cur_vols
            store.save_settings(merged)
            if self._reload_cb:
                self._reload_cb()
            return "ok: volumes updated"

        if action == "announce":
            if is_night and cmd_doc.get("nightOverride") is not True:
                store.log_event("blocked", "remote", "announce", "night announcement requires nightOverride")
                return "blocked: night lock override required"
            now_mono = time.monotonic()
            while self._announce_times and now_mono - self._announce_times[0] > 300.0:
                self._announce_times.popleft()
            if len(self._announce_times) >= 3:
                return "blocked: rate limit (announce)"
            b64 = str(cmd_doc.get("audioBase64") or "").strip()
            if not b64 or len(b64) > 750000:
                return "error: missing or oversized audioBase64"
            try:
                wav_bytes = base64.b64decode(b64, validate=True)
            except Exception as exc:
                return "error: invalid base64 (%s)" % exc
            if not _valid_announcement_wav(wav_bytes):
                return "error: invalid WAV PCM format/duration"
            self._announce_times.append(now_mono)
            with_chime = bool(cmd_doc.get("withChime", True))
            vol = cmd_doc.get("volume")
            ok, msg = self._engine.play_announcement(
                wav_bytes, settings, with_chime=with_chime, volume=vol, label="Sesli Anons (Pano)"
            )
            # Clear the audio payload immediately with strict field mask for rules v8
            try:
                self._patch_doc(
                    cfg,
                    token,
                    "bell_bridge/command",
                    {
                        "cmdId": cmd_id,
                        "action": "announce_consumed",
                        "audioBase64": "",
                        "viewerActiveUntil": int(cmd_doc.get("viewerActiveUntil") or 0),
                        "consumedAt": now_ms,
                    },
                    mask_fields=["cmdId", "action", "audioBase64", "viewerActiveUntil", "consumedAt"],
                )
            except Exception:
                pass
            return "ok: announcement playing" if ok else ("error: " + msg)

        return "ignored: " + action

    def _compute_sleep_interval(self, cmd_doc):
        now_ms = int(time.time() * 1000)
        viewer_until = int((cmd_doc or {}).get("viewerActiveUntil") or 0)
        if viewer_until > now_ms:
            return 1.0, True

        now = datetime.now()
        # Sunday = 6
        if now.weekday() == 6:
            return 30.0, False
        hhmm = now.hour * 60 + now.minute
        # School hours: 07:30 (450) to 17:30 (1050)
        if 450 <= hhmm <= 1050:
            return 4.0, False
        return 30.0, False

    def run(self):
        while not self._stop.is_set():
            sleep_sec = 10.0
            try:
                cfg = load_bridge_config()
                if not (cfg.get("refresh_token") or "").strip():
                    self.connected = False
                    self._wake.wait(10.0)
                    self._wake.clear()
                    continue

                token = self._ensure_token(cfg)
                if not token:
                    self._wake.wait(10.0)
                    self._wake.clear()
                    continue

                cmd_doc = self._get_doc(cfg, token, "bell_bridge/command")
                self.connected = True
                self.last_error = ""
                self.last_poll_iso = datetime.now().isoformat(timespec="seconds")

                sleep_sec, turbo = self._compute_sleep_interval(cmd_doc)
                result = self._execute_command(cfg, token, cmd_doc)
                was_boot = self._boot_sync
                self._boot_sync = False

                self._push_state_if_needed(
                    cfg, token,
                    force=bool(was_boot or (result and result not in ("boot-skipped",))),
                    last_result=result or "",
                    turbo=turbo,
                )
            except urllib.error.HTTPError as exc:
                if exc.code in (401, 403):
                    self._id_token = ""
                self.connected = False
                self.last_error = "HTTP %d" % exc.code
                sleep_sec = 10.0
            except Exception as exc:
                self.connected = False
                self.last_error = str(exc)
                sleep_sec = 10.0

            self._wake.wait(sleep_sec)
            self._wake.clear()
